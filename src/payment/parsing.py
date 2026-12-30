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

_AUDIO_MIME_ALIASES: dict[str, str] = {
    "application/ogg": "audio/ogg",
    "audio/x-wav": "audio/wav",
    "audio/x-m4a": "audio/m4a",
    "audio/mp4": "audio/m4a",
    "audio/x-flac": "audio/flac",
}

_AUDIO_EXT_MIME_TYPES: dict[str, str] = {
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/m4a",
    ".wav": "audio/wav",
    ".webm": "audio/webm",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
}

AUDIO_EXTENSIONS: frozenset[str] = frozenset(_AUDIO_EXT_MIME_TYPES)
MAX_AUDIO_BYTES: int = 15 * 1024 * 1024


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


def find_first_audio_attachment(attachments) -> object | None:
    """Return the first audio attachment based on MIME content type or file extension."""
    if not attachments:
        return None
    for attachment in attachments:
        content_type = getattr(attachment, "content_type", None)
        if isinstance(content_type, str) and content_type.strip():
            normalized_ct = content_type.split(";", 1)[0].strip().lower()
            if (
                (normalized_ct.startswith("audio/") and len(normalized_ct) > len("audio/"))
                or normalized_ct == "application/ogg"
            ):
                return attachment
            if normalized_ct and normalized_ct != "application/octet-stream":
                continue
        raw_filename = getattr(attachment, "filename", None)
        filename = raw_filename if isinstance(raw_filename, str) else ""
        _, ext = os.path.splitext(filename.strip().lower())
        if ext in AUDIO_EXTENSIONS:
            return attachment
    return None


def resolve_audio_mime_type(
    response_ct: str | None,
    attachment_ct: str | None,
    filename: str | None,
) -> str:
    """Resolve and normalize an audio MIME type from headers or filename extension."""
    for candidate in (response_ct, attachment_ct):
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        cleaned = candidate.split(";", 1)[0].strip().lower()
        if cleaned in _AUDIO_MIME_ALIASES:
            return _AUDIO_MIME_ALIASES[cleaned]
        if cleaned.startswith("audio/") and len(cleaned) > len("audio/"):
            return cleaned

    if isinstance(filename, str) and filename.strip():
        _, ext = os.path.splitext(filename.strip().lower())
        if ext in _AUDIO_EXT_MIME_TYPES:
            return _AUDIO_EXT_MIME_TYPES[ext]

    return "audio/ogg"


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
