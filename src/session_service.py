import asyncio
import copy
import inspect
import math
import os
import re
import time
import uuid
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import discord
import httpx

from config_logger import get_logger
from constants import (
    LLM_TIMEOUT_SECONDS,
    LOG_CHANNEL_ID,
    PAYMENT_CHANNEL_ID,
    ROUND_OFF_DP,
    SESSION_TTL_SECONDS,
    SUPPORTED_CURRENCY,
    TIMEZONE,
    UNIFIED_CURRENCY,
    USER_MAPPING,
)
from llm import LLMConfigError, LLMError, extract_receipt
from session_store import (
    SessionEventBus,
    SessionNotFoundError,
    SessionStore,
)
from split_math import SplitValidationError, compute_split
from utils import B, channel_to_text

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


def _default_build_reason_text(reason: str) -> str:
    if reason:
        if reason[0] in "(（" and reason[-1] in "）)":
            return " " + reason
        return f" ({reason})"
    return ""


def _default_build_currency_text(currency: str, exchange_rate: float) -> str:
    if currency != UNIFIED_CURRENCY:
        return f" [{currency}(1) -> {UNIFIED_CURRENCY}({exchange_rate})]"
    return ""


def _get_attr_or_key(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _resolve_payment_ops(payment_ops: Any) -> SimpleNamespace:
    if payment_ops is None:
        import firebase_manager
        from payment import payment_logic
        from payment.payment_ui import UndoView

        return SimpleNamespace(
            user_list=payment_logic.user_list,
            payment_handling=payment_logic.payment_handling,
            exchange_currency=payment_logic.exchange_currency,
            build_reason_text=payment_logic.build_reason_text,
            build_currency_text=payment_logic.build_currency_text,
            write_log=firebase_manager.write_log,
            update_log=firebase_manager.update_log,
            undo_view_cls=UndoView,
        )

    undo_view_cls = _get_attr_or_key(payment_ops, "undo_view_cls")
    if undo_view_cls is None:
        from payment.payment_ui import UndoView

        undo_view_cls = UndoView

    return SimpleNamespace(
        user_list=_get_attr_or_key(payment_ops, "user_list"),
        payment_handling=_get_attr_or_key(payment_ops, "payment_handling"),
        exchange_currency=_get_attr_or_key(payment_ops, "exchange_currency"),
        build_reason_text=_get_attr_or_key(
            payment_ops, "build_reason_text", _default_build_reason_text
        ),
        build_currency_text=_get_attr_or_key(
            payment_ops, "build_currency_text", _default_build_currency_text
        ),
        write_log=_get_attr_or_key(payment_ops, "write_log"),
        update_log=_get_attr_or_key(payment_ops, "update_log"),
        undo_view_cls=undo_view_cls,
    )


async def _get_or_fetch_channel(bot: Any, channel_id: int) -> Any:
    channel = bot.get_channel(channel_id)
    if channel is None and hasattr(bot, "fetch_channel"):
        channel = await bot.fetch_channel(channel_id)
    return channel


async def _post_discord_confirmation_and_schedule_undo(
    *,
    bot: Any,
    session_doc: dict,
    processed_txns: list[dict[str, Any]],
    submitted_by: str,
    ops: SimpleNamespace,
) -> list[str]:
    if bot is None:
        raise RuntimeError("Discord bot instance is not attached.")

    discord_info = session_doc.get("discordInfo") or {}
    update_blocks = [
        f"`{txn['log_content']}`\n-# Updated:\n{txn['update']}"
        for txn in processed_txns
    ]
    mentioned_ids: list[str] = []
    seen_ids: set[str] = set()
    for txn in processed_txns:
        for user_name in txn["ppl_to_pay"].split(",") + [txn["ppl_get_paid"]]:
            uid = USER_MAPPING.get(user_name)
            if uid and uid not in seen_ids:
                seen_ids.add(uid)
                mentioned_ids.append(uid)

    mention_text = " ".join(f"<@{uid}>" for uid in mentioned_ids)
    mention_text = f"\n-# {mention_text}" if mention_text else ""
    combined_response = "\n\n".join(update_blocks) + mention_text

    owner_id_raw = discord_info.get("userId")
    owner_id = int(owner_id_raw) if owner_id_raw is not None else 0
    undo_view = ops.undo_view_cls(owner_id, False, combined_response)

    image_url = session_doc.get("imageUrl")
    if image_url and getattr(undo_view, "embed_text", None) is not None:
        undo_view.embed_text.set_image(url=image_url)

    channel_id_raw = discord_info.get("channelId")
    channel_id = int(channel_id_raw) if channel_id_raw is not None else PAYMENT_CHANNEL_ID
    channel = await _get_or_fetch_channel(bot, channel_id)
    if channel is None:
        raise RuntimeError(f"Discord channel {channel_id} not found.")

    sent_msg = None
    message_id_raw = discord_info.get("messageId")
    if message_id_raw is not None:
        try:
            orig_msg = await channel.fetch_message(int(message_id_raw))
            sent_msg = await orig_msg.reply(
                view=undo_view, embed=undo_view.embed_text
            )
        except (discord.NotFound, discord.HTTPException):
            sent_msg = None

    if sent_msg is None:
        sent_msg = await channel.send(view=undo_view, embed=undo_view.embed_text)

    undo_view.message = sent_msg
    channel_label = channel_to_text(channel)

    log_warnings: list[str] = []
    log_channel = None
    try:
        log_channel = await _get_or_fetch_channel(bot, LOG_CHANNEL_ID)
        if log_channel is not None:
            for txn in processed_txns:
                await log_channel.send(txn["log_content"])
    except Exception:
        logger.exception(
            "Failed to post audit logs to Discord log channel %s", LOG_CHANNEL_ID
        )
        log_warnings.append(
            "Balances were recorded, but sending audit logs to the Discord log channel failed."
        )

    async def _watch_undo_view() -> None:
        await undo_view.wait()
        if not getattr(undo_view, "undo", False):
            return

        cancelled_at = getattr(undo_view, "cancelled_at", None) or datetime.now(TIMEZONE)
        if hasattr(cancelled_at, "astimezone"):
            cancelled_at = cancelled_at.astimezone(TIMEZONE)
        undo_user = getattr(undo_view, "undo_user", None) or submitted_by

        undo_log_channel = log_channel
        if undo_log_channel is None:
            try:
                undo_log_channel = await _get_or_fetch_channel(bot, LOG_CHANNEL_ID)
            except Exception:
                logger.exception(
                    "Failed to resolve Discord log channel %s during undo",
                    LOG_CHANNEL_ID,
                )
                undo_log_channel = None

        reversed_txns = list(reversed(processed_txns))
        # Reverse in-memory balances contiguously before yielding to I/O.
        for txn in reversed_txns:
            ops.payment_handling(
                txn["ppl_get_paid"],
                txn["ppl_to_pay"],
                txn["actual_amount"],
                cancelled_at,
            )

        for txn in reversed_txns:
            if txn["log_ref"] is not None:
                await asyncio.to_thread(
                    ops.update_log, txn["log_ref"], cancelled=True
                )
            undo_log = f"{undo_user}: __UNDO__ **[**{txn['log_content']}**]**"
            if undo_log_channel is not None:
                try:
                    await undo_log_channel.send(undo_log)
                except Exception:
                    logger.exception(
                        "Failed to post undo log to Discord log channel %s",
                        LOG_CHANNEL_ID,
                    )
            await asyncio.to_thread(
                ops.write_log,
                "manage",
                channel_label,
                undo_user,
                "undo",
                cancelled_at,
                cancelledRecord=txn["log_content"],
            )

        reply_text = (
            "Undo has been executed!"
            if len(processed_txns) == 1
            else "All records have been undone!"
        )
        if undo_view.message is not None:
            await undo_view.message.reply(B(reply_text))

    track_background_task(_watch_undo_view())
    return log_warnings


async def submit_session(
    body: dict,
    bot: Any,
    store: SessionStore,
    event_bus: SessionEventBus,
    *,
    payment_ops: Any = None,
) -> dict:
    """Validate, atomically claim, apply payments, post Discord confirmation, and finalize."""
    if not isinstance(body, dict):
        raise SplitValidationError("Request body must be a JSON object.")

    raw_session_id = body.get("sessionId")
    if not isinstance(raw_session_id, str) or not raw_session_id.strip():
        raise SplitValidationError("sessionId is required.")
    session_id = raw_session_id.strip()

    ops = _resolve_payment_ops(payment_ops)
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

        valid_users = list(ops.user_list or ())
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
                    ops.exchange_currency, preliminary.currency, 1.0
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
        reason_text = ops.build_reason_text(effective_title)
        currency_text = ops.build_currency_text(
            split_result.currency, split_result.exchange_rate
        )
        log_cmd = f"!pm (image) {clean_title}".strip()

        # Apply all balance updates synchronously without awaiting in between.
        processed_txns: list[dict[str, Any]] = []
        for record in split_result.records:
            update_text = ops.payment_handling(
                record.debtor, split_result.payer, record.amount, msg_time
            )
            payment_applied = True
            log_content = (
                f"{submitted_by}: {record.debtor} owe {split_result.payer} "
                f"${record.amount}{reason_text}{currency_text}"
            )
            processed_txns.append(
                {
                    "ppl_to_pay": record.debtor,
                    "ppl_get_paid": split_result.payer,
                    "actual_amount": record.amount,
                    "log_content": log_content,
                    "log_ref": None,
                    "update": update_text,
                }
            )

        warnings: list[str] = []
        for txn in processed_txns:
            try:
                txn["log_ref"] = await asyncio.to_thread(
                    ops.write_log,
                    "payment",
                    "payment",
                    submitted_by,
                    log_cmd,
                    msg_time,
                    payers=txn["ppl_to_pay"],
                    operation="owe",
                    payees=txn["ppl_get_paid"],
                    amount=txn["actual_amount"],
                    reason=reason_text,
                    cancelled=False,
                    sessionId=session_id,
                )
            except Exception:
                logger.exception(
                    "Failed to write payment log for session %s debtor %s",
                    session_id,
                    txn["ppl_to_pay"],
                )
                warnings.append("Failed to write one or more Firestore payment logs.")

        try:
            discord_warnings = await _post_discord_confirmation_and_schedule_undo(
                bot=bot,
                session_doc=session_doc,
                processed_txns=processed_txns,
                submitted_by=submitted_by,
                ops=ops,
            )
            warnings.extend(discord_warnings)
        except Exception:
            logger.exception(
                "Failed to post Discord confirmation for session %s after balances were updated",
                session_id,
            )
            warnings.append(
                "Balances were recorded, but posting the Discord confirmation failed."
            )

        warning = " ".join(dict.fromkeys(warnings)) if warnings else None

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
