import asyncio
import json
import os
import subprocess
import sys
import traceback
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from llm import (
    DEFAULT_MODELS,
    LLMConfigError,
    LLMError,
    ParsedPaymentEntry,
    PaymentParseExtraction,
    PaymentParseResult,
    ResolvedLLMConfig,
    extract_receipt,
    parse_payment_input,
    resolve_llm_config,
)
from llm.payment_prompt import PAYMENT_SYSTEM_PROMPT, build_payment_user_prompt
from llm.providers import DEFAULT_OPENAI_TRANSCRIBE_MODEL


def _clear_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "LLM_PROVIDER",
        "LLM_MODEL",
        "LLM_REASONING_EFFORT",
        "LLM_TIMEOUT_SECONDS",
        "LLM_IMAGE_PROVIDER",
        "LLM_IMAGE_MODEL",
        "LLM_IMAGE_REASONING_EFFORT",
        "LLM_AUDIO_PROVIDER",
        "LLM_AUDIO_MODEL",
        "LLM_AUDIO_REASONING_EFFORT",
        "LLM_TEXT_PROVIDER",
        "LLM_TEXT_MODEL",
        "LLM_TEXT_REASONING_EFFORT",
        "OPENAI_TRANSCRIBE_MODEL",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_BASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)


def test_package_reexports_payment_symbols():
    assert ParsedPaymentEntry is not None
    assert PaymentParseExtraction is not None
    assert PaymentParseResult is not None
    assert ResolvedLLMConfig is not None
    assert callable(resolve_llm_config)
    assert callable(parse_payment_input)
    assert DEFAULT_OPENAI_TRANSCRIBE_MODEL == "gpt-4o-mini-transcribe"


def test_parsed_payment_entry_normalizes_and_coerces_partial_fields():
    entry = ParsedPaymentEntry.model_validate(
        {
            "ppl_to_pay": [" Alice ", "alice", "BOB", ""],
            "operation": "PAID",
            "ppl_get_paid": " Jaga ",
            "amount": -5,
            "service_charge": None,
            "currency": " jpy ",
            "reason": None,
        }
    )
    assert entry.ppl_to_pay == ["alice", "bob"]
    assert entry.operation == "payback"
    assert entry.ppl_get_paid == "jaga"
    assert entry.amount is None  # non-positive coerced to None for InputView
    assert entry.service_charge is False
    assert entry.currency == "JPY"
    assert entry.reason == ""

    # Additional operation aliases & partial edge cases
    assert ParsedPaymentEntry.model_validate({"operation": "pay back"}).operation == "payback"
    assert ParsedPaymentEntry.model_validate({"operation": "Pay"}).operation == "payback"
    assert ParsedPaymentEntry.model_validate({"operation": None}).operation == "owe"
    assert ParsedPaymentEntry.model_validate({"operation": "  OWE "}).operation == "owe"
    assert ParsedPaymentEntry.model_validate({"ppl_to_pay": None}).ppl_to_pay == []
    assert ParsedPaymentEntry.model_validate({"ppl_get_paid": "   "}).ppl_get_paid is None
    assert ParsedPaymentEntry.model_validate({"currency": "  "}).currency is None

    # NaN / inf / 0 / bool coerce to None; positive finite values preserved
    for bad_amount in (0, 0.0, -0.01, float("nan"), float("inf"), float("-inf"), True, False, ""):
        assert ParsedPaymentEntry.model_validate({"amount": bad_amount}).amount is None
    assert ParsedPaymentEntry.model_validate({"amount": 125.5}).amount == 125.5
    assert ParsedPaymentEntry.model_validate({"amount": "88.25"}).amount == 88.25

    # Null extraction fields normalize cleanly
    ext = PaymentParseExtraction.model_validate(
        {"transcript": None, "target_group": "  Japan ", "payments": None, "notes": None}
    )
    assert ext.transcript == ""
    assert ext.target_group == "japan"
    assert ext.payments == []
    assert ext.notes == ""

    blank_group = PaymentParseExtraction.model_validate({"target_group": "   "})
    assert blank_group.target_group is None


def test_resolve_llm_config_per_modality_overrides_and_cross_provider_guard(monkeypatch):
    _clear_llm_env(monkeypatch)
    # Global openai + gpt-5-mini + medium; audio switches to gemini with blank model & effort=off
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_MODEL", "gpt-5-mini")
    monkeypatch.setenv("LLM_REASONING_EFFORT", "medium")
    monkeypatch.setenv("LLM_IMAGE_PROVIDER", "deepseek")
    monkeypatch.setenv("LLM_IMAGE_MODEL", "deepseek-flash")
    monkeypatch.setenv("LLM_AUDIO_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_AUDIO_MODEL", "")
    monkeypatch.setenv("LLM_AUDIO_REASONING_EFFORT", "off")
    monkeypatch.setenv("LLM_TEXT_MODEL", "gpt-5-nano")
    monkeypatch.setenv("GEMINI_API_KEY", "g-key")
    monkeypatch.setenv("OPENAI_API_KEY", "o-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d-key")

    img = resolve_llm_config("image")
    assert (img.provider, img.model, img.reasoning_effort, img.api_key) == (
        "deepseek",
        "deepseek-flash",
        "medium",
        "d-key",
    )

    aud = resolve_llm_config("audio")
    assert (aud.provider, aud.model, aud.reasoning_effort, aud.api_key) == (
        "gemini",
        DEFAULT_MODELS["gemini"],
        "none",
        "g-key",
    )

    txt = resolve_llm_config("text")
    assert (txt.provider, txt.model, txt.reasoning_effort, txt.api_key) == (
        "openai",
        "gpt-5-nano",
        "medium",
        "o-key",
    )

    # Explicit provider override must not inherit a model from a different modality/base provider
    aud_explicit_deepseek = resolve_llm_config("audio", provider="deepseek")
    assert (aud_explicit_deepseek.provider, aud_explicit_deepseek.model) == (
        "deepseek",
        DEFAULT_MODELS["deepseek"],
    )

    # Explicit provider matching base_env_provider still inherits LLM_MODEL when task model is for another provider
    aud_explicit_openai = resolve_llm_config("audio", provider="openai")
    assert (aud_explicit_openai.provider, aud_explicit_openai.model) == (
        "openai",
        "gpt-5-mini",
    )

    # Explicit provider matching effective_env_provider inherits LLM_{TASK}_MODEL
    img_explicit_deepseek = resolve_llm_config("image", provider="deepseek")
    assert (img_explicit_deepseek.provider, img_explicit_deepseek.model) == (
        "deepseek",
        "deepseek-flash",
    )

    # Explicit model & effort & timeout take highest precedence
    explicit = resolve_llm_config(
        "text",
        provider="gemini",
        model="gemini-2.5-flash",
        reasoning_effort="low",
        timeout_seconds=12.5,
    )
    assert explicit == ResolvedLLMConfig(
        provider="gemini",
        model="gemini-2.5-flash",
        reasoning_effort="low",
        timeout_seconds=12.5,
        api_key="g-key",
    )


def test_resolve_llm_config_fallback_and_validation_errors(monkeypatch):
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "g-key")

    cfg = resolve_llm_config("text")
    assert cfg.provider == "gemini"
    assert cfg.model == DEFAULT_MODELS["gemini"]
    assert cfg.reasoning_effort is None
    assert cfg.timeout_seconds == 45.0

    with pytest.raises(LLMConfigError):
        resolve_llm_config("video")  # type: ignore[arg-type]

    with pytest.raises(LLMConfigError):
        resolve_llm_config("text", provider="anthropic")

    monkeypatch.delenv("GEMINI_API_KEY")
    with pytest.raises(LLMConfigError, match="GEMINI_API_KEY"):
        resolve_llm_config("text")


def test_resolved_llm_config_redacts_api_key_in_repr_and_str(monkeypatch):
    _clear_llm_env(monkeypatch)
    secret = "gm-secret-repr-check-42"
    monkeypatch.setenv("GEMINI_API_KEY", secret)

    cfg = resolve_llm_config("text")
    assert cfg.api_key == secret
    assert secret not in repr(cfg)
    assert secret not in str(cfg)
    assert cfg == ResolvedLLMConfig(
        provider="gemini",
        model=DEFAULT_MODELS["gemini"],
        reasoning_effort=None,
        timeout_seconds=45.0,
        api_key=secret,
    )
    assert cfg != ResolvedLLMConfig(
        provider="gemini",
        model=DEFAULT_MODELS["gemini"],
        reasoning_effort=None,
        timeout_seconds=45.0,
        api_key="other-key",
    )


def test_extract_receipt_honors_llm_image_env_overrides(monkeypatch):
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_IMAGE_PROVIDER", "openai")
    monkeypatch.setenv("LLM_IMAGE_MODEL", "gpt-5-nano")
    monkeypatch.setenv("LLM_IMAGE_REASONING_EFFORT", "low")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-img-test")

    captured = {}

    class FakeOpenAI:
        def __init__(self, **kwargs):
            captured["init"] = kwargs
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **kwargs):
            captured["req"] = kwargs
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='{"title":"Cafe","currency":"HKD","service_charge_detected":false,"items":[{"name":"Latte","price":38}]}'
                        )
                    )
                ]
            )

        async def close(self):
            captured["closed"] = True

    monkeypatch.setattr("llm.providers.AsyncOpenAI", FakeOpenAI)
    result = asyncio.run(extract_receipt(b"imgbytes", "image/jpeg"))
    assert result.provider == "openai"
    assert result.model == "gpt-5-nano"
    assert result.reasoning_effort == "low"
    assert captured["req"]["model"] == "gpt-5-nano"
    assert captured["req"]["reasoning_effort"] == "low"
    assert captured["closed"] is True


def test_payment_prompt_rules_and_dual_speaker_attribution():
    lower_sys = PAYMENT_SYSTEM_PROMPT.lower()
    assert "json" in lower_sys
    # Zero hardcoded pronunciations or Discord nickname rules
    assert "je-ga" not in lower_sys
    assert "discord nickname" not in lower_sys
    for idiom in ("俾咗", "夾錢", "平分", "加一", "還錢", "過數", "蚊", "円", "羊", "人仔"):
        assert idiom in PAYMENT_SYSTEM_PROMPT

    prompt = build_payment_user_prompt(
        valid_users=["jaga", "sdr", "larry"],
        speaker="larry",
        base_currency="HKD",
        default_ledger_name="server",
        referenced_text="我俾咗300蚊食飯",
        referenced_speaker="jaga",
        text="in japan group",
        available_groups=[
            {"name": "japan", "base_currency": "JPY", "members": ["jaga", "larry"]}
        ],
    )
    assert "jaga" in prompt and "sdr" in prompt and "larry" in prompt
    assert "referenced_speaker" in prompt.lower()
    assert "我俾咗300蚊食飯" in prompt
    assert "in japan group" in prompt
    assert "japan" in prompt
    assert "JPY" in prompt

    # Unlinked referenced_speaker must stay null, NOT inherit speaker
    unlinked_ref_prompt = build_payment_user_prompt(
        valid_users=["jaga", "larry"],
        speaker="larry",
        referenced_text="我俾咗100蚊",
        referenced_speaker=None,
        text="record this",
    )
    assert "referenced_speaker" in unlinked_ref_prompt.lower()
    assert "null" in unlinked_ref_prompt.lower()


def test_parse_payment_input_gemini_audio_single_step_and_text(monkeypatch):
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_MODEL", "gpt-5-mini")
    monkeypatch.setenv("LLM_AUDIO_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_AUDIO_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("LLM_AUDIO_REASONING_EFFORT", "low")
    monkeypatch.setenv("LLM_TEXT_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_TEXT_MODEL", "gemini-2.5-flash")
    monkeypatch.setenv("LLM_TEXT_REASONING_EFFORT", "off")
    monkeypatch.setenv("GEMINI_API_KEY", "gm-audio-key")

    audio_captured = {}
    audio_payload = json.dumps(
        {
            "transcript": "我同sdr食飯300蚊加一，我俾先",
            "target_group": None,
            "payments": [
                {
                    "ppl_to_pay": ["sdr"],
                    "operation": "owe",
                    "ppl_get_paid": "jaga",
                    "amount": 150,
                    "service_charge": True,
                    "currency": None,
                    "reason": "食飯",
                }
            ],
            "notes": "",
        },
        ensure_ascii=False,
    )

    async def fake_generate_audio(**kwargs):
        audio_captured.update(kwargs)
        return SimpleNamespace(text=audio_payload)

    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(side_effect=fake_generate_audio)
    fake_client.aio.aclose = AsyncMock()
    monkeypatch.setattr("llm.providers.genai.Client", lambda api_key: fake_client)

    audio_bytes = b"OggS-fake-voice-data"
    result = asyncio.run(
        parse_payment_input(
            audio_bytes=audio_bytes,
            audio_mime_type="audio/ogg; codecs=opus",
            audio_filename="voice-message.ogg",
            valid_users=["jaga", "sdr", "larry"],
            speaker="jaga",
        )
    )
    assert isinstance(result, PaymentParseResult)
    assert result.provider == "gemini"
    assert result.model == "gemini-3.5-flash-lite"
    assert result.reasoning_effort == "low"
    assert result.extraction.transcript == "我同sdr食飯300蚊加一，我俾先"
    assert len(result.extraction.payments) == 1
    assert result.extraction.payments[0].ppl_to_pay == ["sdr"]
    assert result.extraction.payments[0].ppl_get_paid == "jaga"
    assert result.extraction.payments[0].amount == 150.0
    assert result.extraction.payments[0].service_charge is True

    assert audio_captured["model"] == "gemini-3.5-flash-lite"
    assert audio_captured["config"].system_instruction == PAYMENT_SYSTEM_PROMPT
    assert audio_captured["config"].response_mime_type == "application/json"
    assert audio_captured["config"].response_schema is PaymentParseExtraction
    assert audio_captured["config"].thinking_config.thinking_level.value == "LOW"
    contents = audio_captured["contents"]
    assert len(contents) == 2
    assert isinstance(contents[0], str)
    assert "jaga" in contents[0]
    assert contents[1].inline_data.data == audio_bytes
    assert contents[1].inline_data.mime_type == "audio/ogg"
    fake_client.aio.aclose.assert_awaited_once()
    fake_client.close.assert_called_once()

    # Text-only call uses LLM_TEXT_* and sends 1 content element (no audio part)
    text_captured = {}
    text_payload = json.dumps(
        {
            "transcript": "",
            "target_group": "japan",
            "payments": [
                {
                    "ppl_to_pay": ["larry"],
                    "operation": "owe",
                    "ppl_get_paid": "jaga",
                    "amount": 1200,
                    "service_charge": False,
                    "currency": "JPY",
                    "reason": "ramen",
                }
            ],
            "notes": "",
        }
    )

    async def fake_generate_text(**kwargs):
        text_captured.update(kwargs)
        return SimpleNamespace(text=text_payload)

    fake_client.aio.models.generate_content = AsyncMock(side_effect=fake_generate_text)
    fake_client.aio.aclose.reset_mock()
    fake_client.close.reset_mock()

    text_result = asyncio.run(
        parse_payment_input(
            text="larry owes me 1200 yen for ramen in japan group",
            valid_users=["jaga", "sdr", "larry"],
            speaker="jaga",
            available_groups=[{"name": "japan", "base_currency": "JPY", "members": ["jaga", "larry"]}],
        )
    )
    assert text_result.provider == "gemini"
    assert text_result.model == "gemini-2.5-flash"
    assert text_result.reasoning_effort == "none"
    assert text_captured["config"].thinking_config.thinking_budget == 0
    assert len(text_captured["contents"]) == 1
    assert text_result.extraction.target_group == "japan"
    assert text_result.extraction.payments[0].currency == "JPY"
    fake_client.aio.aclose.assert_awaited_once()
    fake_client.close.assert_called_once()


def test_parse_payment_input_openai_audio_two_step_and_deepseek_audio_error(monkeypatch):
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("LLM_AUDIO_PROVIDER", "openai")
    monkeypatch.setenv("LLM_AUDIO_MODEL", "gpt-5-mini")
    monkeypatch.setenv("LLM_AUDIO_REASONING_EFFORT", "low")
    monkeypatch.setenv("OPENAI_TRANSCRIBE_MODEL", "gpt-4o-transcribe")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-audio")

    captured = {"closed": False}

    class FakeOpenAIClient:
        def __init__(self, **init_kwargs):
            captured["init"] = init_kwargs
            self.audio = SimpleNamespace(
                transcriptions=SimpleNamespace(create=self._transcribe)
            )
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._chat_create)
            )

        async def _transcribe(self, **req_kwargs):
            captured["stt"] = req_kwargs
            return SimpleNamespace(text="我還咗200蚊俾sdr")

        async def _chat_create(self, **req_kwargs):
            captured["chat"] = req_kwargs
            # Deliberately omit transcript to verify STT transcript fallback
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "transcript": "",
                                    "target_group": None,
                                    "payments": [
                                        {
                                            "ppl_to_pay": ["jaga"],
                                            "operation": "payback",
                                            "ppl_get_paid": "sdr",
                                            "amount": 200,
                                            "service_charge": False,
                                            "currency": None,
                                            "reason": "",
                                        }
                                    ],
                                    "notes": "",
                                }
                            )
                        )
                    )
                ]
            )

        async def close(self):
            captured["closed"] = True

    monkeypatch.setattr("llm.providers.AsyncOpenAI", FakeOpenAIClient)

    result = asyncio.run(
        parse_payment_input(
            audio_bytes=b"fake-mp3-bytes",
            audio_mime_type="audio/mpeg",
            audio_filename="note.mp3",
            audio_speaker="jaga",
            text="in server",
            valid_users=["jaga", "sdr", "larry"],
            speaker="larry",
        )
    )
    assert captured["init"] == {"api_key": "sk-openai-audio"}
    assert captured["stt"]["model"] == "gpt-4o-transcribe"
    assert captured["stt"]["file"] == ("note.mp3", b"fake-mp3-bytes", "audio/mpeg")
    assert "jaga" in captured["stt"]["prompt"] and "sdr" in captured["stt"]["prompt"]
    assert captured["chat"]["model"] == "gpt-5-mini"
    assert captured["chat"]["response_format"] == {"type": "json_object"}
    assert captured["chat"]["reasoning_effort"] == "low"
    assert "temperature" not in captured["chat"]
    assert "我還咗200蚊俾sdr" in captured["chat"]["messages"][1]["content"]
    assert "audio_speaker" in captured["chat"]["messages"][1]["content"].lower()
    assert result.extraction.transcript == "我還咗200蚊俾sdr"
    assert result.extraction.payments[0].operation == "payback"
    assert captured["closed"] is True

    # OpenAI audio shares one timeout across STT + chat steps
    class SlowTwoStepOpenAI(FakeOpenAIClient):
        async def _transcribe(self, **req_kwargs):
            await asyncio.sleep(0.04)
            return SimpleNamespace(text="我俾咗50蚊")

        async def _chat_create(self, **req_kwargs):
            await asyncio.sleep(0.04)
            return await super()._chat_create(**req_kwargs)

    monkeypatch.setattr("llm.providers.AsyncOpenAI", SlowTwoStepOpenAI)
    with pytest.raises(LLMError, match="timed out"):
        asyncio.run(
            parse_payment_input(
                audio_bytes=b"fake-ogg",
                audio_mime_type="audio/ogg",
                valid_users=["jaga", "sdr"],
                speaker="jaga",
                timeout_seconds=0.05,
            )
        )

    # DeepSeek text parses fenced JSON cleanly
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://custom.deepseek.example")
    ds_captured = {"closed": False}

    class FakeDeepSeekClient:
        def __init__(self, **init_kwargs):
            ds_captured["init"] = init_kwargs
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **req_kwargs):
            ds_captured["req"] = req_kwargs
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='```json\n{"transcript":"","target_group":null,"payments":[{"ppl_to_pay":["sdr"],"operation":"owe","ppl_get_paid":"jaga","amount":50,"service_charge":false,"currency":"HKD","reason":"coffee"}],"notes":""}\n```'
                        )
                    )
                ]
            )

        async def close(self):
            ds_captured["closed"] = True

    monkeypatch.setattr("llm.providers.AsyncOpenAI", FakeDeepSeekClient)
    ds_text_res = asyncio.run(
        parse_payment_input(
            text="sdr owes me 50 for coffee",
            valid_users=["jaga", "sdr"],
            speaker="jaga",
            provider="deepseek",
            reasoning_effort="off",
        )
    )
    assert ds_captured["init"]["base_url"] == "https://custom.deepseek.example"
    assert ds_captured["req"]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert ds_text_res.extraction.payments[0].amount == 50.0
    assert ds_captured["closed"] is True

    # DeepSeek audio raises LLMConfigError mentioning LLM_AUDIO_PROVIDER BEFORE opening client
    def fail_if_called(**kwargs):
        raise AssertionError("DeepSeek client should never be instantiated for audio")

    monkeypatch.setattr("llm.providers.AsyncOpenAI", fail_if_called)
    with pytest.raises(LLMConfigError, match="LLM_AUDIO_PROVIDER"):
        asyncio.run(
            parse_payment_input(
                audio_bytes=b"ogg-data",
                audio_mime_type="audio/ogg",
                valid_users=["jaga", "sdr"],
                speaker="jaga",
                provider="deepseek",
            )
        )

    # Also raises LLM_AUDIO_PROVIDER error even when DEEPSEEK_API_KEY is unset
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    with pytest.raises(LLMConfigError, match="LLM_AUDIO_PROVIDER"):
        asyncio.run(
            parse_payment_input(
                audio_bytes=b"ogg-data",
                audio_mime_type="audio/ogg",
                valid_users=["jaga", "sdr"],
                speaker="jaga",
                provider="deepseek",
            )
        )


def test_parse_payment_input_empty_input_timeout_invalid_json_and_secret_redaction(monkeypatch):
    _clear_llm_env(monkeypatch)
    secret = "gm-super-secret-payment-key-777"
    monkeypatch.setenv("GEMINI_API_KEY", secret)

    # Empty / whitespace-only inputs raise LLMError before any network call
    with pytest.raises(LLMError):
        asyncio.run(parse_payment_input(valid_users=["jaga"]))
    with pytest.raises(LLMError):
        asyncio.run(parse_payment_input(text="   ", referenced_text=" \n ", valid_users=["jaga"]))
    with pytest.raises(LLMError):
        asyncio.run(parse_payment_input(audio_bytes=b"", valid_users=["jaga"]))

    # Invalid JSON raises LLMError without leaking key
    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(
        return_value=SimpleNamespace(text="not-json-at-all")
    )
    fake_client.aio.aclose = AsyncMock()
    monkeypatch.setattr("llm.providers.genai.Client", lambda api_key: fake_client)

    with pytest.raises(LLMError, match="invalid JSON") as exc_info:
        asyncio.run(parse_payment_input(text="alice owe bob 10", valid_users=["alice", "bob"], provider="gemini"))
    assert secret not in str(exc_info.value)

    # Timeout raises LLMError
    async def slow_call(**kwargs):
        await asyncio.sleep(0.2)
        return SimpleNamespace(text="{}")

    fake_client.aio.models.generate_content = AsyncMock(side_effect=slow_call)
    with pytest.raises(LLMError, match="timed out"):
        asyncio.run(
            parse_payment_input(
                text="alice owe bob 10",
                valid_users=["alice", "bob"],
                provider="gemini",
                timeout_seconds=0.01,
            )
        )

    # Upstream exception redacts API key and suppresses __cause__
    async def leaking_call(**kwargs):
        raise RuntimeError(f"upstream error with key {secret}")

    fake_client.aio.models.generate_content = AsyncMock(side_effect=leaking_call)
    fake_client.aio.aclose.reset_mock()
    fake_client.close.reset_mock()

    with pytest.raises(LLMError) as exc_info:
        asyncio.run(parse_payment_input(text="alice owe bob 10", valid_users=["alice", "bob"], provider="gemini"))
    assert secret not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    formatted = "".join(traceback.format_exception(exc_info.value))
    assert secret not in formatted
    fake_client.aio.aclose.assert_awaited_once()
    fake_client.close.assert_called_once()


def test_parse_payment_input_openai_text_default_stt_model_and_referenced_only(monkeypatch):
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-text-test")

    captured = {"chat_calls": 0, "closed": 0}

    class FakeOpenAI:
        def __init__(self, **init_kwargs):
            self.audio = SimpleNamespace(
                transcriptions=SimpleNamespace(create=self._transcribe)
            )
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._chat_create)
            )

        async def _transcribe(self, **req_kwargs):
            captured["stt"] = req_kwargs
            return SimpleNamespace(text="")

        async def _chat_create(self, **req_kwargs):
            captured["chat_calls"] += 1
            captured["chat"] = req_kwargs
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "transcript": "",
                                    "target_group": None,
                                    "payments": [
                                        {
                                            "ppl_to_pay": ["larry"],
                                            "operation": "owe",
                                            "ppl_get_paid": "jaga",
                                            "amount": 150,
                                            "service_charge": False,
                                            "currency": None,
                                            "reason": "dinner",
                                        }
                                    ],
                                    "notes": "",
                                }
                            )
                        )
                    )
                ]
            )

        async def close(self):
            captured["closed"] += 1

    monkeypatch.setattr("llm.providers.AsyncOpenAI", FakeOpenAI)

    # OpenAI text-only with referenced_text only (no main text)
    res = asyncio.run(
        parse_payment_input(
            referenced_text="我俾咗300蚊，同larry平分食飯",
            referenced_speaker="jaga",
            valid_users=["jaga", "larry"],
            speaker="larry",
            provider="openai",
        )
    )
    assert res.provider == "openai"
    assert res.model == DEFAULT_MODELS["openai"]
    assert res.reasoning_effort is None
    assert "reasoning_effort" not in captured["chat"]
    assert "temperature" not in captured["chat"]
    assert "referenced_speaker: jaga" in captured["chat"]["messages"][1]["content"]
    assert res.extraction.payments[0].amount == 150.0
    assert captured["chat_calls"] == 1

    # Silent audio with default OPENAI_TRANSCRIBE_MODEL and no filename skips second LLM hop
    silent_res = asyncio.run(
        parse_payment_input(
            audio_bytes=b"silent-ogg",
            audio_mime_type=None,
            audio_filename=None,
            valid_users=["jaga", "larry"],
            speaker="jaga",
            provider="openai",
        )
    )
    assert captured["stt"]["model"] == DEFAULT_OPENAI_TRANSCRIBE_MODEL
    assert captured["stt"]["file"] == ("audio.ogg", b"silent-ogg", "audio/ogg")
    assert captured["chat_calls"] == 1  # no second chat call for silent audio
    assert silent_res.extraction.payments == []
    assert silent_res.extraction.transcript == ""
    assert captured["closed"] == 2


def test_parse_payment_input_gemini_cross_user_audio_speaker_override(monkeypatch):
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "gm-cross-key")
    captured = {}

    async def fake_generate(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            text=json.dumps(
                {
                    "transcript": "我俾咗100蚊",
                    "target_group": "japan",
                    "payments": [],
                    "notes": "",
                },
                ensure_ascii=False,
            )
        )

    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(side_effect=fake_generate)
    fake_client.aio.aclose = AsyncMock()
    monkeypatch.setattr("llm.providers.genai.Client", lambda api_key: fake_client)

    asyncio.run(
        parse_payment_input(
            audio_bytes=b"ogg-voice",
            audio_mime_type="audio/ogg",
            audio_speaker="jaga",
            text="in japan group",
            valid_users=["jaga", "larry"],
            speaker="larry",
            provider="gemini",
        )
    )
    prompt = captured["contents"][0]
    assert "audio_speaker: jaga" in prompt
    assert "speaker: larry" in prompt


def test_llm_module_isolation_does_not_import_constants_firebase_or_payment():
    env = dict(os.environ)
    env["PYTHONPATH"] = "src"
    code = (
        "import sys\n"
        "import llm\n"
        "import llm.models\n"
        "import llm.payment_prompt\n"
        "import llm.providers\n"
        "forbidden = [m for m in sys.modules if m in ('constants', 'firebase_manager', 'discord') or m.startswith('payment.') or m == 'payment']\n"
        "assert not forbidden, f'Forbidden imports loaded: {forbidden}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_constants_per_modality_env_and_help_text():
    import constants

    for attr in (
        "LLM_IMAGE_PROVIDER",
        "LLM_IMAGE_MODEL",
        "LLM_IMAGE_REASONING_EFFORT",
        "LLM_AUDIO_PROVIDER",
        "LLM_AUDIO_MODEL",
        "LLM_AUDIO_REASONING_EFFORT",
        "LLM_TEXT_PROVIDER",
        "LLM_TEXT_MODEL",
        "LLM_TEXT_REASONING_EFFORT",
        "OPENAI_TRANSCRIBE_MODEL",
    ):
        assert hasattr(constants, attr), f"Missing constant {attr}"

    assert len(constants.BOT_INFO_SECTIONS) == 5
    help_text = constants.build_help_embed_text()
    assert len(help_text) < 4096

    payment_section = dict(constants.BOT_INFO_SECTIONS)["Payment"]
    assert "audio" in payment_section.lower()
    assert "@bot" in payment_section.lower()
    assert "voice message" in payment_section.lower()
