from __future__ import annotations

from collections.abc import Mapping, Sequence

from constants import UNIFIED_CURRENCY
from payment.models import AppliedPayment
from utils import B, I, get_mapped_name


def build_reason_text(reason: str) -> str:
    """Format an optional payment reason with surrounding parentheses."""
    if reason:
        if reason[0] in "(（" and reason[-1] in "）)":
            return " " + reason
        return f" ({reason})"
    return ""


def build_currency_text(
    currency: str,
    exchange_rate: float,
    *,
    base_currency: str = UNIFIED_CURRENCY,
) -> str:
    """Format exchange-rate provenance when currency differs from the ledger base currency."""
    if currency != base_currency:
        return f" [{currency}(1) -> {base_currency}({exchange_rate})]"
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
    *,
    user_discord_map: Mapping[str, str | None] | None = None,
    title: str | None = None,
    base_currency: str = UNIFIED_CURRENCY,
) -> str:
    """Format all user payment balances, highlighting the requesting author if mapped."""
    del base_currency  # Reserved for currency-aware display callers; header carries currency.
    total = 0.0
    mapped_name = get_mapped_name(author_id, user_discord_map)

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

    header = f"### {title}\n" if title else ""
    body = zero + take_money + need_pay

    if round(total, 5) != 0:
        return f"{header}Error in records! Sum of payments is not zero: {total}\n{body}"

    if not body:
        return f"{header}Error! No payment records found"

    return f"{header}{body}"


def _build_mentions(
    applied: Sequence[AppliedPayment],
    user_discord_map: Mapping[str, str | None] | None = None,
) -> str:
    mapping = user_discord_map or {}
    mentioned_ids: list[str] = []
    seen_ids: set[str] = set()
    for item in applied:
        for user_name in item.payers.split(",") + item.payees.split(","):
            uid = mapping.get(user_name)
            if uid is not None and str(uid):
                uid_str = str(uid)
                if uid_str not in seen_ids:
                    seen_ids.add(uid_str)
                    mentioned_ids.append(uid_str)
    if not mentioned_ids:
        return ""
    return "\n-# " + " ".join(f"<@{uid}>" for uid in mentioned_ids)


def format_confirmation(
    applied: Sequence[AppliedPayment],
    *,
    user_discord_map: Mapping[str, str | None] | None = None,
    max_chars: int = 4096,
) -> str:
    """Format the Discord confirmation text for one or more applied payments."""
    if not applied:
        return ""
    limit = max(0, max_chars)
    mentions = _build_mentions(applied, user_discord_map=user_discord_map)
    if len(applied) == 1:
        item = applied[0]
        full_text = f"`{item.log_content}`{mentions}\n-# Updated records:\n{item.update}"
        if len(full_text) <= limit:
            return full_text
        body = f"`{item.log_content}`\n-# Updated records:\n{item.update}"
        budget = limit - len(mentions)
        if budget > 3:
            return body[: budget - 3] + "..." + mentions
        if budget > 0:
            return body[:budget] + mentions
        return mentions[:limit]

    update_blocks = [
        f"`{item.log_content}`\n-# Updated:\n{item.update}" for item in applied
    ]
    full_text = "\n\n".join(update_blocks) + mentions
    if len(full_text) <= limit:
        return full_text

    def _truncation_suffix(remaining: int) -> str:
        return (
            f"\n\n-# ... and {remaining} more record(s) "
            "(see !history for full details)"
        )

    total = len(update_blocks)
    kept: list[str] = []
    kept_len = 0
    for idx, block in enumerate(update_blocks):
        remaining = total - (idx + 1)
        if remaining == 0:
            break
        suffix = _truncation_suffix(remaining)
        added_len = len(block) + (2 if kept else 0)
        if kept_len + added_len + len(suffix) + len(mentions) <= limit:
            kept.append(block)
            kept_len += added_len
        else:
            break

    if kept:
        suffix = _truncation_suffix(total - len(kept))
        return "\n\n".join(kept) + suffix + mentions

    suffix = _truncation_suffix(total - 1)
    tail = suffix + mentions
    budget = limit - len(tail)
    if budget > 3:
        return update_blocks[0][: budget - 3] + "..." + tail
    if budget > 0:
        return update_blocks[0][:budget] + tail
    if len(mentions) <= limit:
        avail = limit - len(mentions)
        return suffix.lstrip("\n")[:avail] + mentions
    return mentions[:limit]
