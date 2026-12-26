import asyncio
import copy
import inspect
import math
import os
import re
import time
import uuid
from datetime import datetime
from typing import Any

import httpx

from config_logger import get_logger
from constants import (
    LLM_TIMEOUT_SECONDS,
    PAYMENT_CHANNEL_ID,
    ROUND_OFF_DP,
    SESSION_TTL_SECONDS,
    SUPPORTED_CURRENCY,
    TIMEZONE,
    UNIFIED_CURRENCY,
)
from llm import LLMConfigError, LLMError, extract_receipt
from payment.formatting import build_currency_text, build_reason_text
from payment.models import BatchMetadata, PreparedPayment
from payment.pipeline import PaymentPipeline
from session_store import (
    SessionEventBus,
    SessionNotFoundError,
    SessionStore,
)
from split_math import SplitValidationError, compute_split

logger = get_logger(__name__)


class ExchangeRateError(Exception):
    """Raised when fetching a live exchange rate fails."""

COMMON_CURRENCIES: list[str] = [
    "HKD",
    "JPY",
    "CNY",
    "TWD",
    "USD",
    "GBP",
    "EUR",
    "SGD",
    "KRW",
    "THB",
    "AUD",
    "CAD",
]

MAX_TITLE_LENGTH = 120
DEFAULT_REASON = "receipt split"

default_event_bus: SessionEventBus = SessionEventBus()
_default_store: SessionStore | None = None
_background_tasks: set[asyncio.Task] = set()

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"AIza[0-9A-Za-z\-_]{16,}"),
    re.compile(r"sk-[A-Za-z0-9\-_]{10,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9\-._~+/]+=*"),
    re.compile(
        r"(?i)((?:api[_-]?key|token|secret|authorization|app_id|key)\s*[=:]\s*['\"]?)"
        r"[A-Za-z0-9\-._~+/=]{6,}['\"]?"
    ),
)

_SECRET_ENV_NAMES: tuple[str, ...] = (
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPEN_EXCHANGE_RATE_API_KEY",
    "BOT_KEY",
)


def _ordered_supported_currencies() -> list[str]:
    common = [code for code in COMMON_CURRENCIES if code in SUPPORTED_CURRENCY]
    common_set = set(common)
    remaining = sorted(code for code in SUPPORTED_CURRENCY if code not in common_set)
    return common + remaining


def _serialize_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _serialize_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_serialize_value(item) for item in value]
    return copy.deepcopy(value)


def serialize_session(doc: dict) -> dict:
    """Return a JSON-serializable copy of a session document with ordered currencies."""
    serialized = _serialize_value(doc)
    serialized["supportedCurrencies"] = _ordered_supported_currencies()
    return serialized


def get_default_store() -> SessionStore:
    """Lazily create and return the Firestore-backed default SessionStore."""
    global _default_store
    if _default_store is None:
        from firebase_manager import get_firebase_manager

        _default_store = SessionStore(
            get_firebase_manager().sessions_ref,
            ttl_seconds=SESSION_TTL_SECONDS,
            stale_processing_seconds=LLM_TIMEOUT_SECONDS + 30.0,
        )
    return _default_store


def track_background_task(coro) -> asyncio.Task:
    """Schedule a background task, retaining a strong reference until completion."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)

    def _on_done(finished: asyncio.Task) -> None:
        _background_tasks.discard(finished)
        if finished.cancelled():
            return
        exc = finished.exception()
        if exc is not None:
            logger.error(
                "Unhandled exception in background task %s",
                finished.get_name(),
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    task.add_done_callback(_on_done)
    return task


def _sanitize_secret_text(text: str) -> str:
    sanitized = text
    for env_name in _SECRET_ENV_NAMES:
        secret_val = (os.getenv(env_name) or "").strip()
        if secret_val and secret_val in sanitized:
            sanitized = sanitized.replace(secret_val, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 1:
            sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
        else:
            sanitized = pattern.sub("[REDACTED]", sanitized)
    return sanitized


def _format_processing_error(exc: Exception) -> str:
    if isinstance(exc, (asyncio.TimeoutError, httpx.TimeoutException)):
        return "Receipt parsing timed out — you can enter items manually."
    if isinstance(exc, httpx.HTTPStatusError):
        return (
            f"Failed to download receipt image (HTTP {exc.response.status_code}) "
            "— you can enter items manually."
        )
    if isinstance(exc, httpx.HTTPError):
        return "Failed to download receipt image — you can enter items manually."
    if isinstance(exc, LLMConfigError):
        return "Receipt parser is not configured properly — you can enter items manually."
    if isinstance(exc, LLMError):
        sanitized = _sanitize_secret_text(str(exc)).lower()
        if "timed out" in sanitized:
            return "Receipt parsing timed out — you can enter items manually."
        return "Could not parse receipt automatically — you can enter items manually."
    return "Could not parse receipt automatically — you can enter items manually."


def _resolve_mime_type(
    response_content_type: str | None,
    attachment_content_type: str | None,
) -> str:
    for candidate in (response_content_type, attachment_content_type):
        if not candidate:
            continue
        cleaned = candidate.split(";", 1)[0].strip().lower()
        if cleaned.startswith("image/"):
            return cleaned
    return "image/jpeg"


async def create_receipt_session(
    store: SessionStore,
    event_bus: SessionEventBus,
    *,
    discord_info: dict,
    image_url: str,
    users: list[str],
    default_payer: str | None,
    title_hint: str,
) -> dict:
    """Create a new PROCESSING receipt session in Firestore and publish its snapshot."""
    session_id = str(uuid.uuid4())
    doc = await asyncio.to_thread(
        store.create_session,
        session_id=session_id,
        discord_info=discord_info,
        image_url=image_url,
        users=users,
        default_payer=default_payer,
        title_hint=title_hint,
    )
    event_bus.publish(session_id, serialize_session(doc))
    return doc


def _extractor_accepts_timeout(extractor: Any) -> bool:
    try:
        sig = inspect.signature(extractor)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.name == "timeout_seconds" or param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
    return False


async def process_receipt_session(
    session_id: str,
    image_url: str,
    attachment_content_type: str | None,
    title_hint: str,
    store: SessionStore,
    event_bus: SessionEventBus,
    *,
    extractor=extract_receipt,
    http_client_factory=httpx.AsyncClient,
) -> None:
    """Download the receipt image, run Vision LLM extraction, and publish the result."""
    total_timeout = float(LLM_TIMEOUT_SECONDS)
    deadline = time.monotonic() + total_timeout
    try:
        async with http_client_factory(
            timeout=total_timeout, follow_redirects=True
        ) as client:
            response = await asyncio.wait_for(
                client.get(image_url), timeout=total_timeout
            )
            response.raise_for_status()
            image_bytes = response.content
            response_ct = response.headers.get("content-type")

        if not image_bytes:
            raise ValueError("Downloaded receipt image is empty.")

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError(
                "Receipt processing timed out before LLM extraction."
            )
        llm_timeout = remaining if total_timeout < 1.0 else max(1.0, remaining)

        mime_type = _resolve_mime_type(response_ct, attachment_content_type)
        if _extractor_accepts_timeout(extractor):
            extract_coro = extractor(
                image_bytes, mime_type, timeout_seconds=llm_timeout
            )
        else:
            extract_coro = extractor(image_bytes, mime_type)
        result = await asyncio.wait_for(extract_coro, timeout=llm_timeout)

        extraction = result.extraction
        title = (extraction.title or "").strip()
        if not title and title_hint:
            title = title_hint.strip()

        currency = (extraction.currency or "").strip().upper()
        if currency not in SUPPORTED_CURRENCY:
            currency = UNIFIED_CURRENCY

        items = [
            {
                "id": item.id or f"item_{idx}",
                "name": item.name,
                "price": float(item.price),
            }
            for idx, item in enumerate(extraction.items, start=1)
        ]

        payload = {
            "title": title,
            "currency": currency,
            "serviceChargeDetected": bool(extraction.service_charge_detected),
            "items": items,
        }
        llm_meta = {
            "provider": result.provider,
            "model": result.model,
            "reasoningEffort": result.reasoning_effort,
            "latencyMs": int(result.latency_ms),
        }

        updated = await asyncio.to_thread(
            store.mark_ready, session_id, payload, llm_meta
        )
        event_bus.publish(session_id, serialize_session(updated))
    except Exception as exc:
        sanitized_log = _sanitize_secret_text(str(exc))
        logger.error(
            "Receipt extraction failed for session %s (%s): %s",
            session_id,
            type(exc).__name__,
            sanitized_log,
        )
        user_error = _format_processing_error(exc)
        try:
            updated = await asyncio.to_thread(store.mark_error, session_id, user_error)
            event_bus.publish(session_id, serialize_session(updated))
        except SessionNotFoundError:
            logger.warning(
                "Session %s disappeared before error state could be recorded",
                session_id,
            )


def _resolve_payment_pipeline(
    payment_pipeline: Any,
    payment_ops: Any,
) -> Any:
    if payment_pipeline is not None:
        return payment_pipeline
    if payment_ops is not None:
        return PaymentPipeline.from_payment_ops(
            payment_ops, task_tracker=track_background_task
        )
    from payment.payment_logic import get_default_pipeline

    return get_default_pipeline()


def _parse_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def submit_session(
    body: dict,
    bot: Any,
    store: SessionStore,
    event_bus: SessionEventBus,
    *,
    payment_ops: Any = None,
    payment_pipeline: Any = None,
) -> dict:
    """Validate, atomically claim, apply payments, post Discord confirmation, and finalize."""
    if not isinstance(body, dict):
        raise SplitValidationError("Request body must be a JSON object.")

    raw_session_id = body.get("sessionId")
    if not isinstance(raw_session_id, str) or not raw_session_id.strip():
        raise SplitValidationError("sessionId is required.")
    session_id = raw_session_id.strip()

    pipeline = _resolve_payment_pipeline(payment_pipeline, payment_ops)
    session_doc, prev_status = await asyncio.to_thread(
        store.claim_for_submit, session_id
    )

    payment_applied = False
    try:
        raw_title = body.get("title")
        if raw_title is None:
            clean_title = ""
        elif isinstance(raw_title, str):
            clean_title = " ".join(raw_title.split())[:MAX_TITLE_LENGTH]
        else:
            raise SplitValidationError("title must be a string.")
        effective_title = clean_title or DEFAULT_REASON

        service_charge = body.get("serviceCharge", False)
        if not isinstance(service_charge, bool):
            raise SplitValidationError("serviceCharge must be a boolean.")

        valid_users = list(pipeline.users or ())
        items = body.get("items")

        # Validate payer, currency, items, owners, and negative net debtors before external FX calls.
        preliminary = compute_split(
            payer=body.get("payer"),
            currency=body.get("currency", UNIFIED_CURRENCY),
            service_charge=service_charge,
            items=items,
            valid_users=valid_users,
            supported_currencies=SUPPORTED_CURRENCY,
            unified_currency=UNIFIED_CURRENCY,
            exchange_rate=1.0,
            round_dp=ROUND_OFF_DP,
        )

        if preliminary.currency != UNIFIED_CURRENCY:
            try:
                _, exchange_rate = await asyncio.to_thread(
                    pipeline.exchange_fn, preliminary.currency, 1.0
                )
                if (
                    isinstance(exchange_rate, bool)
                    or not isinstance(exchange_rate, (int, float))
                    or not math.isfinite(float(exchange_rate))
                    or float(exchange_rate) <= 0
                ):
                    raise ValueError(
                        f"Invalid exchange rate returned: {exchange_rate!r}"
                    )
            except Exception as exc:
                logger.error(
                    "Exchange rate lookup failed for session %s (%s -> %s, %s): %s",
                    session_id,
                    preliminary.currency,
                    UNIFIED_CURRENCY,
                    type(exc).__name__,
                    _sanitize_secret_text(str(exc)),
                )
                raise ExchangeRateError(
                    "Could not fetch live exchange rate — please try again."
                ) from None
            split_result = compute_split(
                payer=preliminary.payer,
                currency=preliminary.currency,
                service_charge=preliminary.service_charge,
                items=items,
                valid_users=valid_users,
                supported_currencies=SUPPORTED_CURRENCY,
                unified_currency=UNIFIED_CURRENCY,
                exchange_rate=exchange_rate,
                round_dp=ROUND_OFF_DP,
            )
        else:
            split_result = preliminary

        msg_time = datetime.now(TIMEZONE)
        discord_info = session_doc.get("discordInfo") or {}
        submitted_by = str(discord_info.get("userName") or "unknown")
        reason_fn = getattr(pipeline, "build_reason_text", build_reason_text)
        currency_fn = getattr(pipeline, "build_currency_text", build_currency_text)
        reason_text = reason_fn(effective_title)
        currency_text = currency_fn(
            split_result.currency, split_result.exchange_rate
        )
        log_cmd = f"!pm (image) {clean_title}".strip()

        prepared: list[PreparedPayment] = [
            PreparedPayment(
                draft=None,
                payers=record.debtor,
                payees=split_result.payer,
                operation_text="owe",
                actual_amount=record.amount,
                reason_text=reason_text,
                log_content=(
                    f"{submitted_by}: {record.debtor} owe {split_result.payer} "
                    f"${record.amount}{reason_text}{currency_text}"
                ),
            )
            for record in split_result.records
        ]

        owner_id = _parse_optional_int(discord_info.get("userId"))
        channel_id = _parse_optional_int(discord_info.get("channelId"))
        source_message_id = _parse_optional_int(discord_info.get("messageId"))

        meta = BatchMetadata(
            author_id=owner_id if owner_id is not None else 0,
            author_name=submitted_by,
            channel_label="payment",
            command_text=log_cmd,
            timestamp=msg_time,
            source_message_id=source_message_id,
            allows_edit=False,
            embed_image_url=session_doc.get("imageUrl"),
            extra_log_fields={"sessionId": session_id},
        )

        def mark_applied() -> None:
            nonlocal payment_applied
            payment_applied = True

        execution = await pipeline.execute_batch(
            prepared,
            meta,
            bot=bot,
            reply_to=(
                channel_id if channel_id is not None else PAYMENT_CHANNEL_ID,
                source_message_id,
            ),
            wait_for_undo=False,
            on_applied=mark_applied,
        )

        warning = (
            " ".join(dict.fromkeys(execution.warnings))
            if execution.warnings
            else None
        )

        submitted_result = {
            "payer": split_result.payer,
            "title": effective_title,
            "currency": split_result.currency,
            "serviceCharge": split_result.service_charge,
            "exchangeRate": split_result.exchange_rate,
            "records": [
                {"debtor": r.debtor, "amount": r.amount}
                for r in split_result.records
            ],
        }
        final_doc = await asyncio.to_thread(
            store.mark_submitted,
            session_id,
            submitted_result,
            warning=warning,
        )
        event_bus.publish(session_id, serialize_session(final_doc))

        response: dict[str, Any] = {
            "status": "SUBMITTED",
            "submittedResult": submitted_result,
        }
        if warning is not None:
            response["warning"] = warning
        return response
    except Exception:
        if not payment_applied:
            try:
                await asyncio.to_thread(
                    store.revert_submit_claim, session_id, prev_status
                )
            except Exception:
                logger.exception(
                    "Failed to revert submit claim for session %s", session_id
                )
        raise


async def session_cleanup_loop(
    store: SessionStore, interval_seconds: int = 3600
) -> None:
    """Periodically delete expired sessions and recover stale PROCESSING sessions."""
    while True:
        try:
            deleted, recovered = await asyncio.to_thread(
                store.cleanup_expired_and_stale
            )
            if deleted or recovered:
                logger.info(
                    "Session cleanup completed: deleted=%d, recovered=%d",
                    deleted,
                    recovered,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Session cleanup iteration failed")
        await asyncio.sleep(interval_seconds)
