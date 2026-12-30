from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import get_args

import pytest

TEST_USER_MAPPING = {
    "jaga": "635760265975169044",
    "larry": "641546398764105759",
    "741": "688994217745580067",
}
from payment.currency import exchange_currency, process_amount
from payment.formatting import (
    build_currency_text,
    build_reason_text,
    format_balance_summary,
    format_confirmation,
    record_to_text,
)
from payment.models import (
    AcquireResult,
    AppliedPayment,
    BatchMetadata,
    ExecutionResult,
    PaymentDraft,
    PreparedPayment,
)
from payment.parsing import (
    AUDIO_EXTENSIONS,
    IMAGE_EXTENSIONS,
    MAX_AUDIO_BYTES,
    find_first_audio_attachment,
    find_first_image_attachment,
    parse_optional_args,
    parse_payment_cmd,
    resolve_audio_mime_type,
)
from payment.router import SourceKind, classify, extract_group_flag, extract_title_hint


@pytest.mark.parametrize(
    ("content", "has_image", "has_prev", "expected"),
    [
        ("!pm", False, False, "ui"),
        ("!pm foo", False, False, "ui"),
        ("!pm", True, False, "image"),
        ("!pm dinner ichiran", True, False, "image"),
        ("!pm dinner at ichiran", True, False, "image"),
        ("!pm larry owe jaga 50 dinner", True, False, "text"),
        ("!pm\njaga owe larry 80", False, False, "text"),
        ("!pm\njaga owe larry 80", True, False, "text"),
        ("!pm\njaga owe larry 80\nlarry owe tom 20", False, False, "text"),
        ("!pm foo\njaga owe larry 80", False, False, "text"),
        ("!pm bad tokens here now", False, False, "text"),
        ("!pm jaga owe larry 80", False, True, "ui"),
        ("!pm", True, True, "ui"),
    ],
)
def test_classify_all_spec_cases(content, has_image, has_prev, expected):
    prev = (
        PaymentDraft("jaga", False, "larry", 10.0, False, "HKD", "")
        if has_prev
        else None
    )
    assert classify(content, has_image=has_image, prev_draft=prev) == expected


@pytest.mark.parametrize(
    ("content", "has_image", "has_audio", "has_prev", "expected"),
    [
        ("!pm", False, True, False, "audio"),
        ("!pm dinner", False, True, False, "audio"),
        ("!pm dinner at ichiran", False, True, False, "audio"),
        ("!pm alice owe bob 50", False, True, False, "text"),
        ("!pm\njaga owe larry 80", False, True, False, "text"),
        ("!pm", True, True, False, "image"),
        ("!pm", False, True, True, "ui"),
    ],
)
def test_classify_audio_cases(content, has_image, has_audio, has_prev, expected):
    prev = (
        PaymentDraft("jaga", False, "larry", 10.0, False, "HKD", "")
        if has_prev
        else None
    )
    assert (
        classify(content, has_image=has_image, has_audio=has_audio, prev_draft=prev)
        == expected
    )


def test_source_kind_and_group_flag_with_audio():
    assert get_args(SourceKind) == ("text", "image", "audio", "ui")
    assert classify(extract_group_flag("!pm -g japan")[1], has_audio=True) == "audio"
    assert (
        classify(extract_group_flag("!pm -g japan dinner")[1], has_audio=True)
        == "audio"
    )


def test_extract_title_hint():
    assert extract_title_hint("!pm") == ""
    assert extract_title_hint("!pm   ") == ""
    assert extract_title_hint("!pm dinner ichiran") == "dinner ichiran"
    assert extract_title_hint("!pm   dinner   ") == "dinner"


def test_parse_payment_cmd_valid_and_invalid():
    users = ["jaga", "larry", "741"]
    draft = parse_payment_cmd(
        ["jaga,larry", "paid", "741", "100/2", "-jpy", "sc", "ramen", "night"], users
    )
    assert draft == PaymentDraft(
        ppl_to_pay="jaga,larry",
        operation_owe=False,
        ppl_get_paid="741",
        amount=50.0,
        service_charge=True,
        currency="JPY",
        reason="ramen night",
    )
    assert parse_payment_cmd(["ghost", "owe", "larry", "10"], users) == "Invalid input for provider!"
    assert parse_payment_cmd(["jaga", "steal", "larry", "10"], users) == "Invalid payment operation!"
    assert parse_payment_cmd(["jaga", "owe", "ghost", "10"], users) == "Invalid input for receiver!"
    assert parse_payment_cmd(["jaga,larry", "owe", "jaga", "10"], users) == "Invalid input: one cannot owe himself!"
    assert parse_payment_cmd(["jaga", "owe", "larry", "10/0"], users) == "Invalid amount: Don't divide zero la..."
    assert parse_payment_cmd(["jaga", "owe", "larry", "0"], users) == "Invalid amount: amount cannot be zero!"
    assert parse_payment_cmd(["jaga", "owe", "larry", "10", "-ZZZ"], users) == "Invalid currency!"
    assert parse_optional_args(["sc", "-JPY", "dinner"]) == (True, "JPY", "dinner")


def test_parse_payment_cmd_additional_edge_cases():
    users = ["jaga", "larry"]
    assert parse_payment_cmd(["jaga", "owe", "larry"], users) == (
        "Invalid input! Expected: <payers> owe/payback <payee> <amount> [currency] [sc] [reason]"
    )
    assert parse_payment_cmd(["jaga", "owe", "larry", "abc"], users) == "Invalid amount!"
    assert parse_payment_cmd(["jaga", "owe", "larry", "10+"], users) == "What have you entered for the amount .-."
    draft = parse_payment_cmd(["jaga", "owe", "larry", "10"], users)
    assert isinstance(draft, PaymentDraft)
    assert isinstance(draft.amount, float)
    assert draft.amount == 10.0
    assert draft.currency == "HKD"
    assert draft.service_charge is False
    assert draft.reason == ""


def test_find_first_image_attachment():
    assert IMAGE_EXTENSIONS == frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
    pdf = SimpleNamespace(content_type="application/pdf", filename="a.png")
    oct_jpg = SimpleNamespace(content_type="application/octet-stream", filename="bill.JPG")
    png = SimpleNamespace(content_type="image/png; charset=utf-8", filename="x.bin")
    no_ct_webp = SimpleNamespace(content_type=None, filename="receipt.webp")
    assert find_first_image_attachment([pdf, oct_jpg, png]) is oct_jpg
    assert find_first_image_attachment([pdf, png]) is png
    assert find_first_image_attachment([no_ct_webp]) is no_ct_webp
    assert find_first_image_attachment([pdf]) is None
    assert find_first_image_attachment([]) is None
    assert find_first_image_attachment(None) is None


def test_find_first_audio_attachment_and_mime_normalization():
    assert AUDIO_EXTENSIONS == frozenset(
        {".ogg", ".opus", ".mp3", ".m4a", ".wav", ".webm", ".flac", ".aac"}
    )
    assert MAX_AUDIO_BYTES == 15 * 1024 * 1024
    pdf = SimpleNamespace(content_type="application/pdf", filename="voice.ogg")
    voice = SimpleNamespace(content_type="audio/ogg; codecs=opus", filename="voice-message.ogg")
    app_ogg = SimpleNamespace(content_type="application/ogg", filename="clip.bin")
    oct_m4a = SimpleNamespace(content_type="application/octet-stream", filename="NOTE.M4A")
    mp4_vid = SimpleNamespace(content_type="video/mp4", filename="video.mp4")

    assert find_first_audio_attachment([pdf, mp4_vid, voice]) is voice
    assert find_first_audio_attachment([app_ogg]) is app_ogg
    assert find_first_audio_attachment([oct_m4a]) is oct_m4a
    assert find_first_audio_attachment([pdf, mp4_vid]) is None

    assert resolve_audio_mime_type("audio/ogg; codecs=opus", None, "voice.ogg") == "audio/ogg"
    assert resolve_audio_mime_type(None, "application/ogg", "clip.bin") == "audio/ogg"
    assert resolve_audio_mime_type("audio/x-m4a", None, "a.m4a") == "audio/m4a"
    assert resolve_audio_mime_type("application/octet-stream", None, "clip.mp3") == "audio/mpeg"
    assert resolve_audio_mime_type(None, None, "unknown.bin") == "audio/ogg"


def test_audio_attachment_and_mime_edge_cases():
    no_ct_opus = SimpleNamespace(content_type=None, filename="voice.opus")
    blank_ct_flac = SimpleNamespace(content_type="   ", filename="clip.FLAC")
    param_only_ct = SimpleNamespace(content_type="; codecs=opus", filename="note.wav")
    app_ogg_param = SimpleNamespace(content_type="application/ogg; codecs=opus", filename="x.bin")
    audio_no_filename = SimpleNamespace(content_type="audio/mpeg", filename=None)
    img_with_mp3_ext = SimpleNamespace(content_type="image/png", filename="fake.mp3")
    oct_txt = SimpleNamespace(content_type="application/octet-stream", filename="readme.txt")

    assert find_first_audio_attachment(None) is None
    assert find_first_audio_attachment([]) is None
    assert find_first_audio_attachment([no_ct_opus]) is no_ct_opus
    assert find_first_audio_attachment([blank_ct_flac]) is blank_ct_flac
    assert find_first_audio_attachment([param_only_ct]) is param_only_ct
    assert find_first_audio_attachment([app_ogg_param]) is app_ogg_param
    assert find_first_audio_attachment([audio_no_filename]) is audio_no_filename
    assert find_first_audio_attachment([img_with_mp3_ext, oct_txt]) is None

    # Alias normalizations from Spec §7.3
    assert resolve_audio_mime_type("audio/x-wav", None, "a.bin") == "audio/wav"
    assert resolve_audio_mime_type("audio/mp4", None, "a.bin") == "audio/m4a"
    assert resolve_audio_mime_type("audio/x-flac", None, "a.bin") == "audio/flac"
    assert resolve_audio_mime_type("application/ogg; codecs=opus", None, "a.bin") == "audio/ogg"

    # Precedence: response_ct > attachment_ct > filename extension > default
    assert resolve_audio_mime_type("audio/wav", "audio/ogg", "a.mp3") == "audio/wav"
    assert (
        resolve_audio_mime_type("application/octet-stream", "audio/webm; codecs=opus", "clip.mp3")
        == "audio/webm"
    )
    assert resolve_audio_mime_type("text/plain", "audio/x-wav", "clip.mp3") == "audio/wav"
    assert resolve_audio_mime_type("audio/; foo=bar", None, "clip.opus") == "audio/opus"

    # Complete extension fallback table
    expected_ext_mimes = {
        "a.ogg": "audio/ogg",
        "a.opus": "audio/opus",
        "a.mp3": "audio/mpeg",
        "a.m4a": "audio/m4a",
        "a.wav": "audio/wav",
        "a.webm": "audio/webm",
        "a.flac": "audio/flac",
        "a.AAC": "audio/aac",
    }
    for fname, expected_mime in expected_ext_mimes.items():
        assert resolve_audio_mime_type(None, None, fname) == expected_mime

    assert resolve_audio_mime_type(None, None, None) == "audio/ogg"
    assert resolve_audio_mime_type(None, None, "") == "audio/ogg"


def test_currency_exchange_and_process_amount(monkeypatch):
    assert exchange_currency("HKD", 50.0) == (50.0, 1.0)
    captured = {}

    class FakeResp:
        def json(self):
            return {"rates": {"HKD": 7.8, "JPY": 156.0}}

    def fake_get(url, *, headers=None, timeout=None):
        captured["timeout"] = timeout
        return FakeResp()

    monkeypatch.setattr("payment.currency.requests.get", fake_get)
    converted, rate = exchange_currency("JPY", 100.0)
    assert captured["timeout"] == 15
    assert rate == 0.05
    assert converted == pytest.approx(5.0)
    assert process_amount(100.0, "JPY", True, exchange_fn=lambda c, a: (a * 0.05, 0.05)) == (5.5, 0.05)


def test_formatting_helpers_and_confirmation_single_vs_multi():
    assert build_reason_text("") == ""
    assert build_reason_text("lunch") == " (lunch)"
    assert build_reason_text("(lunch)") == " (lunch)"
    assert build_reason_text("（lunch）") == " （lunch）"
    assert build_currency_text("HKD", 1.0) == ""
    assert build_currency_text("JPY", 0.05) == " [JPY(1) -> HKD(0.05)]"
    assert "jaga: larry owe jaga $50.0" in record_to_text("jaga", "larry", "owe", "jaga", 50.0, "")

    ts = datetime(2026, 12, 26, 10, 30, 0, tzinfo=timezone.utc)
    full_rec = record_to_text(
        "jaga", "larry", "owe", "jaga", 50.0, " (lunch)", timestamp=ts, currency=" [JPY(1) -> HKD(0.05)]", cancelled=True
    )
    assert full_rec == "[2026-12-26 10:30:00] ** Cancelled **jaga: larry owe jaga $50.0 (lunch) [JPY(1) -> HKD(0.05)]"

    summary = format_balance_summary(
        {"jaga": 50.0, "larry": -50.0, "741": 0.0},
        author_id=int(TEST_USER_MAPPING["jaga"]),
        user_discord_map=TEST_USER_MAPPING,
    )
    assert "> ### **jaga** should receive $*50.0*" in summary
    assert "**741** doesn't need to pay" in summary
    assert "**larry** needs to pay $*50.0*" in summary
    assert format_balance_summary({}) == "Error! No payment records found"

    bad = format_balance_summary({"jaga": 10.0, "larry": -5.0})
    assert "Sum of payments is not zero" in bad and "jaga" in bad

    a1 = AppliedPayment(None, "larry", "jaga", "owe", 50.0, "", "jaga: larry owe jaga $50.0", "-# diff1\n")
    a2 = AppliedPayment(None, "741", "jaga", "owe", 20.0, "", "jaga: 741 owe jaga $20.0", "-# diff2\n")
    single = format_confirmation([a1], user_discord_map=TEST_USER_MAPPING)
    assert "-# Updated records:\n-# diff1\n" in single
    assert f"<@{TEST_USER_MAPPING['larry']}> <@{TEST_USER_MAPPING['jaga']}>" in single

    # Without user_discord_map, mentions are omitted
    single_no_map = format_confirmation([a1])
    assert "<@" not in single_no_map

    multi = format_confirmation([a1, a2], user_discord_map=TEST_USER_MAPPING)
    assert "-# Updated:\n-# diff1\n" in multi and "-# Updated:\n-# diff2\n" in multi
    # Order-preserving deduplicated mentions: larry, jaga, 741 (jaga appears once)
    mention_line = multi.splitlines()[-1]
    assert mention_line == f"-# <@{TEST_USER_MAPPING['larry']}> <@{TEST_USER_MAPPING['jaga']}> <@{TEST_USER_MAPPING['741']}>"

    swapped = AppliedPayment(None, "741", "jaga,larry", "pay back", 50.0, "", "jaga: jaga,larry pay back 741 $50.0", "-# diff\n")
    swapped_conf = format_confirmation([swapped], user_discord_map=TEST_USER_MAPPING)
    assert f"<@{TEST_USER_MAPPING['741']}> <@{TEST_USER_MAPPING['jaga']}> <@{TEST_USER_MAPPING['larry']}>" in swapped_conf


def test_models_defaults_and_fields():
    ts = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)
    draft = PaymentDraft("larry", True, "jaga", 25.0, False, "HKD", "coffee")
    assert draft.ledger_id == "main"
    prepared = PreparedPayment(draft, "larry", "jaga", "owe", 25.0, " (coffee)", "jaga: larry owe jaga $25.0 (coffee)")
    applied = AppliedPayment(draft, "larry", "jaga", "owe", 25.0, " (coffee)", prepared.log_content, "-# diff\n")
    assert applied.log_ref is None

    acquired = AcquireResult(drafts=[draft], errors=[], allows_edit=True)
    assert acquired.cancelled is False
    assert acquired.timed_out is False

    meta = BatchMetadata(
        author_id=123,
        author_name="jaga",
        channel_label="payment",
        command_text="!pm larry owe jaga 25 coffee",
        timestamp=ts,
    )
    assert meta.source_message_id is None
    assert meta.allows_edit is False
    assert meta.embed_image_url is None
    assert meta.extra_log_fields == {}
    assert meta.guild_id is None
    assert meta.ledger_id == "main"
    assert meta.ledger_name == "server"
    assert meta.is_main is True
    assert meta.base_currency == "HKD"
    assert meta.log_channel_id is None
    assert meta.channel_id is None
    assert meta.user_discord_map is None
    assert meta.main_payment_channel_id is None
    assert meta.group_payment_channel_ids == ()

    exec_result = ExecutionResult(applied=[applied], warnings=[])
    assert exec_result.undo_task is None


def test_optional_env_vars_and_clean_import_without_legacy_channel_envs(tmp_path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    for key in ("PAYMENT_CHANNEL_ID", "LOG_CHANNEL_ID", "BOT_OWNER_ID", "PRIVATE_KEY"):
        env.pop(key, None)
    code = (
        "import threading\n"
        "import constants, utils, payment.models, payment.formatting, "
        "payment.currency, payment.parsing, payment.router\n"
        "assert constants.PAYMENT_CHANNEL_ID is None\n"
        "assert constants.LOG_CHANNEL_ID is None\n"
        "assert constants.BOT_OWNER_ID is None\n"
        "assert constants.FIREBASE_KEY['private_key'] == ''\n"
        "assert 'server' in constants.RESERVED_GROUP_NAMES\n"
        "assert len(constants.BOT_INFO_SECTIONS) == 5\n"
        "assert len(constants.build_help_embed_text()) <= 4096\n"
        "assert threading.active_count() == 1\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr
    assert list(tmp_path.iterdir()) == []


def test_optional_env_vars_invalid_and_valid_values(tmp_path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    env["PAYMENT_CHANNEL_ID"] = "  123456  "
    env["LOG_CHANNEL_ID"] = "not-an-int"
    env["BOT_OWNER_ID"] = "   "
    env.pop("PRIVATE_KEY", None)
    code = (
        "import constants\n"
        "assert constants.PAYMENT_CHANNEL_ID == 123456\n"
        "assert constants.LOG_CHANNEL_ID is None\n"
        "assert constants.BOT_OWNER_ID is None\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr


def test_utils_validators_channel_to_text_and_sanitize():
    from utils import (
        channel_to_text,
        get_mapped_name,
        is_valid_group_name,
        is_valid_identifier,
        sanitize_bot_username,
    )

    assert is_valid_identifier("jaga_1-a") is True
    assert is_valid_identifier("Jaga") is False
    assert is_valid_identifier("bad.name") is False
    assert is_valid_identifier("bad/name") is False
    assert is_valid_identifier("jaga\n") is False
    assert is_valid_identifier("") is False
    assert is_valid_identifier("a" * 33) is False
    assert is_valid_group_name("japan-2026") is True
    assert is_valid_group_name("server") is False
    assert is_valid_group_name("main") is False
    assert is_valid_group_name("delete") is False
    assert sanitize_bot_username("Alice Tan!", []) == "alice_tan"
    assert sanitize_bot_username("Alice Tan!", ["alice_tan"]) == "alice_tan_2"
    assert sanitize_bot_username("Alice Tan!", ["Alice_Tan", "alice_tan_2"]) == "alice_tan_3"
    assert sanitize_bot_username("!!!", [], fallback_suffix="9876") == "user_9876"
    assert sanitize_bot_username("a" * 40, ["a" * 32]) == ("a" * 30) + "_2"
    assert get_mapped_name(635760265975169044, TEST_USER_MAPPING) == "jaga"
    assert get_mapped_name(635760265975169044, {}) is None
    assert get_mapped_name("None", {"guest": None}) is None
    assert channel_to_text(SimpleNamespace(id=10), main_payment_channel_id=10) == "payment"
    assert channel_to_text(SimpleNamespace(id=20), main_payment_channel_id=10, group_payment_channel_ids=(20,)) == "payment"
    assert channel_to_text(SimpleNamespace(id=30), main_payment_channel_id=10, group_payment_channel_ids=(20,)) == "others"
    assert channel_to_text(SimpleNamespace(id=None)) == "others"


def test_extract_group_flag_and_classify_preserved():
    from payment.router import extract_group_flag

    assert extract_group_flag("!pm -g japan Ichiran") == ("japan", "!pm Ichiran", None)
    assert extract_group_flag("!pm -g Japan\njaga owe larry 500") == ("japan", "!pm\njaga owe larry 500", None)
    assert extract_group_flag("!pm -g japan larry owe jaga 500 ramen") == ("japan", "!pm larry owe jaga 500 ramen", None)
    assert extract_group_flag("!pm -g japan") == ("japan", "!pm", None)
    assert extract_group_flag("!PM -G Japan") == ("japan", "!PM", None)
    assert extract_group_flag("!pm larry owe jaga 50") == (None, "!pm larry owe jaga 50", None)
    target, _, err = extract_group_flag("!pm -g")
    assert target is None and err is not None
    target_nl, _, err_nl = extract_group_flag("!pm -g\njaga owe larry 500")
    assert target_nl is None and err_nl is not None
    assert classify(extract_group_flag("!pm -g japan\njaga owe larry 500")[1]) == "text"
    assert classify(extract_group_flag("!pm -g japan Ichiran")[1], has_image=True) == "image"
    assert classify(extract_group_flag("!pm -g japan")[1]) == "ui"


def test_cross_currency_exchange_and_base_currency_defaults(monkeypatch):
    assert exchange_currency("JPY", 500.0, to_cur="JPY") == (500.0, 1.0)
    assert exchange_currency("jpy", 500.0, to_cur="JPY") == (500.0, 1.0)

    class FakeResp:
        def json(self):
            return {"rates": {"HKD": 7.8, "JPY": 156.0, "USD": 1.0}}

    monkeypatch.setattr("payment.currency.requests.get", lambda *a, **kw: FakeResp())
    converted, rate = exchange_currency("HKD", 10.0, to_cur="JPY")
    assert rate == 20.0
    assert converted == pytest.approx(200.0)
    assert process_amount(10.0, "HKD", True, base_currency="JPY") == (220.0, 20.0)

    class BadResp:
        def json(self):
            return {"rates": {"HKD": 0.0, "JPY": 156.0}}

    monkeypatch.setattr("payment.currency.requests.get", lambda *a, **kw: BadResp())
    with pytest.raises(ValueError, match="rate"):
        exchange_currency("HKD", 10.0, to_cur="JPY")

    class NanResp:
        def json(self):
            return {"rates": {"HKD": float("nan"), "JPY": 156.0}}

    monkeypatch.setattr("payment.currency.requests.get", lambda *a, **kw: NanResp())
    with pytest.raises(ValueError, match="rate"):
        exchange_currency("HKD", 10.0, to_cur="JPY")

    class MissingResp:
        def json(self):
            return {"rates": {"HKD": 7.8}}

    monkeypatch.setattr("payment.currency.requests.get", lambda *a, **kw: MissingResp())
    with pytest.raises(ValueError, match="rate"):
        exchange_currency("HKD", 10.0, to_cur="JPY")

    class NullRatesResp:
        def json(self):
            return {"rates": None}

    monkeypatch.setattr("payment.currency.requests.get", lambda *a, **kw: NullRatesResp())
    with pytest.raises(ValueError, match="rate"):
        exchange_currency("HKD", 10.0, to_cur="JPY")

    draft = parse_payment_cmd(["jaga", "owe", "larry", "500"], ["jaga", "larry"], base_currency="JPY")
    assert draft.currency == "JPY"
    assert parse_optional_args(["sc", "ramen"], base_currency="JPY") == (True, "JPY", "ramen")
    assert build_currency_text("JPY", 1.0, base_currency="JPY") == ""
    assert build_currency_text("HKD", 20.0, base_currency="JPY") == " [HKD(1) -> JPY(20.0)]"
    titled = format_balance_summary({"jaga": 50.0, "larry": -50.0}, title="Group: japan (JPY)", base_currency="JPY")
    assert titled.startswith("### Group: japan (JPY)\n")


def test_foundation_modules_do_not_import_firebase_or_payment_logic():
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    env.setdefault("BOT_KEY", "test-bot-key")
    env.setdefault("PAYMENT_CHANNEL_ID", "100000000000000001")
    env.setdefault("LOG_CHANNEL_ID", "100000000000000002")
    env.setdefault("PROJECT_ID", "test-project-id")
    env.setdefault("PRIVATE_KEY_ID", "test-private-key-id")
    env.setdefault("PRIVATE_KEY", "test-private-key")
    env.setdefault("CLIENT_EMAIL", "test@test-project-id.iam.gserviceaccount.com")
    env.setdefault("CLIENT_ID", "123456789012345678901")
    env.setdefault("CLIENT_X509_CERT_URL", "https://example.com/cert")
    code = (
        "import sys\n"
        "import payment\n"
        "import payment.models\n"
        "import payment.formatting\n"
        "import payment.currency\n"
        "import payment.parsing\n"
        "import payment.router\n"
        "assert 'firebase_manager' not in sys.modules, 'firebase_manager imported'\n"
        "assert 'payment.payment_logic' not in sys.modules, 'payment.payment_logic imported'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
