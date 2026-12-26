from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from constants import USER_MAPPING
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
    IMAGE_EXTENSIONS,
    find_first_image_attachment,
    parse_optional_args,
    parse_payment_cmd,
)
from payment.router import classify, extract_title_hint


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

    summary = format_balance_summary({"jaga": 50.0, "larry": -50.0, "741": 0.0}, author_id=int(USER_MAPPING["jaga"]))
    assert "> ### **jaga** should receive $*50.0*" in summary
    assert "**741** doesn't need to pay" in summary
    assert "**larry** needs to pay $*50.0*" in summary
    assert format_balance_summary({}) == "Error! No payment records found"

    bad = format_balance_summary({"jaga": 10.0, "larry": -5.0})
    assert "Sum of payments is not zero" in bad and "jaga" in bad

    a1 = AppliedPayment(None, "larry", "jaga", "owe", 50.0, "", "jaga: larry owe jaga $50.0", "-# diff1\n")
    a2 = AppliedPayment(None, "741", "jaga", "owe", 20.0, "", "jaga: 741 owe jaga $20.0", "-# diff2\n")
    single = format_confirmation([a1])
    assert "-# Updated records:\n-# diff1\n" in single
    assert f"<@{USER_MAPPING['larry']}> <@{USER_MAPPING['jaga']}>" in single

    multi = format_confirmation([a1, a2])
    assert "-# Updated:\n-# diff1\n" in multi and "-# Updated:\n-# diff2\n" in multi
    # Order-preserving deduplicated mentions: larry, jaga, 741 (jaga appears once)
    mention_line = multi.splitlines()[-1]
    assert mention_line == f"-# <@{USER_MAPPING['larry']}> <@{USER_MAPPING['jaga']}> <@{USER_MAPPING['741']}>"

    swapped = AppliedPayment(None, "741", "jaga,larry", "pay back", 50.0, "", "jaga: jaga,larry pay back 741 $50.0", "-# diff\n")
    swapped_conf = format_confirmation([swapped])
    assert f"<@{USER_MAPPING['741']}> <@{USER_MAPPING['jaga']}> <@{USER_MAPPING['larry']}>" in swapped_conf


def test_models_defaults_and_fields():
    ts = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)
    draft = PaymentDraft("larry", True, "jaga", 25.0, False, "HKD", "coffee")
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

    exec_result = ExecutionResult(applied=[applied], warnings=[])
    assert exec_result.undo_task is None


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
