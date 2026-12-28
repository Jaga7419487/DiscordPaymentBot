from __future__ import annotations

from collections.abc import Callable
import inspect
import math

import requests

from constants import (
    EXCHANGE_RATE_ROUND_OFF_DP,
    OPEN_EXCHANGE_RATE_API_KEY,
    ROUND_OFF_DP,
    UNIFIED_CURRENCY,
)


def _is_positive_finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def exchange_currency(
    from_cur: str,
    amount: float,
    *,
    to_cur: str = UNIFIED_CURRENCY,
) -> tuple[float, float]:
    """Convert an amount from `from_cur` into `to_cur` using Open Exchange Rates."""
    from_code = from_cur.strip().upper()
    to_code = to_cur.strip().upper()
    amount = float(amount)
    if from_code == to_code:
        return amount, 1.0
    currencies = to_code + "%2C" + from_code
    url = (
        f"https://openexchangerates.org/api/latest.json"
        f"?app_id={OPEN_EXCHANGE_RATE_API_KEY}&symbols={currencies}"
    )
    headers = {"accept": "application/json"}
    response = requests.get(url, headers=headers, timeout=15)
    payload = response.json()
    rates = payload.get("rates", {}) if isinstance(payload, dict) else {}
    if not isinstance(rates, dict):
        rates = {}
    to_rate = rates.get(to_code)
    from_rate = rates.get(from_code)
    if not (_is_positive_finite_number(to_rate) and _is_positive_finite_number(from_rate)):
        raise ValueError(
            f"Invalid exchange rate for {from_code} -> {to_code}: "
            f"{from_code}={from_rate!r}, {to_code}={to_rate!r}"
        )
    rate = float(to_rate) / float(from_rate)
    if not (math.isfinite(rate) and rate > 0):
        raise ValueError(f"Invalid computed exchange rate for {from_code} -> {to_code}: {rate!r}")
    return amount * rate, round(rate, EXCHANGE_RATE_ROUND_OFF_DP)


def _supports_to_cur(exchange_fn: Callable[..., tuple[float, float]]) -> bool:
    try:
        params = inspect.signature(exchange_fn).parameters
    except (TypeError, ValueError):
        return False
    return "to_cur" in params or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def process_amount(
    amount: float | str,
    currency: str,
    service_charge: bool,
    *,
    exchange_fn: Callable[..., tuple[float, float]] = exchange_currency,
    base_currency: str = UNIFIED_CURRENCY,
) -> tuple[float, float]:
    """Convert the entered amount into `base_currency` and apply optional service charge."""
    if _supports_to_cur(exchange_fn):
        actual_amount, exchange_rate = exchange_fn(
            currency, float(amount), to_cur=base_currency
        )
    else:
        actual_amount, exchange_rate = exchange_fn(currency, float(amount))
    actual_amount *= 1.1 if service_charge else 1
    actual_amount = round(actual_amount, ROUND_OFF_DP)
    return actual_amount, exchange_rate
