from __future__ import annotations

from collections.abc import Callable

import requests

from constants import (
    EXCHANGE_RATE_ROUND_OFF_DP,
    OPEN_EXCHANGE_RATE_API_KEY,
    ROUND_OFF_DP,
    UNIFIED_CURRENCY,
)


def exchange_currency(from_cur: str, amount: float) -> tuple[float, float]:
    """Convert an amount from `from_cur` into the unified currency."""
    amount = float(amount)
    if from_cur == UNIFIED_CURRENCY:
        return amount, 1.0
    to_cur = UNIFIED_CURRENCY
    currencies = to_cur + "%2C" + from_cur
    url = (
        f"https://openexchangerates.org/api/latest.json"
        f"?app_id={OPEN_EXCHANGE_RATE_API_KEY}&symbols={currencies}"
    )
    headers = {"accept": "application/json"}
    response = requests.get(url, headers=headers, timeout=15)
    rates = response.json().get("rates", {})
    rate = rates.get(to_cur, 0) / rates.get(from_cur, 1)
    return amount * rate, round(rate, EXCHANGE_RATE_ROUND_OFF_DP)


def process_amount(
    amount: float | str,
    currency: str,
    service_charge: bool,
    *,
    exchange_fn: Callable[[str, float], tuple[float, float]] = exchange_currency,
) -> tuple[float, float]:
    """Convert the entered amount into unified currency and apply optional service charge."""
    actual_amount, exchange_rate = exchange_fn(currency, float(amount))
    actual_amount *= 1.1 if service_charge else 1
    actual_amount = round(actual_amount, ROUND_OFF_DP)
    return actual_amount, exchange_rate
