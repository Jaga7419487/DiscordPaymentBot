import importlib
import sys

import pytest

from split_math import (
    DebtorShare,
    DirectPaymentResult,
    PaybackResult,
    SplitResult,
    SplitValidationError,
    compute_direct_payment,
    compute_payback,
    compute_split,
    evaluate_amount_expression,
    normalize_split_items,
)

USERS = ["jaga", "larry", "741", "sdr"]
CURRENCIES = {
    "HKD": "Hong Kong Dollar",
    "JPY": "Japanese Yen",
    "USD": "United States Dollar",
}


def test_equal_split_with_payer_exclusion_and_service_charge():
    result = compute_split(
        payer="jaga",
        currency="HKD",
        service_charge=True,
        items=[
            {"name": "Tonkotsu Ramen", "price": 98, "owners": ["jaga", "larry"]},
            {"name": "Gyoza", "price": 42, "owners": ["larry", "741"]},
        ],
        valid_users=USERS,
        supported_currencies=CURRENCIES,
    )
    assert isinstance(result, SplitResult)
    assert result.payer == "jaga"
    assert result.currency == "HKD"
    assert result.service_charge is True
    assert result.exchange_rate == 1.0
    assert result.records == [
        DebtorShare(debtor="741", amount=23.1),
        DebtorShare(debtor="larry", amount=77.0),
    ]


def test_duplicate_owners_on_single_item_are_deduplicated():
    result = compute_split(
        payer="jaga",
        currency="HKD",
        service_charge=False,
        items=[
            {"name": "Coffee", "price": 50, "owners": ["larry", "larry"]},
            {"name": "Cake", "price": 60, "owners": ["jaga", "741", "741"]},
        ],
        valid_users=USERS,
        supported_currencies=CURRENCIES,
    )
    assert result.records == [
        DebtorShare(debtor="741", amount=30.0),
        DebtorShare(debtor="larry", amount=50.0),
    ]


def test_negative_discount_reduces_debtor_net_subtotal():
    result = compute_split(
        payer="jaga",
        currency="HKD",
        service_charge=False,
        items=[
            {"name": "Ramen", "price": 100, "owners": ["larry"]},
            {"name": "Coupon", "price": -20, "owners": ["larry"]},
        ],
        valid_users=USERS,
        supported_currencies=CURRENCIES,
    )
    assert result.records == [DebtorShare(debtor="larry", amount=80.0)]


def test_zero_net_debtor_is_skipped_when_another_debtor_owes_positive():
    result = compute_split(
        payer="jaga",
        currency="HKD",
        service_charge=False,
        items=[
            {"name": "Tea", "price": 50, "owners": ["larry"]},
            {"name": "Coupon", "price": -50, "owners": ["larry"]},
            {"name": "Cake", "price": 40, "owners": ["741"]},
        ],
        valid_users=USERS,
        supported_currencies=CURRENCIES,
    )
    assert result.records == [DebtorShare(debtor="741", amount=40.0)]


def test_floating_point_cancellation_to_zero_is_skipped():
    result = compute_split(
        payer="jaga",
        currency="HKD",
        service_charge=False,
        items=[
            {"name": "A", "price": 0.1, "owners": ["larry"]},
            {"name": "B", "price": 0.2, "owners": ["larry"]},
            {"name": "Discount", "price": -0.3, "owners": ["larry"]},
            {"name": "Cake", "price": 40, "owners": ["741"]},
        ],
        valid_users=USERS,
        supported_currencies=CURRENCIES,
    )
    assert result.records == [DebtorShare(debtor="741", amount=40.0)]


def test_negative_net_debtor_raises_naming_debtor():
    with pytest.raises(SplitValidationError, match="larry"):
        compute_split(
            payer="jaga",
            currency="HKD",
            service_charge=False,
            items=[
                {"name": "Snack", "price": 20, "owners": ["larry"]},
                {"name": "Huge Coupon", "price": -50, "owners": ["larry"]},
                {"name": "Cake", "price": 40, "owners": ["741"]},
            ],
            valid_users=USERS,
            supported_currencies=CURRENCIES,
        )


def test_all_items_assigned_only_to_payer_raises():
    with pytest.raises(SplitValidationError):
        compute_split(
            payer="jaga",
            currency="HKD",
            service_charge=False,
            items=[{"name": "Solo Meal", "price": 80, "owners": ["jaga"]}],
            valid_users=USERS,
            supported_currencies=CURRENCIES,
        )


def test_all_debtors_netting_to_zero_raises():
    with pytest.raises(SplitValidationError):
        compute_split(
            payer="jaga",
            currency="HKD",
            service_charge=False,
            items=[
                {"name": "Tea", "price": 50, "owners": ["larry"]},
                {"name": "Voucher", "price": -50, "owners": ["larry"]},
            ],
            valid_users=USERS,
            supported_currencies=CURRENCIES,
        )


def test_currency_conversion_and_rounding():
    result = compute_split(
        payer="jaga",
        currency="jpy",
        service_charge=True,
        items=[
            {"name": "Sushi", "price": 1000, "owners": ["larry", "741", "sdr"]},
        ],
        valid_users=USERS,
        supported_currencies=CURRENCIES,
        unified_currency="HKD",
        exchange_rate=0.052345,
        round_dp=3,
    )
    assert result.currency == "JPY"
    assert result.exchange_rate == 0.052345
    expected = round((1000 / 3) * 1.1 * 0.052345, 3)
    assert result.records == [
        DebtorShare(debtor="741", amount=expected),
        DebtorShare(debtor="larry", amount=expected),
        DebtorShare(debtor="sdr", amount=expected),
    ]

    unified = compute_split(
        payer="jaga",
        currency="HKD",
        service_charge=False,
        items=[{"name": "Lunch", "price": 100, "owners": ["larry"]}],
        valid_users=USERS,
        supported_currencies=CURRENCIES,
        unified_currency="HKD",
        exchange_rate=7.8,
        round_dp=3,
    )
    assert unified.exchange_rate == 1.0
    assert unified.records == [DebtorShare(debtor="larry", amount=100.0)]


@pytest.mark.parametrize(
    "kwargs",
    [
        # Invalid payer
        {
            "payer": "ghost",
            "currency": "HKD",
            "service_charge": False,
            "items": [{"name": "A", "price": 10, "owners": ["larry"]}],
        },
        # Unknown currency
        {
            "payer": "jaga",
            "currency": "XYZ",
            "service_charge": False,
            "items": [{"name": "A", "price": 10, "owners": ["larry"]}],
        },
        # Empty items
        {
            "payer": "jaga",
            "currency": "HKD",
            "service_charge": False,
            "items": [],
        },
        # Zero price
        {
            "payer": "jaga",
            "currency": "HKD",
            "service_charge": False,
            "items": [{"name": "A", "price": 0, "owners": ["larry"]}],
        },
        # NaN price
        {
            "payer": "jaga",
            "currency": "HKD",
            "service_charge": False,
            "items": [{"name": "A", "price": float("nan"), "owners": ["larry"]}],
        },
        # +Inf price
        {
            "payer": "jaga",
            "currency": "HKD",
            "service_charge": False,
            "items": [{"name": "A", "price": float("inf"), "owners": ["larry"]}],
        },
        # -Inf price
        {
            "payer": "jaga",
            "currency": "HKD",
            "service_charge": False,
            "items": [{"name": "A", "price": float("-inf"), "owners": ["larry"]}],
        },
        # Bool price
        {
            "payer": "jaga",
            "currency": "HKD",
            "service_charge": False,
            "items": [{"name": "A", "price": True, "owners": ["larry"]}],
        },
        # Empty owners
        {
            "payer": "jaga",
            "currency": "HKD",
            "service_charge": False,
            "items": [{"name": "A", "price": 10, "owners": []}],
        },
        # String owners instead of list
        {
            "payer": "jaga",
            "currency": "HKD",
            "service_charge": False,
            "items": [{"name": "A", "price": 10, "owners": "larry"}],
        },
        # Unknown owner
        {
            "payer": "jaga",
            "currency": "HKD",
            "service_charge": False,
            "items": [{"name": "A", "price": 10, "owners": ["unknown_user"]}],
        },
        # Non-positive exchange rate
        {
            "payer": "jaga",
            "currency": "USD",
            "service_charge": False,
            "items": [{"name": "A", "price": 10, "owners": ["larry"]}],
            "exchange_rate": 0,
        },
        # Non-finite exchange rate
        {
            "payer": "jaga",
            "currency": "USD",
            "service_charge": False,
            "items": [{"name": "A", "price": 10, "owners": ["larry"]}],
            "exchange_rate": float("nan"),
        },
    ],
)
def test_compute_split_rejects_invalid_inputs(kwargs):
    with pytest.raises(SplitValidationError):
        compute_split(
            valid_users=USERS,
            supported_currencies=CURRENCIES,
            **kwargs,
        )


def test_constants_env_parsing_and_koyeb_untouched():
    was_loaded = "constants" in sys.modules
    constants_mod = sys.modules.get("constants")
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)
            for var in (
                "APP_PUBLIC_URL",
                "LLM_PROVIDER",
                "LLM_MODEL",
                "LLM_REASONING_EFFORT",
                "LLM_TIMEOUT_SECONDS",
                "GEMINI_API_KEY",
                "OPENAI_API_KEY",
                "DEEPSEEK_API_KEY",
                "DEEPSEEK_BASE_URL",
            ):
                mp.delenv(var, raising=False)
            mp.setenv("KOYEB_PUBLIC_LINK", "https://existing-koyeb.example.com")

            import constants as constants_mod

            importlib.reload(constants_mod)
            assert constants_mod.KOYEB_PUBLIC_LINK == "https://existing-koyeb.example.com"
            assert constants_mod.APP_PUBLIC_URL == ""
            assert constants_mod.LLM_PROVIDER == "gemini"
            assert constants_mod.LLM_MODEL == ""
            assert constants_mod.LLM_REASONING_EFFORT == ""
            assert constants_mod.LLM_TIMEOUT_SECONDS == 45.0
            assert constants_mod.GEMINI_API_KEY == ""
            assert constants_mod.OPENAI_API_KEY == ""
            assert constants_mod.DEEPSEEK_API_KEY == ""
            assert constants_mod.DEEPSEEK_BASE_URL == "https://api.deepseek.com"
            assert constants_mod.SESSION_TTL_SECONDS == 2 * 60 * 60

            mp.setenv("APP_PUBLIC_URL", " https://bot.example.com/ ")
            mp.setenv("LLM_PROVIDER", "  OpenAI ")
            mp.setenv("LLM_MODEL", " gpt-5-mini ")
            mp.setenv("LLM_REASONING_EFFORT", " low ")
            mp.setenv("LLM_TIMEOUT_SECONDS", "not-a-float")
            mp.setenv("DEEPSEEK_BASE_URL", " https://custom.deepseek.example ")
            importlib.reload(constants_mod)

            assert constants_mod.APP_PUBLIC_URL == "https://bot.example.com"
            assert constants_mod.LLM_PROVIDER == "openai"
            assert constants_mod.LLM_MODEL == "gpt-5-mini"
            assert constants_mod.LLM_REASONING_EFFORT == "low"
            assert constants_mod.LLM_TIMEOUT_SECONDS == 45.0
            assert constants_mod.DEEPSEEK_BASE_URL == "https://custom.deepseek.example"
            assert constants_mod.KOYEB_PUBLIC_LINK == "https://existing-koyeb.example.com"

            mp.setenv("LLM_TIMEOUT_SECONDS", "60.5")
            importlib.reload(constants_mod)
            assert constants_mod.LLM_TIMEOUT_SECONDS == 60.5
    finally:
        if was_loaded and constants_mod is not None:
            importlib.reload(constants_mod)
        elif not was_loaded:
            sys.modules.pop("constants", None)

    assert (
        "constants" not in sys.modules
        or sys.modules["constants"].APP_PUBLIC_URL != "https://bot.example.com"
    )


def test_split_math_does_not_import_firebase_manager():
    import os
    import subprocess
    from pathlib import Path

    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            'import sys, split_math; assert "firebase_manager" not in sys.modules',
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_evaluate_amount_expression_valid_and_fullwidth():
    import math

    assert evaluate_amount_expression("120+35") == 155.0
    assert evaluate_amount_expression("300/2 - 10*3") == 120.0
    assert evaluate_amount_expression("（100+20）/2") == 60.0
    assert evaluate_amount_expression("  -12.5 + 2.5 ") == -10.0
    assert evaluate_amount_expression(42.5) == 42.5
    assert evaluate_amount_expression(42) == 42.0
    assert evaluate_amount_expression(".5 + .5") == 1.0
    assert evaluate_amount_expression("+10 * -2") == -20.0
    assert evaluate_amount_expression("--5") == 5.0
    assert evaluate_amount_expression("(" * 16 + "1" + ")" * 16) == 1.0
    zero_res = evaluate_amount_expression("-0")
    assert zero_res == 0.0
    assert math.copysign(1.0, zero_res) == 1.0


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "10/(5-5)",
        "10 / 0.0000000000001",
        "((1+2)",
        "1+2)",
        "()",
        "1.2.3",
        ".",
        "1.",
        "1 2",
        "(1+2)(3+4)",
        "abc",
        "1e3",
        "1e309",
        "1**2",
        "1+" * 35 + "1",
        "1+" * 32 + "1",
        "(" * 17 + "1" + ")" * 17,
        "(" * 20 + "1" + ")" * 20,
        "1" + "+1" * 60,
        "1" * 101,
        "²",
        True,
        False,
        None,
        float("inf"),
        float("-inf"),
        float("nan"),
        10**400,
        -(10**400),
    ],
)
def test_evaluate_amount_expression_rejects_invalid(bad):
    with pytest.raises(SplitValidationError):
        evaluate_amount_expression(bad)


def test_normalize_split_items_evaluates_strings_and_preserves_numbers():
    raw_items = [
        {"name": "Ramen", "price": "100+20", "owners": ["jaga", "larry"]},
        {"name": "Gyoza", "price": "（60+40）/2", "owners": ["larry"]},
        {"name": "Drink", "price": 30, "owners": ["741"]},
        {"name": "Coupon", "price": -10.5, "owners": ["larry"]},
    ]
    normalized = normalize_split_items(raw_items)
    assert normalized == [
        {"name": "Ramen", "price": 120.0, "owners": ["jaga", "larry"]},
        {"name": "Gyoza", "price": 50.0, "owners": ["larry"]},
        {"name": "Drink", "price": 30, "owners": ["741"]},
        {"name": "Coupon", "price": -10.5, "owners": ["larry"]},
    ]
    # Does not mutate input dicts
    assert raw_items[0]["price"] == "100+20"

    split = compute_split(
        payer="jaga",
        currency="HKD",
        service_charge=False,
        items=normalized,
        valid_users=USERS,
        supported_currencies=CURRENCIES,
    )
    assert split.records == [
        DebtorShare(debtor="741", amount=30.0),
        DebtorShare(debtor="larry", amount=99.5),
    ]


@pytest.mark.parametrize(
    "bad_items",
    [
        "not-a-list",
        ["not-a-dict"],
        [{"name": "Bad expr", "price": "10/0", "owners": ["larry"]}],
        [{"name": "Empty expr", "price": "", "owners": ["larry"]}],
        [{"name": "Bool price", "price": True, "owners": ["larry"]}],
        [{"name": "None price", "price": None, "owners": ["larry"]}],
        [{"name": "NaN price", "price": float("nan"), "owners": ["larry"]}],
        [{"name": "Inf price", "price": float("inf"), "owners": ["larry"]}],
        [{"name": "Oversized int price", "price": 10**400, "owners": ["larry"]}],
    ],
)
def test_normalize_split_items_rejects_invalid(bad_items):
    with pytest.raises(SplitValidationError):
        normalize_split_items(bad_items)


def test_compute_payback_valid_sc_fx_and_dedup():
    res = compute_payback(
        payers=["larry", "741", "larry"],
        payee="jaga",
        amount="100+50",
        currency="JPY",
        service_charge=True,
        valid_users=USERS,
        supported_currencies=CURRENCIES,
        unified_currency="HKD",
        exchange_rate=0.05,
        round_dp=3,
    )
    assert isinstance(res, PaybackResult)
    assert res.payers == ["larry", "741"]
    assert res.payee == "jaga"
    assert res.currency == "JPY"
    assert res.service_charge is True
    assert res.exchange_rate == 0.05
    assert res.amount == 8.25  # 150 * 1.1 * 0.05

    unified = compute_payback(
        payers=["larry"],
        payee="jaga",
        amount=50,
        currency="hkd",
        service_charge=False,
        valid_users=USERS,
        supported_currencies=CURRENCIES,
        unified_currency="HKD",
        exchange_rate=7.8,
        round_dp=3,
    )
    assert unified.currency == "HKD"
    assert unified.exchange_rate == 1.0
    assert unified.amount == 50.0


def test_compute_payback_rejects_self_payback_and_non_positive():
    with pytest.raises(SplitValidationError):
        compute_payback(["jaga"], "jaga", 50, "HKD", False, USERS, CURRENCIES)
    with pytest.raises(SplitValidationError):
        compute_payback(["larry", "jaga"], "jaga", 50, "HKD", False, USERS, CURRENCIES)
    with pytest.raises(SplitValidationError):
        compute_payback(["larry"], "jaga", "-10", "HKD", False, USERS, CURRENCIES)
    with pytest.raises(SplitValidationError):
        compute_payback(["larry"], "jaga", "50-50", "HKD", False, USERS, CURRENCIES)
    with pytest.raises(SplitValidationError):
        compute_payback([], "jaga", 50, "HKD", False, USERS, CURRENCIES)
    with pytest.raises(SplitValidationError):
        compute_payback("larry", "jaga", 50, "HKD", False, USERS, CURRENCIES)
    with pytest.raises(SplitValidationError):
        compute_payback(["ghost"], "jaga", 50, "HKD", False, USERS, CURRENCIES)
    with pytest.raises(SplitValidationError):
        compute_payback(["larry"], "ghost", 50, "HKD", False, USERS, CURRENCIES)
    with pytest.raises(SplitValidationError):
        compute_payback(["larry"], "jaga", 50, "XYZ", False, USERS, CURRENCIES)
    with pytest.raises(SplitValidationError):
        compute_payback(["larry"], "jaga", 50, "USD", False, USERS, CURRENCIES, exchange_rate=0)
    with pytest.raises(SplitValidationError):
        compute_payback(["larry"], "jaga", 50, "USD", False, USERS, CURRENCIES, exchange_rate=10**400)
    with pytest.raises(SplitValidationError):
        compute_payback(["larry"], "jaga", 10**400, "HKD", False, USERS, CURRENCIES)
    with pytest.raises(SplitValidationError):
        compute_payback(["larry"], "jaga", "abc", "HKD", False, USERS, CURRENCIES)
    with pytest.raises(SplitValidationError):
        compute_payback(["larry"], "jaga", 0.0001, "HKD", False, USERS, CURRENCIES, round_dp=3)


def test_compute_direct_payment_owe_and_payback():
    owe_res = compute_direct_payment(
        payers=["larry", "741", "larry"],
        payee="jaga",
        amount="100*0.85",
        currency="HKD",
        service_charge=True,
        valid_users=USERS,
        supported_currencies=CURRENCIES,
        operation="owe",
    )
    assert isinstance(owe_res, DirectPaymentResult)
    assert owe_res.operation == "owe"
    assert owe_res.payers == ["larry", "741"]
    assert owe_res.payee == "jaga"
    assert owe_res.amount == 93.5  # 85 * 1.1

    with pytest.raises(SplitValidationError, match="cannot owe themselves"):
        compute_direct_payment(
            ["jaga"], "jaga", 10, "HKD", False, USERS, CURRENCIES, operation="owe"
        )
    with pytest.raises(SplitValidationError, match="Unsupported payment operation"):
        compute_direct_payment(
            ["larry"], "jaga", 10, "HKD", False, USERS, CURRENCIES, operation="split"
        )


