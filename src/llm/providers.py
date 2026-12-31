import asyncio
import base64
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import inspect
import json
import math
import os
import re
import time
from typing import Any, Literal

from google import genai
from google.genai import types
from openai import AsyncOpenAI
from pydantic import ValidationError

from llm.models import (
    ExtractionResult,
    LLMConfigError,
    LLMError,
    PaymentParseExtraction,
    PaymentParseResult,
    ReceiptExtraction,
)
from llm.payment_prompt import PAYMENT_SYSTEM_PROMPT, build_payment_user_prompt
from llm.prompt import SYSTEM_PROMPT, USER_PROMPT

DEFAULT_MODELS: dict[str, str] = {
    "gemini": "gemini-3.5-flash-lite",
    "openai": "gpt-5-mini",
    "deepseek": "deepseek-flash",
}

DEFAULT_DEEPSEEK_BASE_URL: str = "https://api.deepseek.com"
DEFAULT_OPENAI_TRANSCRIBE_MODEL: str = "gpt-4o-mini-transcribe"
DEFAULT_TIMEOUT_SECONDS: float = 45.0

_VALID_TASKS: tuple[str, ...] = ("image", "text", "audio")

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

_AUDIO_MIME_EXTENSIONS: dict[str, str] = {
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/m4a": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/webm": ".webm",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/aac": ".m4a",
}

_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)

_DEEPSEEK_AUDIO_UNSUPPORTED_MSG = (
    "Audio payment parsing is not supported by provider 'deepseek'. "
    "Set LLM_AUDIO_PROVIDER=gemini or openai in .env."
)


@dataclass(frozen=True)
class ResolvedLLMConfig:
    provider: str
    model: str
    reasoning_effort: str | None
    timeout_seconds: float
    api_key: str = field(repr=False)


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


def resolve_llm_config(
    task: Literal["image", "text", "audio"],
    *,
    provider: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    timeout_seconds: float | None = None,
) -> ResolvedLLMConfig:
    normalized_task = task.strip().lower() if isinstance(task, str) else ""
    if normalized_task not in _VALID_TASKS:
        valid_tasks = ", ".join(_VALID_TASKS)
        raise LLMConfigError(
            f"Unsupported LLM task {task!r}. Expected one of: {valid_tasks}."
        )
    task_prefix = normalized_task.upper()

    base_env_provider = (os.getenv("LLM_PROVIDER") or "").strip().lower() or "gemini"
    task_env_provider = (os.getenv(f"LLM_{task_prefix}_PROVIDER") or "").strip().lower()
    effective_env_provider = task_env_provider or base_env_provider

    explicit_provider = (provider or "").strip().lower()
    resolved_provider = explicit_provider if explicit_provider else effective_env_provider
    if resolved_provider not in DEFAULT_MODELS:
        valid_providers = ", ".join(DEFAULT_MODELS)
        raise LLMConfigError(
            f"Unsupported LLM provider {resolved_provider!r}. Expected one of: {valid_providers}."
        )

    explicit_model = (model or "").strip()
    task_env_model = (os.getenv(f"LLM_{task_prefix}_MODEL") or "").strip()
    base_env_model = (os.getenv("LLM_MODEL") or "").strip()
    if explicit_model:
        resolved_model = explicit_model
    elif task_env_model and (
        not explicit_provider or resolved_provider == effective_env_provider
    ):
        resolved_model = task_env_model
    elif base_env_model and resolved_provider == base_env_provider:
        resolved_model = base_env_model
    else:
        resolved_model = DEFAULT_MODELS[resolved_provider]

    if reasoning_effort is not None:
        raw_effort: str | None = reasoning_effort
    else:
        task_env_effort = (
            os.getenv(f"LLM_{task_prefix}_REASONING_EFFORT") or ""
        ).strip()
        raw_effort = (
            task_env_effort if task_env_effort else os.getenv("LLM_REASONING_EFFORT")
        )
    resolved_effort = normalize_reasoning_effort(raw_effort)
    resolved_timeout = _resolve_timeout(timeout_seconds)

    api_key_env = _PROVIDER_API_KEY_ENV[resolved_provider]
    api_key = (os.getenv(api_key_env) or "").strip()
    if not api_key:
        raise LLMConfigError(
            f"Missing required environment variable {api_key_env} for provider '{resolved_provider}'."
        )

    return ResolvedLLMConfig(
        provider=resolved_provider,
        model=resolved_model,
        reasoning_effort=resolved_effort,
        timeout_seconds=resolved_timeout,
        api_key=api_key,
    )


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


def _normalize_audio_mime(audio_mime_type: str | None) -> str:
    raw = (audio_mime_type or "").split(";", 1)[0].strip().lower()
    if not raw or raw == "application/ogg":
        return "audio/ogg"
    return raw


def _resolve_safe_audio_filename(audio_filename: str | None, mime_type: str) -> str:
    ext = _AUDIO_MIME_EXTENSIONS.get(mime_type, ".ogg")
    base = os.path.basename((audio_filename or "").strip())
    if not base:
        return f"audio{ext}"
    stem, existing_ext = os.path.splitext(base)
    if not existing_ext:
        return f"{base}{ext}"
    if existing_ext.lower() == ".opus":
        return f"{stem}.ogg"
    return base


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


def _parse_payment_extraction(raw_text: str, provider: str) -> PaymentParseExtraction:
    cleaned = strip_json_fences(raw_text)
    if not cleaned:
        raise LLMError(f"{provider} returned an empty response.")
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise LLMError(f"{provider} returned invalid JSON: {exc.msg}") from exc
    try:
        return PaymentParseExtraction.model_validate(payload)
    except ValidationError as exc:
        raise LLMError(f"{provider} response failed schema validation: {exc}") from exc


async def _call_gemini_payment(
    *,
    user_prompt: str,
    audio_bytes: bytes | None,
    audio_mime_type: str,
    model: str,
    effort: str | None,
    api_key: str,
) -> str:
    client = genai.Client(api_key=api_key)
    try:
        thinking_dict = build_gemini_thinking_config(model, effort)
        config_kwargs: dict[str, Any] = {
            "system_instruction": PAYMENT_SYSTEM_PROMPT,
            "response_mime_type": "application/json",
            "response_schema": PaymentParseExtraction,
        }
        if thinking_dict is not None:
            config_kwargs["thinking_config"] = types.ThinkingConfig(**thinking_dict)
        config = types.GenerateContentConfig(**config_kwargs)

        contents: list[Any] = [user_prompt]
        if audio_bytes is not None:
            contents.append(
                types.Part.from_bytes(data=audio_bytes, mime_type=audio_mime_type)
            )

        response = await client.aio.models.generate_content(
            model=model,
            contents=contents,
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


async def _call_openai_compatible_payment_text(
    *,
    user_prompt: str,
    model: str,
    api_key: str,
    extra_kwargs: dict,
    base_url: str | None = None,
) -> str:
    client_kwargs: dict[str, Any] = {"api_key": api_key}
    if base_url is not None:
        client_kwargs["base_url"] = base_url
    client = AsyncOpenAI(**client_kwargs)
    try:
        messages = [
            {"role": "system", "content": PAYMENT_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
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


async def _call_openai_payment_audio(
    *,
    audio_bytes: bytes,
    audio_mime_type: str,
    safe_filename: str,
    valid_users: Sequence[str],
    speaker: str | None,
    audio_speaker: str | None,
    base_currency: str,
    default_ledger_name: str,
    available_groups: Sequence[Mapping[str, Any]] | None,
    text: str | None,
    referenced_text: str | None,
    referenced_speaker: str | None,
    model: str,
    api_key: str,
    extra_kwargs: dict,
) -> tuple[str, str]:
    transcribe_model = (
        os.getenv("OPENAI_TRANSCRIBE_MODEL") or ""
    ).strip() or DEFAULT_OPENAI_TRANSCRIBE_MODEL
    vocab_prompt = ", ".join(
        u.strip() for u in valid_users if isinstance(u, str) and u.strip()
    )

    client = AsyncOpenAI(api_key=api_key)
    try:
        transcription = await client.audio.transcriptions.create(
            model=transcribe_model,
            file=(safe_filename, audio_bytes, audio_mime_type),
            prompt=vocab_prompt,
        )
        if isinstance(transcription, str):
            stt_transcript = transcription.strip()
        else:
            stt_transcript = (getattr(transcription, "text", None) or "").strip()

        if not stt_transcript and not text and not referenced_text:
            empty_payload = json.dumps(
                {"transcript": "", "target_group": None, "payments": [], "notes": ""}
            )
            return empty_payload, ""

        user_prompt = build_payment_user_prompt(
            valid_users=valid_users,
            speaker=speaker,
            base_currency=base_currency,
            default_ledger_name=default_ledger_name,
            available_groups=available_groups,
            text=text,
            referenced_text=referenced_text,
            referenced_speaker=referenced_speaker,
            audio_transcript=stt_transcript or None,
            audio_speaker=audio_speaker,
            has_audio_part=False,
        )
        messages = [
            {"role": "system", "content": PAYMENT_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]
        response = await client.chat.completions.create(
            model=model,
            messages=messages,
            response_format={"type": "json_object"},
            **extra_kwargs,
        )
        if not response.choices:
            return "", stt_transcript
        content = response.choices[0].message.content
        return content or "", stt_transcript
    finally:
        await _maybe_close(client, "close")


async def extract_receipt(
    image_bytes: bytes,
    mime_type: str,
    provider: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    timeout_seconds: float | None = None,
) -> ExtractionResult:
    cfg = resolve_llm_config(
        "image",
        provider=provider,
        model=model,
        reasoning_effort=reasoning_effort,
        timeout_seconds=timeout_seconds,
    )

    start = time.perf_counter()
    try:
        if cfg.provider == "gemini":
            coro = _call_gemini(
                image_bytes=image_bytes,
                mime_type=mime_type,
                model=cfg.model,
                effort=cfg.reasoning_effort,
                api_key=cfg.api_key,
            )
        elif cfg.provider == "openai":
            coro = _call_openai_compatible(
                image_bytes=image_bytes,
                mime_type=mime_type,
                model=cfg.model,
                api_key=cfg.api_key,
                extra_kwargs=build_openai_kwargs(cfg.model, cfg.reasoning_effort),
            )
        else:
            base_url = (
                os.getenv("DEEPSEEK_BASE_URL") or ""
            ).strip() or DEFAULT_DEEPSEEK_BASE_URL
            coro = _call_openai_compatible(
                image_bytes=image_bytes,
                mime_type=mime_type,
                model=cfg.model,
                api_key=cfg.api_key,
                extra_kwargs=build_deepseek_kwargs(cfg.reasoning_effort),
                base_url=base_url,
            )
        raw_text = await asyncio.wait_for(coro, timeout=cfg.timeout_seconds)
    except asyncio.TimeoutError as exc:
        raise LLMError(
            f"{cfg.provider} request timed out after {cfg.timeout_seconds:g}s."
        ) from exc
    except LLMError:
        raise
    except Exception as exc:
        sanitized = _sanitize_error_message(str(exc), cfg.api_key)
        raise LLMError(
            f"{cfg.provider} request failed ({type(exc).__name__}): {sanitized}"
        ) from None

    latency_ms = int((time.perf_counter() - start) * 1000)
    extraction = _parse_and_number_extraction(raw_text, cfg.provider)
    return ExtractionResult(
        extraction=extraction,
        provider=cfg.provider,
        model=cfg.model,
        reasoning_effort=cfg.reasoning_effort,
        latency_ms=latency_ms,
    )


async def parse_payment_input(
    *,
    text: str | None = None,
    audio_bytes: bytes | None = None,
    audio_mime_type: str | None = None,
    audio_filename: str | None = None,
    audio_speaker: str | None = None,
    referenced_text: str | None = None,
    referenced_speaker: str | None = None,
    valid_users: Sequence[str],
    speaker: str | None = None,
    base_currency: str = "HKD",
    default_ledger_name: str = "server",
    available_groups: Sequence[Mapping[str, Any]] | None = None,
    provider: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    timeout_seconds: float | None = None,
) -> PaymentParseResult:
    if audio_bytes is not None and len(audio_bytes) == 0:
        raise LLMError("Audio input must not be empty.")

    clean_text = (text or "").strip() or None
    clean_ref_text = (referenced_text or "").strip() or None
    has_audio = audio_bytes is not None

    if not clean_text and not clean_ref_text and not has_audio:
        raise LLMError(
            "At least one of text, referenced_text, or audio_bytes must be provided."
        )

    if has_audio:
        effective_provider = (
            (provider or "").strip().lower()
            or (os.getenv("LLM_AUDIO_PROVIDER") or "").strip().lower()
            or (os.getenv("LLM_PROVIDER") or "").strip().lower()
            or "gemini"
        )
        if effective_provider == "deepseek":
            raise LLMConfigError(_DEEPSEEK_AUDIO_UNSUPPORTED_MSG)

    task: Literal["audio", "text"] = "audio" if has_audio else "text"
    cfg = resolve_llm_config(
        task,
        provider=provider,
        model=model,
        reasoning_effort=reasoning_effort,
        timeout_seconds=timeout_seconds,
    )

    if has_audio and cfg.provider == "deepseek":
        raise LLMConfigError(_DEEPSEEK_AUDIO_UNSUPPORTED_MSG)

    effective_audio_speaker = audio_speaker if audio_speaker is not None else speaker
    resolved_mime = _normalize_audio_mime(audio_mime_type)
    safe_filename = _resolve_safe_audio_filename(audio_filename, resolved_mime)

    stt_transcript = ""
    start = time.perf_counter()
    try:
        if cfg.provider == "gemini":
            user_prompt = build_payment_user_prompt(
                valid_users=valid_users,
                speaker=speaker,
                base_currency=base_currency,
                default_ledger_name=default_ledger_name,
                available_groups=available_groups,
                text=clean_text,
                referenced_text=clean_ref_text,
                referenced_speaker=referenced_speaker,
                audio_speaker=effective_audio_speaker,
                has_audio_part=has_audio,
            )
            raw_text = await asyncio.wait_for(
                _call_gemini_payment(
                    user_prompt=user_prompt,
                    audio_bytes=audio_bytes,
                    audio_mime_type=resolved_mime,
                    model=cfg.model,
                    effort=cfg.reasoning_effort,
                    api_key=cfg.api_key,
                ),
                timeout=cfg.timeout_seconds,
            )
        elif cfg.provider == "openai":
            extra_kwargs = build_openai_kwargs(cfg.model, cfg.reasoning_effort)
            if has_audio:
                assert audio_bytes is not None
                raw_text, stt_transcript = await asyncio.wait_for(
                    _call_openai_payment_audio(
                        audio_bytes=audio_bytes,
                        audio_mime_type=resolved_mime,
                        safe_filename=safe_filename,
                        valid_users=valid_users,
                        speaker=speaker,
                        audio_speaker=effective_audio_speaker,
                        base_currency=base_currency,
                        default_ledger_name=default_ledger_name,
                        available_groups=available_groups,
                        text=clean_text,
                        referenced_text=clean_ref_text,
                        referenced_speaker=referenced_speaker,
                        model=cfg.model,
                        api_key=cfg.api_key,
                        extra_kwargs=extra_kwargs,
                    ),
                    timeout=cfg.timeout_seconds,
                )
            else:
                user_prompt = build_payment_user_prompt(
                    valid_users=valid_users,
                    speaker=speaker,
                    base_currency=base_currency,
                    default_ledger_name=default_ledger_name,
                    available_groups=available_groups,
                    text=clean_text,
                    referenced_text=clean_ref_text,
                    referenced_speaker=referenced_speaker,
                )
                raw_text = await asyncio.wait_for(
                    _call_openai_compatible_payment_text(
                        user_prompt=user_prompt,
                        model=cfg.model,
                        api_key=cfg.api_key,
                        extra_kwargs=extra_kwargs,
                    ),
                    timeout=cfg.timeout_seconds,
                )
        else:
            base_url = (
                os.getenv("DEEPSEEK_BASE_URL") or ""
            ).strip() or DEFAULT_DEEPSEEK_BASE_URL
            user_prompt = build_payment_user_prompt(
                valid_users=valid_users,
                speaker=speaker,
                base_currency=base_currency,
                default_ledger_name=default_ledger_name,
                available_groups=available_groups,
                text=clean_text,
                referenced_text=clean_ref_text,
                referenced_speaker=referenced_speaker,
            )
            raw_text = await asyncio.wait_for(
                _call_openai_compatible_payment_text(
                    user_prompt=user_prompt,
                    model=cfg.model,
                    api_key=cfg.api_key,
                    extra_kwargs=build_deepseek_kwargs(cfg.reasoning_effort),
                    base_url=base_url,
                ),
                timeout=cfg.timeout_seconds,
            )
    except asyncio.TimeoutError as exc:
        raise LLMError(
            f"{cfg.provider} request timed out after {cfg.timeout_seconds:g}s."
        ) from exc
    except LLMError:
        raise
    except Exception as exc:
        sanitized = _sanitize_error_message(str(exc), cfg.api_key)
        raise LLMError(
            f"{cfg.provider} request failed ({type(exc).__name__}): {sanitized}"
        ) from None

    latency_ms = int((time.perf_counter() - start) * 1000)
    extraction = _parse_payment_extraction(raw_text, cfg.provider)
    if stt_transcript and not extraction.transcript:
        extraction = extraction.model_copy(update={"transcript": stt_transcript})

    return PaymentParseResult(
        extraction=extraction,
        provider=cfg.provider,
        model=cfg.model,
        reasoning_effort=cfg.reasoning_effort,
        latency_ms=latency_ms,
    )
