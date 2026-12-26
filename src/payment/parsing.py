from __future__ import annotations

from collections.abc import Collection
import os
from typing import Literal

from constants import ROUND_OFF_DP, SUPPORTED_CURRENCY, UNIFIED_CURRENCY
from payment.models import PaymentDraft
from utils import amt_parser, is_valid_amount

IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif"}
)


def find_first_image_attachment(attachments) -> object | None:
    """Return the first image attachment based on MIME content type or file extension."""
    if not attachments:
        return None
    for attachment in attachments:
        content_type = getattr(attachment, "content_type", None)
        if isinstance(content_type, str) and content_type.strip():
            normalized_ct = content_type.split(";", 1)[0].strip().lower()
            if normalized_ct.startswith("image/"):
                return attachment
            if normalized_ct != "application/octet-stream":
                continue
        filename = getattr(attachment, "filename", None) or ""
        _, ext = os.path.splitext(filename.strip().lower())
        if ext in IMAGE_EXTENSIONS:
            return attachment
    return None


def parse_optional_args(
    args: list[str],
    *,
    base_currency: str = UNIFIED_CURRENCY,
) -> tuple[bool, str, str] | Literal[False]:
    """Parse optional command arguments: currency flag, `sc` surcharge, and reason."""
    service_charge = False
    currency: str = base_currency.upper()
    reason = ""

    for i in range(len(args)):
        if i <= 1 and args[i].startswith("-"):
            if args[i][1:].upper() not in SUPPORTED_CURRENCY.keys():
                return False
            currency = args[i][1:].upper()
        elif args[i] == "sc":
            service_charge = True
        else:
            reason += args[i] + " "

    return service_charge, currency, reason[:-1]


def parse_payment_cmd(
    tokens: list[str],
    valid_users: Collection[str],
    *,
    base_currency: str = UNIFIED_CURRENCY,
) -> PaymentDraft | str:
    """Parse lowered payment command tokens into a PaymentDraft or an error message."""
    if len(tokens) < 4:
        return "Invalid input! Expected: <payers> owe/payback <payee> <amount> [currency] [sc] [reason]"

    # left users
    ppl_to_pay = tokens[0]
    if any(p not in valid_users for p in ppl_to_pay.split(",")):
        return "Invalid input for provider!"

    # operation
    operation = tokens[1].lower()
    if operation not in ["owe", "payback", "pay", "paid"]:
        return "Invalid payment operation!"
    if operation in ("pay", "paid"):
        operation = "payback"
    operation_owe = operation == "owe"

    # right user
    ppl_get_paid = tokens[2].lower()
    if ppl_get_paid not in valid_users:
        return "Invalid input for receiver!"
    if ppl_get_paid in ppl_to_pay.split(","):
        return "Invalid input: one cannot owe himself!"

    # amount
    if not is_valid_amount(tokens[3]):
        return "Invalid amount!"
    try:
        amount = float(round(eval(amt_parser(tokens[3])), ROUND_OFF_DP))
    except ZeroDivisionError:
        return "Invalid amount: Don't divide zero la..."
    except (ValueError, SyntaxError, TypeError):
        return "What have you entered for the amount .-."
    if amount == 0.0:
        return "Invalid amount: amount cannot be zero!"

    # optional args
    parse_result = parse_optional_args(tokens[4:], base_currency=base_currency)
    if not parse_result:
        return "Invalid currency!"
    service_charge, currency, reason = parse_result

    return PaymentDraft(
        ppl_to_pay=ppl_to_pay,
        operation_owe=operation_owe,
        ppl_get_paid=ppl_get_paid,
        amount=amount,
        service_charge=service_charge,
        currency=currency,
        reason=reason,
    )
