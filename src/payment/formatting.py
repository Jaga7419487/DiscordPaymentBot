from __future__ import annotations

from collections.abc import Mapping, Sequence

from constants import UNIFIED_CURRENCY, USER_MAPPING
from payment.models import AppliedPayment
from utils import B, I, get_mapped_name


def build_reason_text(reason: str) -> str:
    """Format an optional payment reason with surrounding parentheses."""
    if reason:
        if reason[0] in "(（" and reason[-1] in "）)":
            return " " + reason
        return f" ({reason})"
    return ""


def build_currency_text(currency: str, exchange_rate: float) -> str:
    """Format exchange-rate provenance when currency differs from the unified currency."""
    if currency != UNIFIED_CURRENCY:
        return f" [{currency}(1) -> {UNIFIED_CURRENCY}({exchange_rate})]"
    return ""


def record_to_text(
    author: str,
    payers: str,
    operation: str,
    payees: str,
    amount: float,
    reason: str,
    timestamp=None,
    currency: str = "",
    cancelled: bool = False,
) -> str:
    """Format a payment record for display."""
    time_text = f"[{timestamp.strftime('%Y-%m-%d %H:%M:%S')}] " if timestamp else ""
    cancelled_text = B(" Cancelled ") if cancelled else ""
    return f"{time_text}{cancelled_text}{author}: {payers} {operation} {payees} ${amount}{reason}{currency}"


def format_balance_summary(
    payment_records: Mapping[str, float],
    author_id: int | None = None,
) -> str:
    """Format all user payment balances, highlighting the requesting author if mapped."""
    total = 0.0
    mapped_name = get_mapped_name(author_id)

    zero_items: list[str] = []
    take_money_items: list[tuple[float, str]] = []
    need_pay_items: list[tuple[float, str]] = []

    for name, amount in payment_records.items():
        total += amount
        if amount == 0:
            record_text = B(name) + " doesn't need to pay\n"
        elif amount > 0:
            record_text = f"{B(name)} should receive ${I(amount)}\n"
        else:
            record_text = f"{B(name)} needs to pay ${I(-amount)}\n"

        if name == mapped_name:
            record_text = f"> ### {record_text.rstrip()}\n"

        if amount == 0:
            zero_items.append(record_text)
        elif amount > 0:
            take_money_items.append((amount, record_text))
        else:
            need_pay_items.append((-amount, record_text))

    zero = "".join(zero_items)
    take_money = "".join(
        record_text
        for _, record_text in sorted(take_money_items, key=lambda item: item[0])
    )
    need_pay = "".join(
        record_text
        for _, record_text in sorted(need_pay_items, key=lambda item: item[0])
    )

    zero = zero + "\n" if zero else zero
    take_money = take_money + "\n" if take_money else take_money
    need_pay = need_pay + "\n" if need_pay else need_pay

    if round(total, 5) != 0:
        return f"Error in records! Sum of payments is not zero: {total}\n{zero + take_money + need_pay}"

    return (zero + take_money + need_pay) or "Error! No payment records found"


def _build_mentions(applied: Sequence[AppliedPayment]) -> str:
    mentioned_ids: list[str] = []
    seen_ids: set[str] = set()
    for item in applied:
        for user_name in item.payers.split(",") + item.payees.split(","):
            uid = USER_MAPPING.get(user_name)
            if uid and uid not in seen_ids:
                seen_ids.add(uid)
                mentioned_ids.append(uid)
    if not mentioned_ids:
        return ""
    return "\n-# " + " ".join(f"<@{uid}>" for uid in mentioned_ids)


def format_confirmation(applied: Sequence[AppliedPayment]) -> str:
    """Format the Discord confirmation text for one or more applied payments."""
    if not applied:
        return ""
    mentions = _build_mentions(applied)
    if len(applied) == 1:
        item = applied[0]
        return f"`{item.log_content}`{mentions}\n-# Updated records:\n{item.update}"
    update_blocks = [
        f"`{item.log_content}`\n-# Updated:\n{item.update}" for item in applied
    ]
    return "\n\n".join(update_blocks) + mentions
