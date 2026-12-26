import asyncio
import base64
import inspect
import json
import math
import os
import re
import time

from google import genai
from google.genai import types
from openai import AsyncOpenAI
from pydantic import ValidationError

from llm.models import ExtractionResult, LLMConfigError, LLMError, ReceiptExtraction
from llm.prompt import SYSTEM_PROMPT, USER_PROMPT

DEFAULT_MODELS: dict[str, str] = {
    "gemini": "gemini-3.5-flash-lite",
    "openai": "gpt-5-mini",
    "deepseek": "deepseek-flash",
}

DEFAULT_DEEPSEEK_BASE_URL: str = "https://api.deepseek.com"
DEFAULT_TIMEOUT_SECONDS: float = 45.0

VALID_REASONING_EFFORTS: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)

_PROVIDER_API_KEY_ENV: dict[str, str] = {
    "gemini": "GEMINI_API_KEY",
    "openai": "OPENAI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
}

_GEMINI_3_THINKING_LEVELS: dict[str, str] = {
    "none": "MINIMAL",
    "minimal": "MINIMAL",
    "low": "LOW",
    "medium": "MEDIUM",
    "high": "HIGH",
    "xhigh": "XHIGH",
    "max": "HIGH",
}

_GEMINI_25_THINKING_BUDGETS: dict[str, int] = {
    "none": 0,
    "minimal": 512,
    "low": 1024,
    "medium": 4096,
    "high": 8192,
    "xhigh": 8192,
    "max": 8192,
}

_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)


def normalize_reasoning_effort(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    if normalized == "off":
        return "none"
    if normalized not in VALID_REASONING_EFFORTS:
        valid_list = ", ".join(VALID_REASONING_EFFORTS)
        raise LLMConfigError(
            f"Invalid reasoning_effort {value!r}. Expected one of: {valid_list} (or 'off')."
        )
    return normalized


def strip_json_fences(raw_text: str) -> str:
    stripped = raw_text.strip()
    match = _JSON_FENCE_RE.match(stripped)
    if match:
        return match.group(1).strip()
    return stripped


def build_gemini_thinking_config(model: str, effort: str | None) -> dict | None:
    normalized = normalize_reasoning_effort(effort)
    if normalized is None:
        return None
    if model.strip().lower().startswith("gemini-2."):
        return {"thinking_budget": _GEMINI_25_THINKING_BUDGETS[normalized]}
    return {"thinking_level": _GEMINI_3_THINKING_LEVELS[normalized]}


def build_openai_kwargs(model: str, effort: str | None) -> dict:
    del model
    normalized = normalize_reasoning_effort(effort)
    if normalized is None:
        return {}
    return {"reasoning_effort": normalized}


def build_deepseek_kwargs(effort: str | None) -> dict:
    normalized = normalize_reasoning_effort(effort)
    if normalized is None:
        return {}
    if normalized == "none":
        return {"extra_body": {"thinking": {"type": "disabled"}}}
    mapped_effort = "low" if normalized == "minimal" else normalized
    return {
        "extra_body": {"thinking": {"type": "enabled"}},
        "reasoning_effort": mapped_effort,
    }


def _resolve_timeout(timeout_seconds: float | None) -> float:
    if timeout_seconds is None:
        raw = (os.getenv("LLM_TIMEOUT_SECONDS") or "").strip()
        if not raw:
            return DEFAULT_TIMEOUT_SECONDS
        try:
            value = float(raw)
        except ValueError as exc:
            raise LLMConfigError(
                f"Invalid LLM_TIMEOUT_SECONDS value {raw!r}: must be a positive number."
            ) from exc
    else:
        value = float(timeout_seconds)
    if not math.isfinite(value) or value <= 0:
        raise LLMConfigError(f"Timeout must be a positive finite number, got {value!r}.")
    return value


def _sanitize_error_message(message: str, api_key: str) -> str:
    if api_key and api_key in message:
        return message.replace(api_key, "[REDACTED]")
    return message


async def _maybe_close(target: object, method_name: str) -> None:
    closer = getattr(target, method_name, None)
    if callable(closer):
        maybe_coro = closer()
        if inspect.isawaitable(maybe_coro):
            await maybe_coro


async def _call_gemini(
    image_bytes: bytes,
    mime_type: str,
    model: str,
    effort: str | None,
    api_key: str,
) -> str:
    client = genai.Client(api_key=api_key)
    try:
        thinking_dict = build_gemini_thinking_config(model, effort)
        config_kwargs: dict = {
            "system_instruction": SYSTEM_PROMPT,
            "response_mime_type": "application/json",
            "response_schema": ReceiptExtraction,
        }
        if thinking_dict is not None:
            config_kwargs["thinking_config"] = types.ThinkingConfig(**thinking_dict)
        config = types.GenerateContentConfig(**config_kwargs)
        image_part = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)
        response = await client.aio.models.generate_content(
            model=model,
            contents=[USER_PROMPT, image_part],
            config=config,
        )
        return response.text or ""
    finally:
        try:
            aio_client = getattr(client, "aio", None)
            if aio_client is not None:
                await _maybe_close(aio_client, "aclose")
        finally:
            await _maybe_close(client, "close")


async def _call_openai_compatible(
    image_bytes: bytes,
    mime_type: str,
    model: str,
    api_key: str,
    extra_kwargs: dict,
    base_url: str | None = None,
) -> str:
    client_kwargs: dict = {"api_key": api_key}
    if base_url is not None:
        client_kwargs["base_url"] = base_url
    client = AsyncOpenAI(**client_kwargs)
    try:
        encoded = base64.b64encode(image_bytes).decode("ascii")
        data_url = f"data:{mime_type};base64,{encoded}"
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": USER_PROMPT},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            },
        ]
        response = await client.chat.completions.create(
            model=model,
            messages=messages,
            response_format={"type": "json_object"},
            **extra_kwargs,
        )
        if not response.choices:
            return ""
        content = response.choices[0].message.content
        return content or ""
    finally:
        await _maybe_close(client, "close")


def _parse_and_number_extraction(raw_text: str, provider: str) -> ReceiptExtraction:
    cleaned = strip_json_fences(raw_text)
    if not cleaned:
        raise LLMError(f"{provider} returned an empty response.")
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise LLMError(f"{provider} returned invalid JSON: {exc.msg}") from exc
    try:
        extraction = ReceiptExtraction.model_validate(payload)
    except ValidationError as exc:
        raise LLMError(f"{provider} response failed schema validation: {exc}") from exc

    numbered_items = [
        item.model_copy(update={"id": f"item_{idx}"})
        for idx, item in enumerate(extraction.items, start=1)
    ]
    return extraction.model_copy(update={"items": numbered_items})


async def extract_receipt(
    image_bytes: bytes,
    mime_type: str,
    provider: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    timeout_seconds: float | None = None,
) -> ExtractionResult:
    env_provider = (os.getenv("LLM_PROVIDER") or "").strip().lower() or "gemini"
    resolved_provider = (
        provider.strip().lower() if provider is not None else env_provider
    )
    if resolved_provider not in DEFAULT_MODELS:
        valid_providers = ", ".join(DEFAULT_MODELS)
        raise LLMConfigError(
            f"Unsupported LLM provider {resolved_provider!r}. Expected one of: {valid_providers}."
        )

    if model is not None and model.strip():
        resolved_model = model.strip()
    else:
        env_model = (os.getenv("LLM_MODEL") or "").strip()
        if env_model and (provider is None or resolved_provider == env_provider):
            resolved_model = env_model
        else:
            resolved_model = DEFAULT_MODELS[resolved_provider]

    raw_effort = (
        reasoning_effort
        if reasoning_effort is not None
        else os.getenv("LLM_REASONING_EFFORT")
    )
    resolved_effort = normalize_reasoning_effort(raw_effort)
    resolved_timeout = _resolve_timeout(timeout_seconds)

    api_key_env = _PROVIDER_API_KEY_ENV[resolved_provider]
    api_key = (os.getenv(api_key_env) or "").strip()
    if not api_key:
        raise LLMConfigError(
            f"Missing required environment variable {api_key_env} for provider '{resolved_provider}'."
        )

    start = time.perf_counter()
    try:
        if resolved_provider == "gemini":
            coro = _call_gemini(
                image_bytes=image_bytes,
                mime_type=mime_type,
                model=resolved_model,
                effort=resolved_effort,
                api_key=api_key,
            )
        elif resolved_provider == "openai":
            coro = _call_openai_compatible(
                image_bytes=image_bytes,
                mime_type=mime_type,
                model=resolved_model,
                api_key=api_key,
                extra_kwargs=build_openai_kwargs(resolved_model, resolved_effort),
            )
        else:
            base_url = (
                os.getenv("DEEPSEEK_BASE_URL") or ""
            ).strip() or DEFAULT_DEEPSEEK_BASE_URL
            coro = _call_openai_compatible(
                image_bytes=image_bytes,
                mime_type=mime_type,
                model=resolved_model,
                api_key=api_key,
                extra_kwargs=build_deepseek_kwargs(resolved_effort),
                base_url=base_url,
            )
        raw_text = await asyncio.wait_for(coro, timeout=resolved_timeout)
    except asyncio.TimeoutError as exc:
        raise LLMError(
            f"{resolved_provider} request timed out after {resolved_timeout:g}s."
        ) from exc
    except LLMError:
        raise
    except Exception as exc:
        sanitized = _sanitize_error_message(str(exc), api_key)
        raise LLMError(
            f"{resolved_provider} request failed ({type(exc).__name__}): {sanitized}"
        ) from None

    latency_ms = int((time.perf_counter() - start) * 1000)
    extraction = _parse_and_number_extraction(raw_text, resolved_provider)
    return ExtractionResult(
        extraction=extraction,
        provider=resolved_provider,
        model=resolved_model,
        reasoning_effort=resolved_effort,
        latency_ms=latency_ms,
    )
