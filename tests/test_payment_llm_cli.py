import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from llm import (
    LLMConfigError,
    LLMError,
    ParsedPaymentEntry,
    PaymentParseExtraction,
    PaymentParseResult,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_LLM_SCRIPT = REPO_ROOT / "scripts" / "test_llm.py"
TEST_PAYMENT_LLM_SCRIPT = REPO_ROOT / "scripts" / "test_payment_llm.py"

_FORBIDDEN_ENV_VARS = (
    "BOT_KEY",
    "PAYMENT_CHANNEL_ID",
    "LOG_CHANNEL_ID",
    "PROJECT_ID",
    "PRIVATE_KEY_ID",
    "PRIVATE_KEY",
    "CLIENT_EMAIL",
    "CLIENT_ID",
    "CLIENT_X509_CERT_URL",
)


def _load_script_module(script_path: Path, module_name: str):
    if not script_path.is_file():
        raise FileNotFoundError(f"CLI script not found: {script_path}")
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _clear_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "LLM_PROVIDER",
        "LLM_IMAGE_PROVIDER",
        "LLM_AUDIO_PROVIDER",
        "LLM_TEXT_PROVIDER",
    ):
        monkeypatch.delenv(key, raising=False)


def _clean_subprocess_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in _FORBIDDEN_ENV_VARS
    }
    return env


# ---------------------------------------------------------------------------
# scripts/test_llm.py default --provider resolution
# ---------------------------------------------------------------------------


def test_receipt_cli_llm_image_provider_overrides_llm_provider(monkeypatch):
    mod = _load_script_module(TEST_LLM_SCRIPT, "test_llm_cli_under_test")
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_IMAGE_PROVIDER", "deepseek")

    args = mod.parse_args(["receipt.jpg"])
    assert args.provider == ["deepseek"]


def test_receipt_cli_preserves_llm_provider_when_image_provider_unset_or_blank(
    monkeypatch,
):
    mod = _load_script_module(TEST_LLM_SCRIPT, "test_llm_cli_under_test")
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "openai")

    assert mod.parse_args(["receipt.jpg"]).provider == ["openai"]

    monkeypatch.setenv("LLM_IMAGE_PROVIDER", "   ")
    assert mod.parse_args(["receipt.jpg"]).provider == ["openai"]

    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("LLM_IMAGE_PROVIDER", raising=False)
    assert mod.parse_args(["receipt.jpg"]).provider == ["gemini"]

    monkeypatch.setenv("LLM_IMAGE_PROVIDER", "deepseek")
    assert mod.parse_args(["receipt.jpg", "--provider", "openai"]).provider == [
        "openai"
    ]


# ---------------------------------------------------------------------------
# scripts/test_payment_llm.py argument parsing & provider defaults
# ---------------------------------------------------------------------------


def test_payment_cli_parse_args_text_defaults_and_env_fallback(monkeypatch):
    mod = _load_script_module(
        TEST_PAYMENT_LLM_SCRIPT, "test_payment_llm_cli_under_test"
    )
    _clear_provider_env(monkeypatch)

    # Default fallback -> gemini (ignoring LLM_AUDIO_PROVIDER for text mode)
    monkeypatch.setenv("LLM_AUDIO_PROVIDER", "openai")
    args = mod.parse_args(
        ["--text", "alice owe me 50", "--users", "jaga,alice", "--speaker", "jaga"]
    )
    assert args.text == "alice owe me 50"
    assert args.audio is None
    assert args.users == ["jaga", "alice"]
    assert args.speaker == "jaga"
    assert args.base_currency == "HKD"
    assert args.groups == []
    assert args.provider == ["gemini"]
    assert args.model is None
    assert args.reasoning_effort is None

    # Falls back to LLM_PROVIDER when LLM_TEXT_PROVIDER is unset or blank
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_TEXT_PROVIDER", "   ")
    args = mod.parse_args(["--text", "alice owe me 50", "--users", "jaga,alice"])
    assert args.provider == ["openai"]

    # LLM_TEXT_PROVIDER overrides LLM_PROVIDER
    monkeypatch.setenv("LLM_TEXT_PROVIDER", "deepseek")
    args = mod.parse_args(["--text", "alice owe me 50", "--users", "jaga,alice"])
    assert args.provider == ["deepseek"]


def test_payment_cli_parse_args_audio_groups_and_multiple_providers(monkeypatch):
    mod = _load_script_module(
        TEST_PAYMENT_LLM_SCRIPT, "test_payment_llm_cli_under_test"
    )
    _clear_provider_env(monkeypatch)

    args = mod.parse_args(
        [
            "--audio",
            "clip.ogg",
            "--users",
            "jaga,sdr",
            "--group",
            "japan:JPY:jaga,sdr",
            "--provider",
            "gemini",
            "--provider",
            "openai",
            "--base-currency",
            "jpy",
            "--model",
            "gemini-2.5-flash",
            "--reasoning-effort",
            "low",
        ]
    )
    assert args.audio == "clip.ogg"
    assert args.text is None
    assert args.users == ["jaga", "sdr"]
    assert args.speaker is None
    assert args.base_currency == "JPY"
    assert args.groups == [
        {"name": "japan", "base_currency": "JPY", "members": ["jaga", "sdr"]}
    ]
    assert args.provider == ["gemini", "openai"]
    assert args.model == "gemini-2.5-flash"
    assert args.reasoning_effort == "low"

    # When --provider omitted with --audio, checks LLM_AUDIO_PROVIDER -> LLM_PROVIDER -> gemini
    monkeypatch.setenv("LLM_TEXT_PROVIDER", "deepseek")
    assert mod.parse_args(["--audio", "clip.ogg", "--users", "jaga,sdr"]).provider == [
        "gemini"
    ]

    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    assert mod.parse_args(["--audio", "clip.ogg", "--users", "jaga,sdr"]).provider == [
        "deepseek"
    ]

    monkeypatch.setenv("LLM_AUDIO_PROVIDER", "openai")
    assert mod.parse_args(
        ["--audio", "clip.ogg", "--text", "dinner note", "--users", "jaga,sdr"]
    ).provider == ["openai"]


def test_payment_cli_parse_args_multiple_groups_and_dedup_users(monkeypatch):
    mod = _load_script_module(
        TEST_PAYMENT_LLM_SCRIPT, "test_payment_llm_cli_under_test"
    )
    _clear_provider_env(monkeypatch)

    args = mod.parse_args(
        [
            "--text",
            "dinner in japan",
            "--users",
            " Jaga , sdr , jaga , larry ",
            "--speaker",
            " Jaga ",
            "--group",
            "Japan:jpy:jaga, sdr, jaga",
            "--group",
            "europe:eur:jaga,larry",
        ]
    )
    assert args.users == ["jaga", "sdr", "larry"]
    assert args.speaker == "jaga"
    assert args.groups == [
        {"name": "japan", "base_currency": "JPY", "members": ["jaga", "sdr"]},
        {"name": "europe", "base_currency": "EUR", "members": ["jaga", "larry"]},
    ]


# ---------------------------------------------------------------------------
# scripts/test_payment_llm.py validation & error exit codes
# ---------------------------------------------------------------------------


def test_payment_cli_missing_input_returns_exit_code_1(monkeypatch, capsys):
    mod = _load_script_module(
        TEST_PAYMENT_LLM_SCRIPT, "test_payment_llm_cli_under_test"
    )
    monkeypatch.setattr(mod, "load_dotenv", lambda: None)

    assert mod.main(["--users", "jaga,alice"]) == 1
    assert "ERROR:" in capsys.readouterr().err

    assert mod.main(["--text", "   ", "--users", "jaga,alice"]) == 1
    assert "ERROR:" in capsys.readouterr().err


@pytest.mark.parametrize(
    "bad_group",
    [
        "",
        "japan",
        "japan:JPY",
        "japan:JPY:",
        "japan:JPY: , ",
        ":JPY:jaga,sdr",
        "japan::jaga,sdr",
        "japan:123:jaga,sdr",
        "japan:JP:jaga,sdr",
        "japan:JPY:jaga:extra",
    ],
)
def test_payment_cli_malformed_group_returns_exit_code_1(
    bad_group, monkeypatch, capsys
):
    mod = _load_script_module(
        TEST_PAYMENT_LLM_SCRIPT, "test_payment_llm_cli_under_test"
    )
    monkeypatch.setattr(mod, "load_dotenv", lambda: None)

    rc = mod.main(
        ["--text", "alice owe me 50", "--users", "jaga,alice", "--group", bad_group]
    )
    assert rc == 1
    assert "ERROR:" in capsys.readouterr().err


def test_payment_cli_invalid_users_currency_or_provider_returns_exit_code_1(
    monkeypatch, capsys
):
    mod = _load_script_module(
        TEST_PAYMENT_LLM_SCRIPT, "test_payment_llm_cli_under_test"
    )
    monkeypatch.setattr(mod, "load_dotenv", lambda: None)

    assert mod.main(["--text", "hi", "--users", " , "]) == 1
    assert "ERROR:" in capsys.readouterr().err

    assert (
        mod.main(["--text", "hi", "--users", "jaga,alice", "--base-currency", "123"])
        == 1
    )
    assert "ERROR:" in capsys.readouterr().err

    assert (
        mod.main(["--text", "hi", "--users", "jaga,alice", "--provider", "   "]) == 1
    )
    assert "ERROR:" in capsys.readouterr().err


def test_payment_cli_audio_file_validation_errors(tmp_path, capsys, monkeypatch):
    mod = _load_script_module(
        TEST_PAYMENT_LLM_SCRIPT, "test_payment_llm_cli_under_test"
    )
    monkeypatch.setattr(mod, "load_dotenv", lambda: None)

    # Missing audio file
    missing = tmp_path / "does_not_exist.ogg"
    assert mod.main(["--audio", str(missing), "--users", "jaga,alice"]) == 1
    assert "not found" in capsys.readouterr().err.lower()

    # Empty audio file
    empty_file = tmp_path / "empty.ogg"
    empty_file.write_bytes(b"")
    assert mod.main(["--audio", str(empty_file), "--users", "jaga,alice"]) == 1
    assert "empty" in capsys.readouterr().err.lower()

    # Oversized (> 15 MB) audio file (sparse file via truncate -> fast, zero real disk cost)
    oversized = tmp_path / "huge.ogg"
    with oversized.open("wb") as fh:
        fh.truncate(15 * 1024 * 1024 + 1)
    assert mod.main(["--audio", str(oversized), "--users", "jaga,alice"]) == 1
    err = capsys.readouterr().err.lower()
    assert "15 mb" in err or "too large" in err

    # Unreadable audio file (OSError on read)
    unreadable = tmp_path / "unreadable.ogg"
    unreadable.write_bytes(b"OggS\x00\x02")

    orig_read_bytes = Path.read_bytes

    def fail_read_bytes(self):
        if self == unreadable:
            raise PermissionError("permission denied")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fail_read_bytes)
    assert mod.main(["--audio", str(unreadable), "--users", "jaga,alice"]) == 1
    assert "error:" in capsys.readouterr().err.lower()


def test_payment_cli_resolve_audio_mime_types(monkeypatch):
    mod = _load_script_module(
        TEST_PAYMENT_LLM_SCRIPT, "test_payment_llm_cli_under_test"
    )
    expected = {
        "voice.ogg": "audio/ogg",
        "voice.opus": "audio/opus",
        "clip.mp3": "audio/mpeg",
        "memo.m4a": "audio/m4a",
        "rec.wav": "audio/wav",
        "note.webm": "audio/webm",
        "hi.flac": "audio/flac",
        "stream.aac": "audio/aac",
        "unknown.bin": "audio/ogg",
    }
    for filename, expected_mime in expected.items():
        assert mod.resolve_audio_mime(Path(filename)) == expected_mime

    # Stdlib mimetypes fallback + alias normalization
    monkeypatch.setattr(mod.mimetypes, "guess_type", lambda _p: ("audio/mp4", None))
    assert mod.resolve_audio_mime(Path("clip.custom")) == "audio/m4a"

    monkeypatch.setattr(mod.mimetypes, "guess_type", lambda _p: ("audio/basic", None))
    assert mod.resolve_audio_mime(Path("clip.custom")) == "audio/basic"


# ---------------------------------------------------------------------------
# scripts/test_payment_llm.py execution & output formatting
# ---------------------------------------------------------------------------


def test_payment_cli_main_loads_dotenv_before_resolving_default_provider(
    monkeypatch, capsys
):
    mod = _load_script_module(
        TEST_PAYMENT_LLM_SCRIPT, "test_payment_llm_cli_under_test"
    )
    _clear_provider_env(monkeypatch)
    dotenv_called = False
    captured_provider: list[str] = []

    def fake_load_dotenv():
        nonlocal dotenv_called
        dotenv_called = True
        monkeypatch.setenv("LLM_TEXT_PROVIDER", "deepseek")

    async def fake_parse(**kwargs):
        captured_provider.append(kwargs["provider"])
        return PaymentParseResult(
            extraction=PaymentParseExtraction(payments=[]),
            provider=kwargs["provider"],
            model="deepseek-flash",
            reasoning_effort=None,
            latency_ms=50,
        )

    monkeypatch.setattr(mod, "load_dotenv", fake_load_dotenv)
    monkeypatch.setattr(mod, "parse_payment_input", fake_parse)

    rc = mod.main(["--text", "alice owe me 50", "--users", "jaga,alice"])
    assert rc == 0
    assert dotenv_called is True
    assert captured_provider == ["deepseek"]
    assert "provider:         deepseek" in capsys.readouterr().out


def test_payment_cli_main_text_and_audio_execution(tmp_path, monkeypatch, capsys):
    mod = _load_script_module(
        TEST_PAYMENT_LLM_SCRIPT, "test_payment_llm_cli_under_test"
    )
    _clear_provider_env(monkeypatch)
    monkeypatch.setattr(mod, "load_dotenv", lambda: None)

    calls: list[dict] = []

    async def fake_parse_payment_input(**kwargs):
        calls.append(kwargs)
        extraction = PaymentParseExtraction(
            transcript="我同sdr食飯300蚊加一，我俾先" if kwargs.get("audio_bytes") else "",
            target_group="japan" if kwargs.get("available_groups") else None,
            payments=[
                ParsedPaymentEntry(
                    ppl_to_pay=["sdr"],
                    operation="owe",
                    ppl_get_paid="jaga",
                    amount=150.0,
                    service_charge=True,
                    currency="JPY",
                    reason="食飯",
                )
            ],
            notes="",
        )
        return PaymentParseResult(
            extraction=extraction,
            provider=kwargs["provider"],
            model=kwargs.get("model") or "gemini-3.5-flash-lite",
            reasoning_effort=kwargs.get("reasoning_effort"),
            latency_ms=421,
        )

    monkeypatch.setattr(mod, "parse_payment_input", fake_parse_payment_input)

    # 1. Text invocation
    rc = mod.main(
        [
            "--text",
            "我同sdr食飯300蚊加一，我俾先",
            "--users",
            "jaga,sdr,larry",
            "--speaker",
            "jaga",
            "--provider",
            "gemini",
            "--reasoning-effort",
            "low",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "=== Provider: gemini ===" in out
    assert "provider:         gemini" in out
    assert "model:            gemini-3.5-flash-lite" in out
    assert "reasoning_effort: low" in out
    assert "latency_ms:       421" in out
    json_block = out.split("extraction:\n", 1)[1].strip()
    parsed_json = json.loads(json_block)
    assert parsed_json["payments"][0]["ppl_to_pay"] == ["sdr"]
    assert parsed_json["payments"][0]["amount"] == 150.0
    assert calls[0]["text"] == "我同sdr食飯300蚊加一，我俾先"
    assert calls[0]["audio_bytes"] is None
    assert calls[0]["valid_users"] == ["jaga", "sdr", "larry"]
    assert calls[0]["speaker"] == "jaga"
    assert calls[0]["base_currency"] == "HKD"
    assert calls[0]["available_groups"] is None

    # 2. Audio + group + note invocation
    calls.clear()
    audio_file = tmp_path / "voice.ogg"
    audio_file.write_bytes(b"OggS-fake-audio-payload")

    rc = mod.main(
        [
            "--audio",
            str(audio_file),
            "--text",
            "dinner note",
            "--users",
            "jaga,sdr",
            "--speaker",
            "jaga",
            "--group",
            "japan:JPY:jaga,sdr",
            "--provider",
            "gemini",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "我同sdr食飯300蚊加一" in out
    assert calls[0]["audio_bytes"] == b"OggS-fake-audio-payload"
    assert calls[0]["audio_mime_type"] == "audio/ogg"
    assert calls[0]["audio_filename"] == "voice.ogg"
    assert calls[0]["text"] == "dinner note"
    assert calls[0]["available_groups"] == [
        {"name": "japan", "base_currency": "JPY", "members": ["jaga", "sdr"]}
    ]


def test_payment_cli_exit_code_partial_and_total_provider_failures(
    monkeypatch, capsys
):
    mod = _load_script_module(
        TEST_PAYMENT_LLM_SCRIPT, "test_payment_llm_cli_under_test"
    )
    _clear_provider_env(monkeypatch)
    monkeypatch.setattr(mod, "load_dotenv", lambda: None)

    # One fails, one succeeds -> exit code 0
    async def partial_parse(**kwargs):
        if kwargs["provider"] == "deepseek":
            raise LLMConfigError("missing key")
        return PaymentParseResult(
            extraction=PaymentParseExtraction(payments=[]),
            provider=kwargs["provider"],
            model="gpt-5-mini",
            reasoning_effort=None,
            latency_ms=100,
        )

    monkeypatch.setattr(mod, "parse_payment_input", partial_parse)
    rc = mod.main(
        [
            "--text",
            "alice owe me 50",
            "--users",
            "jaga,alice",
            "--provider",
            "deepseek",
            "--provider",
            "openai",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert "ERROR: missing key" in captured.err
    assert "provider:         openai" in captured.out

    # All fail (LLMError + unexpected Exception) -> exit code 1
    async def all_fail(**kwargs):
        if kwargs["provider"] == "gemini":
            raise LLMError("upstream failed")
        raise RuntimeError("boom")

    monkeypatch.setattr(mod, "parse_payment_input", all_fail)
    rc = mod.main(
        [
            "--text",
            "alice owe me 50",
            "--users",
            "jaga,alice",
            "--provider",
            "gemini",
            "--provider",
            "openai",
        ]
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "ERROR: upstream failed" in err
    assert "ERROR (RuntimeError): boom" in err


# ---------------------------------------------------------------------------
# Subprocess standalone isolation check (ZERO Discord / Firebase env vars)
# ---------------------------------------------------------------------------


def test_payment_cli_help_and_import_isolated_from_discord_and_firebase(tmp_path):
    clean_env = _clean_subprocess_env()
    for forbidden in _FORBIDDEN_ENV_VARS:
        assert forbidden not in clean_env

    # 1. --help exits 0 with zero Discord/Firebase env vars and no repo .env
    help_proc = subprocess.run(
        [sys.executable, str(TEST_PAYMENT_LLM_SCRIPT), "--help"],
        cwd=tmp_path,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr
    for flag in (
        "--text",
        "--audio",
        "--users",
        "--speaker",
        "--base-currency",
        "--group",
        "--provider",
        "--model",
        "--reasoning-effort",
    ):
        assert flag in help_proc.stdout

    # 2. Loading the script must never import constants, firebase_manager, discord, or payment.*
    probe = (
        "import importlib.util, json, sys; "
        f"spec = importlib.util.spec_from_file_location('cli', {str(TEST_PAYMENT_LLM_SCRIPT)!r}); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "bad = [m for m in sys.modules if m in {'constants', 'firebase_manager', 'discord', 'payment'} "
        "or m.startswith('discord.') or m.startswith('payment.')]; "
        "print(json.dumps(sorted(bad)))"
    )
    import_proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=tmp_path,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert import_proc.returncode == 0, import_proc.stderr
    assert json.loads(import_proc.stdout) == []
