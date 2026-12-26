import asyncio
import importlib.util
import json
import traceback
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from llm import (
    DEFAULT_MODELS as PKG_DEFAULT_MODELS,
    ExtractedItem as PkgExtractedItem,
    ExtractionResult,
    LLMConfigError as PkgLLMConfigError,
    LLMError,
    ReceiptExtraction as PkgReceiptExtraction,
    extract_receipt as pkg_extract_receipt,
    normalize_reasoning_effort as pkg_normalize_reasoning_effort,
)
from llm.models import ExtractedItem, ReceiptExtraction
from llm.prompt import SYSTEM_PROMPT, USER_PROMPT
from llm.providers import (
    DEFAULT_DEEPSEEK_BASE_URL,
    DEFAULT_MODELS,
    LLMConfigError,
    VALID_REASONING_EFFORTS,
    build_deepseek_kwargs,
    build_gemini_thinking_config,
    build_openai_kwargs,
    extract_receipt,
    normalize_reasoning_effort,
    strip_json_fences,
)


def _load_cli_module():
    spec = importlib.util.spec_from_file_location("test_llm_cli", "scripts/test_llm.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_package_reexports():
    assert PKG_DEFAULT_MODELS is DEFAULT_MODELS
    assert PkgExtractedItem is ExtractedItem
    assert PkgReceiptExtraction is ReceiptExtraction
    assert PkgLLMConfigError is LLMConfigError
    assert issubclass(LLMConfigError, LLMError)
    assert pkg_extract_receipt is extract_receipt
    assert pkg_normalize_reasoning_effort is normalize_reasoning_effort
    assert ExtractionResult is not None


def test_extracted_item_allows_negative_and_rejects_zero_or_non_finite():
    assert ExtractedItem(name="Member Discount", price=-20.0).price == -20.0
    assert ExtractedItem(name="Ramen", price=98.0).price == 98.0
    for bad in (0, 0.0, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValidationError):
            ExtractedItem(name="Bad", price=bad)


def test_models_strip_name_and_uppercase_currency():
    item = ExtractedItem(name="  Iced Lemon Tea  ", price=22.5)
    assert item.name == "Iced Lemon Tea"
    assert item.id == ""

    with pytest.raises(ValidationError):
        ExtractedItem(name="   ", price=10.0)

    extraction = ReceiptExtraction(title="  Cafe  ", currency="  jpy ", items=[item])
    assert extraction.title == "Cafe"
    assert extraction.currency == "JPY"
    assert extraction.service_charge_detected is False

    default_currency = ReceiptExtraction(currency="   ", items=[item])
    assert default_currency.currency == "HKD"

    null_fields = ReceiptExtraction.model_validate(
        {
            "title": None,
            "currency": None,
            "service_charge_detected": None,
            "items": [{"name": "Tea", "price": 20}],
        }
    )
    assert null_fields.title == ""
    assert null_fields.currency == "HKD"
    assert null_fields.service_charge_detected is False


def test_prompts_contain_json_keyword_and_discount_instruction():
    combined = f"{SYSTEM_PROMPT}\n{USER_PROMPT}"
    assert "json" in combined.lower()
    assert "negative" in combined.lower()
    assert "service charge" in combined.lower()


def test_default_models_match_spec():
    assert DEFAULT_MODELS == {
        "gemini": "gemini-3.5-flash-lite",
        "openai": "gpt-5-mini",
        "deepseek": "deepseek-flash",
    }
    assert DEFAULT_DEEPSEEK_BASE_URL == "https://api.deepseek.com"
    assert VALID_REASONING_EFFORTS == (
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    )


def test_normalize_reasoning_effort():
    assert normalize_reasoning_effort(None) is None
    assert normalize_reasoning_effort("") is None
    assert normalize_reasoning_effort("  ") is None
    assert normalize_reasoning_effort("OFF") == "none"
    assert normalize_reasoning_effort("None") == "none"
    assert normalize_reasoning_effort("Low") == "low"
    assert normalize_reasoning_effort("XHIGH") == "xhigh"
    with pytest.raises(LLMConfigError):
        normalize_reasoning_effort("turbo")


def test_provider_reasoning_mappings():
    # Gemini 3+/4+ uses thinking_level only
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", None) is None
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", "none") == {"thinking_level": "MINIMAL"}
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", "minimal") == {"thinking_level": "MINIMAL"}
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", "low") == {"thinking_level": "LOW"}
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", "medium") == {"thinking_level": "MEDIUM"}
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", "high") == {"thinking_level": "HIGH"}
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", "xhigh") == {"thinking_level": "XHIGH"}
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", "max") == {"thinking_level": "HIGH"}

    # Gemini 2.5 uses thinking_budget only
    assert build_gemini_thinking_config("gemini-2.5-flash", None) is None
    assert build_gemini_thinking_config("gemini-2.5-flash", "none") == {"thinking_budget": 0}
    assert build_gemini_thinking_config("gemini-2.5-flash", "minimal") == {"thinking_budget": 512}
    assert build_gemini_thinking_config("gemini-2.5-flash", "low") == {"thinking_budget": 1024}
    assert build_gemini_thinking_config("gemini-2.5-flash", "medium") == {"thinking_budget": 4096}
    assert build_gemini_thinking_config("gemini-2.5-flash", "high") == {"thinking_budget": 8192}
    assert build_gemini_thinking_config("gemini-2.5-flash", "xhigh") == {"thinking_budget": 8192}
    assert build_gemini_thinking_config("gemini-2.5-flash", "max") == {"thinking_budget": 8192}

    # OpenAI omits reasoning_effort when unset and never sets temperature
    assert build_openai_kwargs("gpt-5-mini", None) == {}
    assert build_openai_kwargs("gpt-5-mini", "low") == {"reasoning_effort": "low"}
    assert build_openai_kwargs("gpt-5-mini", "off") == {"reasoning_effort": "none"}

    # DeepSeek mapping
    assert build_deepseek_kwargs(None) == {}
    assert build_deepseek_kwargs("none") == {"extra_body": {"thinking": {"type": "disabled"}}}
    assert build_deepseek_kwargs("minimal") == {
        "extra_body": {"thinking": {"type": "enabled"}},
        "reasoning_effort": "low",
    }
    assert build_deepseek_kwargs("high") == {
        "extra_body": {"thinking": {"type": "enabled"}},
        "reasoning_effort": "high",
    }
    assert build_deepseek_kwargs("xhigh") == {
        "extra_body": {"thinking": {"type": "enabled"}},
        "reasoning_effort": "xhigh",
    }


def test_strip_json_fences():
    fenced = '```json\n{"title": "Cafe", "items": []}\n```'
    assert json.loads(strip_json_fences(fenced)) == {"title": "Cafe", "items": []}
    plain = '  {"title": "Plain", "items": []}  '
    assert json.loads(strip_json_fences(plain)) == {"title": "Plain", "items": []}


def test_extract_receipt_missing_api_key_raises_config_error(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    for provider in ("gemini", "openai", "deepseek"):
        with pytest.raises(LLMConfigError):
            asyncio.run(extract_receipt(b"img", "image/jpeg", provider=provider))


def test_extract_receipt_unknown_provider_raises_config_error():
    with pytest.raises(LLMConfigError):
        asyncio.run(extract_receipt(b"img", "image/jpeg", provider="anthropic"))


def test_extract_receipt_deepseek_parses_fenced_json_and_assigns_ids(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://custom.deepseek.example")
    payload = '```json\n{"title":"Ramen","currency":"jpy","service_charge_detected":true,"items":[{"name":"Ramen","price":1000},{"name":"Coupon","price":-100}]}\n```'
    captured = {}

    class FakeClient:
        def __init__(self, **init_kwargs):
            captured["init"] = init_kwargs
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **req_kwargs):
            captured["req"] = req_kwargs
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=payload))]
            )

    monkeypatch.setattr("llm.providers.AsyncOpenAI", FakeClient)
    result = asyncio.run(
        extract_receipt(b"rawbytes", "image/png", provider="deepseek", reasoning_effort="off")
    )
    assert captured["init"]["base_url"] == "https://custom.deepseek.example"
    assert captured["req"]["model"] == "deepseek-flash"
    assert captured["req"]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert "reasoning_effort" not in captured["req"]
    assert "temperature" not in captured["req"]
    assert result.reasoning_effort == "none"
    assert result.extraction.currency == "JPY"
    assert [i.id for i in result.extraction.items] == ["item_1", "item_2"]
    assert result.extraction.items[1].price == -100.0


def test_extract_receipt_openai_omits_reasoning_when_unset_and_omits_temperature(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test")
    monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    payload = '{"title":"Bistro","currency":"usd","service_charge_detected":false,"items":[{"name":"Steak","price":42.5}]}'
    captured = {}

    class FakeClient:
        def __init__(self, **init_kwargs):
            captured["init"] = init_kwargs
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **req_kwargs):
            captured["req"] = req_kwargs
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=payload))]
            )

    monkeypatch.setattr("llm.providers.AsyncOpenAI", FakeClient)
    result = asyncio.run(extract_receipt(b"rawbytes", "image/jpeg", provider="openai"))
    assert captured["init"] == {"api_key": "sk-openai-test"}
    assert captured["req"]["model"] == "gpt-5-mini"
    assert captured["req"]["response_format"] == {"type": "json_object"}
    assert "reasoning_effort" not in captured["req"]
    assert "temperature" not in captured["req"]
    assert result.provider == "openai"
    assert result.model == "gpt-5-mini"
    assert result.reasoning_effort is None
    assert result.extraction.currency == "USD"
    assert [i.id for i in result.extraction.items] == ["item_1"]


def test_extract_receipt_gemini_uses_thinking_level_for_3_plus(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gm-test")
    captured = {}

    async def fake_generate_content(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            text='{"title":"Tea","currency":"HKD","service_charge_detected":false,"items":[{"name":"Oolong","price":32}]}'
        )

    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(side_effect=fake_generate_content)
    fake_client.aio.aclose = AsyncMock()
    monkeypatch.setattr("llm.providers.genai.Client", lambda api_key: fake_client)

    result = asyncio.run(
        extract_receipt(b"raw", "image/jpeg", provider="gemini", reasoning_effort="low")
    )
    assert captured["model"] == "gemini-3.5-flash-lite"
    assert captured["config"].temperature is None
    assert captured["config"].thinking_config.thinking_level.value == "LOW"
    assert captured["config"].thinking_config.thinking_budget is None
    assert result.provider == "gemini"
    assert result.extraction.items[0].id == "item_1"
    fake_client.aio.aclose.assert_awaited_once()
    fake_client.close.assert_called_once()


def test_extract_receipt_gemini_2_5_uses_thinking_budget(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gm-test")
    captured = {}

    async def fake_generate_content(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            text='{"title":"Dim Sum","currency":"HKD","service_charge_detected":true,"items":[{"name":"Har Gow","price":38}]}'
        )

    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(side_effect=fake_generate_content)
    fake_client.aio.aclose = AsyncMock()
    monkeypatch.setattr("llm.providers.genai.Client", lambda api_key: fake_client)

    result = asyncio.run(
        extract_receipt(
            b"raw",
            "image/jpeg",
            provider="gemini",
            model="gemini-2.5-flash",
            reasoning_effort="low",
        )
    )
    assert captured["model"] == "gemini-2.5-flash"
    assert captured["config"].thinking_config.thinking_budget == 1024
    assert captured["config"].thinking_config.thinking_level is None
    assert result.model == "gemini-2.5-flash"
    fake_client.aio.aclose.assert_awaited_once()
    fake_client.close.assert_called_once()


def test_extract_receipt_wraps_invalid_json_and_timeout_and_hides_api_key(monkeypatch):
    secret = "gm-super-secret-key-999"
    monkeypatch.setenv("GEMINI_API_KEY", secret)

    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(return_value=SimpleNamespace(text="not json"))
    fake_client.aio.aclose = AsyncMock()
    monkeypatch.setattr("llm.providers.genai.Client", lambda api_key: fake_client)
    with pytest.raises(LLMError) as exc_info:
        asyncio.run(extract_receipt(b"raw", "image/jpeg", provider="gemini"))
    assert secret not in str(exc_info.value)

    async def slow_call(**kwargs):
        await asyncio.sleep(0.2)
        return SimpleNamespace(text="{}")

    fake_client.aio.models.generate_content = AsyncMock(side_effect=slow_call)
    with pytest.raises(LLMError, match="timed out"):
        asyncio.run(extract_receipt(b"raw", "image/jpeg", provider="gemini", timeout_seconds=0.01))

    async def leaking_call(**kwargs):
        raise RuntimeError(f"upstream failed with {secret}")

    fake_client.aio.models.generate_content = AsyncMock(side_effect=leaking_call)
    fake_client.aio.aclose.reset_mock()
    fake_client.close.reset_mock()
    with pytest.raises(LLMError) as exc_info:
        asyncio.run(extract_receipt(b"raw", "image/jpeg", provider="gemini"))
    assert secret not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    formatted = "".join(traceback.format_exception(exc_info.value))
    assert secret not in formatted
    fake_client.aio.aclose.assert_awaited_once()
    fake_client.close.assert_called_once()


def test_cli_parses_multiple_providers_and_reasoning_effort():
    mod = _load_cli_module()
    args = mod.parse_args(
        ["receipt.jpg", "--provider", "gemini", "--provider", "deepseek", "--reasoning-effort", "low"]
    )
    assert args.image == "receipt.jpg"
    assert args.provider == ["gemini", "deepseek"]
    assert args.reasoning_effort == "low"


def test_cli_default_provider_and_exit_code(monkeypatch, tmp_path):
    mod = _load_cli_module()
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    args = mod.parse_args(["receipt.jpg"])
    assert args.provider == ["openai"]

    img_file = tmp_path / "receipt.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\n")

    async def fail_extract(*a, **kw):
        raise LLMConfigError("missing key")

    monkeypatch.setattr(mod, "extract_receipt", fail_extract)
    assert mod.main([str(img_file), "--provider", "gemini"]) == 1
