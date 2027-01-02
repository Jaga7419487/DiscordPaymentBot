import asyncio
from collections import OrderedDict
from collections.abc import Callable, Sequence
import copy
from dataclasses import dataclass
import inspect
import math
import os
import re
import threading
import time
import uuid
from datetime import datetime
from typing import Any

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
)
from llm import LLMConfigError, LLMError, extract_receipt
from payment.currency import exchange_currency
from payment.formatting import build_currency_text, build_reason_text
from payment.models import BatchMetadata, PreparedPayment
from payment.pipeline import PaymentPipeline
from session_store import (
    SessionConflictError,
    SessionEventBus,
    SessionNotFoundError,
    SessionStore,
)
from split_math import (
    SplitValidationError,
    compute_direct_payment,
    compute_payback,
    compute_split,
    normalize_split_items,
)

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

MAX_BATCH_ENTRIES = 15
MAX_UPLOAD_IMAGE_BYTES = 10 * 1024 * 1024
MAX_UPLOADS_PER_SESSION = 5
MAX_DISCORD_ATTACHMENT_BYTES = 8 * 1024 * 1024
ATTACHMENT_BUDGET_WARNING = (
    "Some receipt photos exceeded Discord's attachment size limit and were omitted."
)

_MIME_EXT_MAP: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "image/heif": ".heif",
}


@dataclass(frozen=True)
class UploadedReceipt:
    """One in-memory receipt image uploaded during a quick-web payment session."""

    upload_id: str
    filename: str
    mime_type: str
    data: bytes
    created_at: float


class UploadBuffer:
    """Thread-safe bounded in-memory buffer for quick-web receipt photo uploads."""

    def __init__(
        self,
        max_per_session: int = MAX_UPLOADS_PER_SESSION,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_per_session = max(1, int(max_per_session))
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: dict[str, OrderedDict[str, UploadedReceipt]] = {}

    def put(
        self,
        session_id: str,
        upload_id: str,
        filename: str,
        mime_type: str,
        data: bytes,
    ) -> UploadedReceipt:
        entry = UploadedReceipt(
            upload_id=upload_id,
            filename=filename,
            mime_type=mime_type,
            data=data,
            created_at=self._clock(),
        )
        with self._lock:
            bucket = self._sessions.setdefault(session_id, OrderedDict())
            if upload_id in bucket:
                bucket.move_to_end(upload_id)
            bucket[upload_id] = entry
            while len(bucket) > self.max_per_session:
                bucket.popitem(last=False)
        return entry

    def get_many(
        self, session_id: str, upload_ids: Sequence[str]
    ) -> list[UploadedReceipt]:
        with self._lock:
            bucket = self._sessions.get(session_id)
            if not bucket:
                return []
            results: list[UploadedReceipt] = []
            seen: set[str] = set()
            for upload_id in upload_ids:
                if upload_id in seen:
                    continue
                seen.add(upload_id)
                entry = bucket.get(upload_id)
                if entry is not None:
                    results.append(entry)
            return results

    def clear_session(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)

    def prune_expired(self, ttl_seconds: float) -> int:
        now = self._clock()
        cutoff = now - float(ttl_seconds)
        pruned = 0
        with self._lock:
            for session_id, bucket in list(self._sessions.items()):
                for upload_id, entry in list(bucket.items()):
                    if entry.created_at <= cutoff:
                        bucket.pop(upload_id, None)
                        pruned += 1
                if not bucket:
                    self._sessions.pop(session_id, None)
        return pruned


default_event_bus: SessionEventBus = SessionEventBus()
default_upload_buffer: UploadBuffer = UploadBuffer()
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
    guild_id: str | None = None,
    default_ledger_id: str | None = None,
    scopes: list[dict] | None = None,
) -> dict:
    """Create a new PROCESSING receipt session in Firestore and publish its snapshot."""
    session_id = str(uuid.uuid4())
    extra_kwargs: dict[str, Any] = {}
    if guild_id is not None:
        extra_kwargs["guild_id"] = guild_id
    if default_ledger_id is not None:
        extra_kwargs["default_ledger_id"] = default_ledger_id
    if scopes is not None:
        extra_kwargs["scopes"] = scopes
    doc = await asyncio.to_thread(
        store.create_session,
        session_id=session_id,
        discord_info=discord_info,
        image_url=image_url,
        users=users,
        default_payer=default_payer,
        title_hint=title_hint,
        **extra_kwargs,
    )
    event_bus.publish(session_id, serialize_session(doc))
    return doc


def create_quick_web_session(
    store: SessionStore,
    *,
    discord_info: dict,
    users: list[str],
    default_payer: str | None,
    guild_id: str | None = None,
    default_ledger_id: str | None = None,
    scopes: list[dict] | None = None,
) -> dict:
    """Register a READY quick_web session in memory and persist asynchronously."""
    session_id = str(uuid.uuid4())
    extra_kwargs: dict[str, Any] = {}
    if guild_id is not None:
        extra_kwargs["guild_id"] = guild_id
    if default_ledger_id is not None:
        extra_kwargs["default_ledger_id"] = default_ledger_id
    if scopes is not None:
        extra_kwargs["scopes"] = scopes
    doc = store.create_session(
        session_id=session_id,
        discord_info=discord_info,
        image_url=None,
        users=users,
        default_payer=default_payer,
        title_hint="",
        status="READY",
        mode="quick_web",
        defer_persist=True,
        **extra_kwargs,
    )
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        track_background_task(
            asyncio.to_thread(store.flush_deferred_session, session_id)
        )
    return doc


def _sanitize_upload_filename(filename: str | None, mime_type: str) -> str:
    fallback_ext = _MIME_EXT_MAP.get(mime_type, ".jpg")
    fallback = f"receipt{fallback_ext}"
    if not isinstance(filename, str) or not filename.strip():
        return fallback
    basename = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", basename).strip("._-")
    if not cleaned:
        return fallback
    if "." not in cleaned:
        cleaned = f"{cleaned}{fallback_ext}"
    if len(cleaned) > 80:
        stem, ext = os.path.splitext(cleaned)
        cleaned = f"{stem[: max(1, 80 - len(ext))]}{ext}"
    return cleaned


def _dedupe_filename(filename: str, used: set[str]) -> str:
    if filename not in used:
        used.add(filename)
        return filename
    stem, ext = os.path.splitext(filename)
    counter = 2
    while True:
        candidate = f"{stem}_{counter}{ext}"
        if candidate not in used:
            used.add(candidate)
            return candidate
        counter += 1


async def _get_session_fast(store: SessionStore, session_id: str) -> dict:
    if hasattr(store, "get_cached_session"):
        cached = store.get_cached_session(session_id)
        if cached is not None:
            return cached
    return await asyncio.to_thread(store.get_session, session_id)


async def parse_session_receipt(
    session_id: str,
    image_bytes: bytes,
    mime_type: str,
    filename: str,
    store: SessionStore,
    upload_buffer: UploadBuffer,
    *,
    extractor=extract_receipt,
) -> dict:
    """Validate, extract items from an uploaded receipt image, and buffer bytes if session stays active."""
    clean_mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if not clean_mime.startswith("image/"):
        raise SplitValidationError("Uploaded file must be an image.")
    if not image_bytes:
        raise SplitValidationError("Uploaded receipt image is empty.")
    if len(image_bytes) > MAX_UPLOAD_IMAGE_BYTES:
        raise SplitValidationError(
            f"Uploaded receipt image exceeds the {MAX_UPLOAD_IMAGE_BYTES // (1024 * 1024)} MiB limit."
        )

    session_doc = await _get_session_fast(store, session_id)
    if session_doc.get("mode", "receipt") != "quick_web":
        raise SplitValidationError(
            "Receipt upload is only supported for quick web payment sessions."
        )
    if session_doc.get("status") in ("SUBMITTING", "SUBMITTED"):
        raise SessionConflictError(
            "Session has already been submitted or is currently being submitted."
        )

    upload_id = uuid.uuid4().hex[:12]
    safe_filename = _sanitize_upload_filename(filename, clean_mime)
    fallback_currency = _extract_default_scope_currency(session_doc) or UNIFIED_CURRENCY
    timeout = float(LLM_TIMEOUT_SECONDS)

    response: dict[str, Any]
    try:
        if _extractor_accepts_timeout(extractor):
            extract_coro = extractor(image_bytes, clean_mime, timeout_seconds=timeout)
        else:
            extract_coro = extractor(image_bytes, clean_mime)
        result = await asyncio.wait_for(extract_coro, timeout=timeout)

        extraction = result.extraction
        title = (extraction.title or "").strip()
        currency = (extraction.currency or "").strip().upper()
        if currency not in SUPPORTED_CURRENCY:
            currency = fallback_currency
        items = [
            {
                "id": item.id or f"item_{idx}",
                "name": item.name,
                "price": float(item.price),
            }
            for idx, item in enumerate(extraction.items, start=1)
        ]
        response = {
            "uploadId": upload_id,
            "parsed": True,
            "title": title,
            "currency": currency,
            "serviceChargeDetected": bool(extraction.service_charge_detected),
            "items": items,
        }
    except Exception as exc:
        sanitized_log = _sanitize_secret_text(str(exc))
        logger.error(
            "In-page receipt extraction failed for session %s (%s): %s",
            session_id,
            type(exc).__name__,
            sanitized_log,
        )
        response = {
            "uploadId": upload_id,
            "parsed": False,
            "error": _format_processing_error(exc),
        }

    # Re-check session status after extraction to prevent retaining bytes post-submit.
    still_active = False
    try:
        current_doc = await _get_session_fast(store, session_id)
        still_active = current_doc.get("status") not in ("SUBMITTING", "SUBMITTED")
    except Exception:
        still_active = False

    if still_active:
        upload_buffer.put(
            session_id,
            upload_id,
            safe_filename,
            clean_mime,
            image_bytes,
        )

    return response


def _extractor_accepts_timeout(extractor: Any) -> bool:
    try:
        sig = inspect.signature(extractor)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.name == "timeout_seconds" or param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
    return False


def _supports_kwarg(callable_obj: Any, kwarg_name: str) -> bool:
    try:
        params = inspect.signature(callable_obj).parameters
    except (TypeError, ValueError):
        return False
    return kwarg_name in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _extract_default_scope_currency(session_doc: dict | None) -> str | None:
    if not isinstance(session_doc, dict):
        return None
    scopes = session_doc.get("scopes")
    if not isinstance(scopes, list) or not scopes:
        return None
    default_ledger_id = session_doc.get("defaultLedgerId")
    selected = None
    if default_ledger_id is not None:
        for scope in scopes:
            if isinstance(scope, dict) and scope.get("ledgerId") == default_ledger_id:
                selected = scope
                break
    if selected is None:
        selected = scopes[0] if isinstance(scopes[0], dict) else None
    if selected is None:
        return None
    base_cur = str(selected.get("baseCurrency") or "").strip().upper()
    return base_cur if base_cur in SUPPORTED_CURRENCY else None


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
    fallback_currency: str | None = None,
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
            resolved_fallback = (fallback_currency or "").strip().upper()
            if resolved_fallback not in SUPPORTED_CURRENCY:
                try:
                    existing_doc = await asyncio.to_thread(
                        store.get_session, session_id
                    )
                except Exception:
                    existing_doc = None
                resolved_fallback = (
                    _extract_default_scope_currency(existing_doc) or UNIFIED_CURRENCY
                )
            currency = resolved_fallback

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
    raise RuntimeError(
        "Either payment_pipeline or payment_ops must be provided for legacy submission."
    )


def _parse_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass
class _SubmissionContext:
    owner_id: int | None
    orig_channel_id: int | None
    source_message_id: int | None
    submitted_by: str
    pipeline: Any
    valid_users: list[str]
    base_currency: str
    ledger_id: str
    ledger_name: str
    is_main: bool
    fx_fn: Any
    undo_validator: Any
    reply_channel_id: int
    channel_label: str
    meta_guild_id: str | None
    meta_log_channel_id: int | None
    meta_user_discord_map: Any
    meta_main_payment_channel_id: int | None
    meta_group_payment_channel_ids: tuple[int, ...]


async def _resolve_submission_context(
    session_doc: dict,
    body: dict,
    *,
    runtime_manager: Any,
    legacy_pipeline: Any,
    payment_ops: Any,
) -> _SubmissionContext:
    discord_info = session_doc.get("discordInfo") or {}
    owner_id = _parse_optional_int(discord_info.get("userId"))
    orig_channel_id = _parse_optional_int(discord_info.get("channelId"))
    source_message_id = _parse_optional_int(discord_info.get("messageId"))
    submitted_by = str(discord_info.get("userName") or "unknown")

    undo_validator = None
    if runtime_manager is not None:
        raw_guild_id = session_doc.get("guildId")
        if raw_guild_id is None or not str(raw_guild_id).strip():
            raise SplitValidationError("Session is missing guild information.")
        guild_id = str(raw_guild_id).strip()

        raw_ledger_id = body.get("ledgerId")
        if raw_ledger_id is None:
            ledger_id = str(session_doc.get("defaultLedgerId") or "main")
        elif isinstance(raw_ledger_id, str) and raw_ledger_id.strip():
            ledger_id = raw_ledger_id.strip()
        else:
            raise SplitValidationError("ledgerId must be a non-empty string.")

        session_scopes = session_doc.get("scopes")
        if session_scopes is not None:
            if not isinstance(session_scopes, list):
                raise SplitValidationError("Session scopes metadata is malformed.")
            allowed_ledger_ids = {
                s.get("ledgerId")
                for s in session_scopes
                if isinstance(s, dict) and s.get("ledgerId") is not None
            }
            if ledger_id not in allowed_ledger_ids:
                raise SplitValidationError(
                    f"Target ledger '{ledger_id}' is not authorized for this session."
                )

        guild_state = await asyncio.to_thread(runtime_manager.get_guild, guild_id)
        if guild_state is None or not guild_state.setup_complete:
            raise SplitValidationError(
                "This server is not set up. Please run !setup first."
            )
        if not guild_state.active:
            raise SessionConflictError(
                "This server's bot is currently paused. Re-enable it with !switch before submitting."
            )

        ledger = guild_state.get_ledger(ledger_id)
        if ledger is None:
            raise SplitValidationError(
                "The selected group no longer exists. Please choose another scope or start a new session."
            )

        if not ledger.is_main:
            uploader_name = guild_state.get_username_by_discord_id(
                discord_info.get("userId")
            )
            if uploader_name is None or uploader_name not in ledger.users:
                raise SplitValidationError(
                    f"You are no longer a member of group '{ledger.name}'."
                )

        scope = guild_state.make_scope(ledger_id)
        if scope is None:
            raise SplitValidationError("Target ledger scope is unavailable.")

        valid_users = list(ledger.users)
        base_currency = (ledger.base_currency or UNIFIED_CURRENCY).upper()
        ledger_name = ledger.name
        is_main = bool(ledger.is_main)
        pipeline = PaymentPipeline(
            ledger,
            runtime_manager.repo,
            task_tracker=track_background_task,
        )
        fx_fn = exchange_currency
        undo_validator = runtime_manager.validate_undo_target

        reply_channel_id = (
            orig_channel_id
            if orig_channel_id is not None
            else (
                ledger.payment_channel_id
                if ledger.payment_channel_id is not None
                else scope.main_payment_channel_id
            )
        )
        channel_label = (
            "payment"
            if reply_channel_id == scope.main_payment_channel_id
            or reply_channel_id in scope.group_payment_channel_ids
            else "others"
        )
        meta_guild_id = scope.guild_id
        meta_log_channel_id = scope.log_channel_id
        meta_user_discord_map = scope.user_discord_map
        meta_main_payment_channel_id = scope.main_payment_channel_id
        meta_group_payment_channel_ids = scope.group_payment_channel_ids
    else:
        pipeline = legacy_pipeline
        valid_users = list(pipeline.users or ())
        base_currency = UNIFIED_CURRENCY
        ledger_id = "main"
        ledger_name = "server"
        is_main = True
        fx_fn = pipeline.exchange_fn

        reply_channel_id = (
            orig_channel_id if orig_channel_id is not None else PAYMENT_CHANNEL_ID
        )
        channel_label = "payment"
        meta_guild_id = None
        meta_log_channel_id = LOG_CHANNEL_ID
        if payment_ops is not None:
            meta_user_discord_map = (
                payment_ops.get("user_discord_map")
                if isinstance(payment_ops, dict)
                else getattr(payment_ops, "user_discord_map", None)
            )
        else:
            meta_user_discord_map = None
        meta_main_payment_channel_id = PAYMENT_CHANNEL_ID
        meta_group_payment_channel_ids = ()

    return _SubmissionContext(
        owner_id=owner_id,
        orig_channel_id=orig_channel_id,
        source_message_id=source_message_id,
        submitted_by=submitted_by,
        pipeline=pipeline,
        valid_users=valid_users,
        base_currency=base_currency,
        ledger_id=ledger_id,
        ledger_name=ledger_name,
        is_main=is_main,
        fx_fn=fx_fn,
        undo_validator=undo_validator,
        reply_channel_id=reply_channel_id,
        channel_label=channel_label,
        meta_guild_id=meta_guild_id,
        meta_log_channel_id=meta_log_channel_id,
        meta_user_discord_map=meta_user_discord_map,
        meta_main_payment_channel_id=meta_main_payment_channel_id,
        meta_group_payment_channel_ids=meta_group_payment_channel_ids,
    )


async def _fetch_exchange_rate(
    fx_fn: Any,
    from_currency: str,
    base_currency: str,
    session_id: str,
) -> float:
    try:
        if _supports_kwarg(fx_fn, "to_cur"):
            _, exchange_rate = await asyncio.to_thread(
                fx_fn,
                from_currency,
                1.0,
                to_cur=base_currency,
            )
        else:
            _, exchange_rate = await asyncio.to_thread(
                fx_fn, from_currency, 1.0
            )
        if (
            isinstance(exchange_rate, bool)
            or not isinstance(exchange_rate, (int, float))
            or not math.isfinite(float(exchange_rate))
            or float(exchange_rate) <= 0
        ):
            raise ValueError(f"Invalid exchange rate returned: {exchange_rate!r}")
        return float(exchange_rate)
    except Exception as exc:
        logger.error(
            "Exchange rate lookup failed for session %s (%s -> %s, %s): %s",
            session_id,
            from_currency,
            base_currency,
            type(exc).__name__,
            _sanitize_secret_text(str(exc)),
        )
        raise ExchangeRateError(
            "Could not fetch live exchange rate — please try again."
        ) from None


def _format_currency_text(
    currency_fn: Any,
    currency: str,
    exchange_rate: float,
    base_currency: str,
) -> str:
    if _supports_kwarg(currency_fn, "base_currency"):
        return currency_fn(
            currency,
            exchange_rate,
            base_currency=base_currency,
        )
    return currency_fn(currency, exchange_rate)


async def submit_session(
    body: dict,
    bot: Any,
    store: SessionStore,
    event_bus: SessionEventBus,
    *,
    payment_ops: Any = None,
    payment_pipeline: Any = None,
    runtime_manager: Any = None,
) -> dict:
    """Validate, atomically claim, apply payments, post Discord confirmation, and finalize."""
    if not isinstance(body, dict):
        raise SplitValidationError("Request body must be a JSON object.")

    raw_session_id = body.get("sessionId")
    if not isinstance(raw_session_id, str) or not raw_session_id.strip():
        raise SplitValidationError("sessionId is required.")
    session_id = raw_session_id.strip()

    if runtime_manager is None and payment_pipeline is None and payment_ops is None:
        from payment.payment_logic import get_runtime_manager

        runtime_manager = get_runtime_manager()

    legacy_pipeline = (
        _resolve_payment_pipeline(payment_pipeline, payment_ops)
        if runtime_manager is None
        else None
    )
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

        items = body.get("items")
        ctx = await _resolve_submission_context(
            session_doc,
            body,
            runtime_manager=runtime_manager,
            legacy_pipeline=legacy_pipeline,
            payment_ops=payment_ops,
        )

        # Validate payer, currency, items, owners, and negative net debtors before external FX calls.
        preliminary = compute_split(
            payer=body.get("payer"),
            currency=body.get("currency", ctx.base_currency),
            service_charge=service_charge,
            items=items,
            valid_users=ctx.valid_users,
            supported_currencies=SUPPORTED_CURRENCY,
            unified_currency=ctx.base_currency,
            exchange_rate=1.0,
            round_dp=ROUND_OFF_DP,
        )

        if preliminary.currency != ctx.base_currency:
            exchange_rate = await _fetch_exchange_rate(
                ctx.fx_fn, preliminary.currency, ctx.base_currency, session_id
            )
            split_result = compute_split(
                payer=preliminary.payer,
                currency=preliminary.currency,
                service_charge=preliminary.service_charge,
                items=items,
                valid_users=ctx.valid_users,
                supported_currencies=SUPPORTED_CURRENCY,
                unified_currency=ctx.base_currency,
                exchange_rate=exchange_rate,
                round_dp=ROUND_OFF_DP,
            )
        else:
            split_result = preliminary

        msg_time = datetime.now(TIMEZONE)
        reason_fn = getattr(ctx.pipeline, "build_reason_text", build_reason_text)
        currency_fn = getattr(ctx.pipeline, "build_currency_text", build_currency_text)
        reason_text = reason_fn(effective_title)
        currency_text = _format_currency_text(
            currency_fn,
            split_result.currency,
            split_result.exchange_rate,
            ctx.base_currency,
        )
        log_cmd = f"!pm (image) {clean_title}".strip()

        scope_prefix = "" if ctx.is_main else f"[{ctx.ledger_name}] "
        base_cur_suffix = (
            f" {ctx.base_currency}"
            if (not ctx.is_main or ctx.base_currency != "HKD")
            else ""
        )

        prepared: list[PreparedPayment] = [
            PreparedPayment(
                draft=None,
                payers=record.debtor,
                payees=split_result.payer,
                operation_text="owe",
                actual_amount=record.amount,
                reason_text=reason_text,
                log_content=(
                    f"{scope_prefix}{ctx.submitted_by}: {record.debtor} owe {split_result.payer} "
                    f"${record.amount}{base_cur_suffix}{reason_text}{currency_text}"
                ),
            )
            for record in split_result.records
        ]

        meta = BatchMetadata(
            author_id=ctx.owner_id if ctx.owner_id is not None else 0,
            author_name=ctx.submitted_by,
            channel_label=ctx.channel_label,
            command_text=log_cmd,
            timestamp=msg_time,
            source_message_id=ctx.source_message_id,
            allows_edit=False,
            embed_image_url=session_doc.get("imageUrl"),
            extra_log_fields={"sessionId": session_id},
            guild_id=ctx.meta_guild_id,
            ledger_id=ctx.ledger_id,
            ledger_name=ctx.ledger_name,
            is_main=ctx.is_main,
            base_currency=ctx.base_currency,
            log_channel_id=ctx.meta_log_channel_id,
            channel_id=ctx.reply_channel_id,
            user_discord_map=ctx.meta_user_discord_map,
            main_payment_channel_id=ctx.meta_main_payment_channel_id,
            group_payment_channel_ids=ctx.meta_group_payment_channel_ids,
        )

        def mark_applied() -> None:
            nonlocal payment_applied
            payment_applied = True

        execution = await ctx.pipeline.execute_batch(
            prepared,
            meta,
            bot=bot,
            reply_to=(ctx.reply_channel_id, ctx.source_message_id),
            wait_for_undo=False,
            on_applied=mark_applied,
            undo_validator=ctx.undo_validator,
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
            "ledgerId": ctx.ledger_id,
            "ledgerName": ctx.ledger_name,
            "baseCurrency": ctx.base_currency,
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


async def submit_batch_session(
    body: dict,
    bot: Any,
    store: SessionStore,
    event_bus: SessionEventBus,
    *,
    upload_buffer: UploadBuffer | None = None,
    runtime_manager: Any = None,
    payment_pipeline: Any = None,
    payment_ops: Any = None,
) -> dict:
    """Validate, atomically claim, apply a mixed Owe/Pay-back batch, post confirmation, and finalize."""
    if not isinstance(body, dict):
        raise SplitValidationError("Request body must be a JSON object.")

    raw_session_id = body.get("sessionId")
    if not isinstance(raw_session_id, str) or not raw_session_id.strip():
        raise SplitValidationError("sessionId is required.")
    session_id = raw_session_id.strip()

    effective_upload_buffer = (
        upload_buffer if upload_buffer is not None else default_upload_buffer
    )

    if runtime_manager is None and payment_pipeline is None and payment_ops is None:
        from payment.payment_logic import get_runtime_manager

        runtime_manager = get_runtime_manager()

    legacy_pipeline = (
        _resolve_payment_pipeline(payment_pipeline, payment_ops)
        if runtime_manager is None
        else None
    )
    session_doc, prev_status = await asyncio.to_thread(
        store.claim_for_submit, session_id
    )

    payment_applied = False
    try:
        if session_doc.get("mode", "receipt") != "quick_web":
            raise SplitValidationError(
                "Batch submission is only supported for quick web payment sessions."
            )

        ctx = await _resolve_submission_context(
            session_doc,
            body,
            runtime_manager=runtime_manager,
            legacy_pipeline=legacy_pipeline,
            payment_ops=payment_ops,
        )

        raw_entries = body.get("entries")
        if not isinstance(raw_entries, list) or len(raw_entries) == 0:
            raise SplitValidationError("At least one payment entry is required.")
        if len(raw_entries) > MAX_BATCH_ENTRIES:
            raise SplitValidationError(
                f"A batch cannot exceed {MAX_BATCH_ENTRIES} entries."
            )

        # Preliminary validation pass before any external FX lookups.
        validated_entries: list[dict[str, Any]] = []
        referenced_upload_ids: list[str] = []
        for idx, entry in enumerate(raw_entries, start=1):
            if not isinstance(entry, dict):
                raise SplitValidationError(f"Entry #{idx} must be an object.")
            entry_type = entry.get("type")
            if entry_type == "owe":
                raw_title = entry.get("title")
                if raw_title is None:
                    clean_title = ""
                elif isinstance(raw_title, str):
                    clean_title = " ".join(raw_title.split())[:MAX_TITLE_LENGTH]
                else:
                    raise SplitValidationError(f"Entry #{idx}: title must be a string.")

                service_charge = entry.get("serviceCharge", False)
                if not isinstance(service_charge, bool):
                    raise SplitValidationError(
                        f"Entry #{idx}: serviceCharge must be a boolean."
                    )

                normalized_items = normalize_split_items(entry.get("items"))
                prelim = compute_split(
                    payer=entry.get("payer"),
                    currency=entry.get("currency", ctx.base_currency),
                    service_charge=service_charge,
                    items=normalized_items,
                    valid_users=ctx.valid_users,
                    supported_currencies=SUPPORTED_CURRENCY,
                    unified_currency=ctx.base_currency,
                    exchange_rate=1.0,
                    round_dp=ROUND_OFF_DP,
                )

                raw_upload_id = entry.get("uploadId")
                if raw_upload_id is not None:
                    if not isinstance(raw_upload_id, str):
                        raise SplitValidationError(
                            f"Entry #{idx}: uploadId must be a string."
                        )
                    upload_id = raw_upload_id.strip() or None
                else:
                    upload_id = None
                if upload_id is not None:
                    referenced_upload_ids.append(upload_id)

                validated_entries.append(
                    {
                        "type": "owe",
                        "title": clean_title,
                        "items": normalized_items,
                        "prelim": prelim,
                    }
                )
            elif entry_type == "direct":
                raw_op = entry.get("operation", "owe")
                if not isinstance(raw_op, str) or raw_op not in ("owe", "payback"):
                    raise SplitValidationError(
                        f"Entry #{idx}: operation must be 'owe' or 'payback'."
                    )
                raw_reason = entry.get("reason")
                if raw_reason is None:
                    clean_reason = ""
                elif isinstance(raw_reason, str):
                    clean_reason = " ".join(raw_reason.split())[:MAX_TITLE_LENGTH]
                else:
                    raise SplitValidationError(
                        f"Entry #{idx}: reason must be a string."
                    )

                service_charge = entry.get("serviceCharge", False)
                if not isinstance(service_charge, bool):
                    raise SplitValidationError(
                        f"Entry #{idx}: serviceCharge must be a boolean."
                    )

                prelim = compute_direct_payment(
                    payers=entry.get("payers"),
                    payee=entry.get("payee"),
                    amount=entry.get("amount"),
                    currency=entry.get("currency", ctx.base_currency),
                    service_charge=service_charge,
                    valid_users=ctx.valid_users,
                    supported_currencies=SUPPORTED_CURRENCY,
                    operation=raw_op,
                    unified_currency=ctx.base_currency,
                    exchange_rate=1.0,
                    round_dp=ROUND_OFF_DP,
                )
                validated_entries.append(
                    {
                        "type": "direct",
                        "operation": raw_op,
                        "reason": clean_reason,
                        "amount": entry.get("amount"),
                        "prelim": prelim,
                    }
                )
            elif entry_type == "payback":
                raw_reason = entry.get("reason")
                if raw_reason is None:
                    clean_reason = ""
                elif isinstance(raw_reason, str):
                    clean_reason = " ".join(raw_reason.split())[:MAX_TITLE_LENGTH]
                else:
                    raise SplitValidationError(
                        f"Entry #{idx}: reason must be a string."
                    )

                service_charge = entry.get("serviceCharge", False)
                if not isinstance(service_charge, bool):
                    raise SplitValidationError(
                        f"Entry #{idx}: serviceCharge must be a boolean."
                    )

                prelim = compute_payback(
                    payers=entry.get("payers"),
                    payee=entry.get("payee"),
                    amount=entry.get("amount"),
                    currency=entry.get("currency", ctx.base_currency),
                    service_charge=service_charge,
                    valid_users=ctx.valid_users,
                    supported_currencies=SUPPORTED_CURRENCY,
                    unified_currency=ctx.base_currency,
                    exchange_rate=1.0,
                    round_dp=ROUND_OFF_DP,
                )
                validated_entries.append(
                    {
                        "type": "payback",
                        "reason": clean_reason,
                        "amount": entry.get("amount"),
                        "prelim": prelim,
                    }
                )
            else:
                raise SplitValidationError(
                    f"Entry #{idx} has unsupported type: {entry_type!r}."
                )

        # Deduplicated FX lookups for all non-base currencies.
        fx_rates: dict[str, float] = {ctx.base_currency: 1.0}
        for validated in validated_entries:
            cur = validated["prelim"].currency
            if cur not in fx_rates:
                fx_rates[cur] = await _fetch_exchange_rate(
                    ctx.fx_fn, cur, ctx.base_currency, session_id
                )

        msg_time = datetime.now(TIMEZONE)
        reason_fn = getattr(ctx.pipeline, "build_reason_text", build_reason_text)
        currency_fn = getattr(ctx.pipeline, "build_currency_text", build_currency_text)
        scope_prefix = "" if ctx.is_main else f"[{ctx.ledger_name}] "
        base_cur_suffix = (
            f" {ctx.base_currency}"
            if (not ctx.is_main or ctx.base_currency != "HKD")
            else ""
        )

        prepared: list[PreparedPayment] = []
        entries_summary: list[dict[str, Any]] = []
        first_label = ""

        for validated in validated_entries:
            if validated["type"] == "owe":
                prelim = validated["prelim"]
                clean_title = validated["title"]
                if not first_label and clean_title:
                    first_label = clean_title
                rate = fx_rates[prelim.currency]
                if prelim.currency != ctx.base_currency:
                    split_result = compute_split(
                        payer=prelim.payer,
                        currency=prelim.currency,
                        service_charge=prelim.service_charge,
                        items=validated["items"],
                        valid_users=ctx.valid_users,
                        supported_currencies=SUPPORTED_CURRENCY,
                        unified_currency=ctx.base_currency,
                        exchange_rate=rate,
                        round_dp=ROUND_OFF_DP,
                    )
                else:
                    split_result = prelim

                reason_text = reason_fn(clean_title)
                currency_text = _format_currency_text(
                    currency_fn,
                    split_result.currency,
                    split_result.exchange_rate,
                    ctx.base_currency,
                )
                for record in split_result.records:
                    prepared.append(
                        PreparedPayment(
                            draft=None,
                            payers=record.debtor,
                            payees=split_result.payer,
                            operation_text="owe",
                            actual_amount=record.amount,
                            reason_text=reason_text,
                            log_content=(
                                f"{scope_prefix}{ctx.submitted_by}: {record.debtor} owe {split_result.payer} "
                                f"${record.amount}{base_cur_suffix}{reason_text}{currency_text}"
                            ),
                        )
                    )
                entries_summary.append(
                    {
                        "type": "owe",
                        "payer": split_result.payer,
                        "title": clean_title,
                        "currency": split_result.currency,
                        "serviceCharge": split_result.service_charge,
                        "exchangeRate": split_result.exchange_rate,
                        "records": [
                            {"debtor": r.debtor, "amount": r.amount}
                            for r in split_result.records
                        ],
                    }
                )
            elif validated["type"] == "direct":
                prelim = validated["prelim"]
                clean_reason = validated["reason"]
                operation = validated["operation"]
                if not first_label and clean_reason:
                    first_label = clean_reason
                rate = fx_rates[prelim.currency]
                if prelim.currency != ctx.base_currency:
                    direct_result = compute_direct_payment(
                        payers=prelim.payers,
                        payee=prelim.payee,
                        amount=validated["amount"],
                        currency=prelim.currency,
                        service_charge=prelim.service_charge,
                        valid_users=ctx.valid_users,
                        supported_currencies=SUPPORTED_CURRENCY,
                        operation=operation,
                        unified_currency=ctx.base_currency,
                        exchange_rate=rate,
                        round_dp=ROUND_OFF_DP,
                    )
                else:
                    direct_result = prelim

                payers_csv = ",".join(direct_result.payers)
                reason_text = reason_fn(clean_reason)
                currency_text = _format_currency_text(
                    currency_fn,
                    direct_result.currency,
                    direct_result.exchange_rate,
                    ctx.base_currency,
                )
                is_owe = operation == "owe"
                op_text = "owe" if is_owe else "pay back"
                # Match PaymentPipeline.prepare_drafts: owe transfers payers -> payee;
                # pay back swaps direction so payee's receivable drops and payers' debt drops.
                ledger_payers = payers_csv if is_owe else direct_result.payee
                ledger_payees = direct_result.payee if is_owe else payers_csv
                prepared.append(
                    PreparedPayment(
                        draft=None,
                        payers=ledger_payers,
                        payees=ledger_payees,
                        operation_text=op_text,
                        actual_amount=direct_result.amount,
                        reason_text=reason_text,
                        log_content=(
                            f"{scope_prefix}{ctx.submitted_by}: {payers_csv} {op_text} {direct_result.payee} "
                            f"${direct_result.amount}{base_cur_suffix}{reason_text}{currency_text}"
                        ),
                    )
                )
                entries_summary.append(
                    {
                        "type": "direct",
                        "operation": operation,
                        "payers": list(direct_result.payers),
                        "payee": direct_result.payee,
                        "reason": clean_reason,
                        "currency": direct_result.currency,
                        "serviceCharge": direct_result.service_charge,
                        "exchangeRate": direct_result.exchange_rate,
                        "amount": direct_result.amount,
                    }
                )
            else:
                prelim = validated["prelim"]
                clean_reason = validated["reason"]
                if not first_label and clean_reason:
                    first_label = clean_reason
                rate = fx_rates[prelim.currency]
                if prelim.currency != ctx.base_currency:
                    payback_result = compute_payback(
                        payers=prelim.payers,
                        payee=prelim.payee,
                        amount=validated["amount"],
                        currency=prelim.currency,
                        service_charge=prelim.service_charge,
                        valid_users=ctx.valid_users,
                        supported_currencies=SUPPORTED_CURRENCY,
                        unified_currency=ctx.base_currency,
                        exchange_rate=rate,
                        round_dp=ROUND_OFF_DP,
                    )
                else:
                    payback_result = prelim

                payers_csv = ",".join(payback_result.payers)
                reason_text = reason_fn(clean_reason)
                currency_text = _format_currency_text(
                    currency_fn,
                    payback_result.currency,
                    payback_result.exchange_rate,
                    ctx.base_currency,
                )
                prepared.append(
                    PreparedPayment(
                        draft=None,
                        payers=payback_result.payee,
                        payees=payers_csv,
                        operation_text="pay back",
                        actual_amount=payback_result.amount,
                        reason_text=reason_text,
                        log_content=(
                            f"{scope_prefix}{ctx.submitted_by}: {payers_csv} pay back {payback_result.payee} "
                            f"${payback_result.amount}{base_cur_suffix}{reason_text}{currency_text}"
                        ),
                    )
                )
                entries_summary.append(
                    {
                        "type": "payback",
                        "payers": list(payback_result.payers),
                        "payee": payback_result.payee,
                        "reason": clean_reason,
                        "currency": payback_result.currency,
                        "serviceCharge": payback_result.service_charge,
                        "exchangeRate": payback_result.exchange_rate,
                        "amount": payback_result.amount,
                    }
                )

        # Collect referenced receipt uploads within the 8 MiB Discord attachment budget.
        selected_files: list[tuple[str, bytes]] = []
        pre_warnings: list[str] = []
        if referenced_upload_ids:
            uploads = effective_upload_buffer.get_many(
                session_id, referenced_upload_ids
            )
            total_bytes = 0
            used_names: set[str] = set()
            omitted_for_size = False
            for rec in uploads:
                if total_bytes + len(rec.data) <= MAX_DISCORD_ATTACHMENT_BYTES:
                    unique_name = _dedupe_filename(rec.filename, used_names)
                    selected_files.append((unique_name, rec.data))
                    total_bytes += len(rec.data)
                else:
                    omitted_for_size = True
            if omitted_for_size:
                pre_warnings.append(ATTACHMENT_BUDGET_WARNING)

        log_cmd = f"@bot (web) {first_label}".strip()
        meta = BatchMetadata(
            author_id=ctx.owner_id if ctx.owner_id is not None else 0,
            author_name=ctx.submitted_by,
            channel_label=ctx.channel_label,
            command_text=log_cmd,
            timestamp=msg_time,
            source_message_id=ctx.source_message_id,
            allows_edit=False,
            embed_image_url=None,
            embed_files=tuple(selected_files),
            extra_log_fields={"sessionId": session_id},
            guild_id=ctx.meta_guild_id,
            ledger_id=ctx.ledger_id,
            ledger_name=ctx.ledger_name,
            is_main=ctx.is_main,
            base_currency=ctx.base_currency,
            log_channel_id=ctx.meta_log_channel_id,
            channel_id=ctx.reply_channel_id,
            user_discord_map=ctx.meta_user_discord_map,
            main_payment_channel_id=ctx.meta_main_payment_channel_id,
            group_payment_channel_ids=ctx.meta_group_payment_channel_ids,
        )

        def mark_applied() -> None:
            nonlocal payment_applied
            payment_applied = True

        execution = await ctx.pipeline.execute_batch(
            prepared,
            meta,
            bot=bot,
            reply_to=(ctx.reply_channel_id, ctx.source_message_id),
            wait_for_undo=False,
            on_applied=mark_applied,
            undo_validator=ctx.undo_validator,
            background_audit_log=True,
        )

        effective_upload_buffer.clear_session(session_id)

        all_warnings = [*pre_warnings, *execution.warnings]
        warning = (
            " ".join(dict.fromkeys(all_warnings)) if all_warnings else None
        )

        submitted_result = {
            "mode": "quick_web",
            "ledgerId": ctx.ledger_id,
            "ledgerName": ctx.ledger_name,
            "baseCurrency": ctx.base_currency,
            "entries": entries_summary,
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
        else:
            effective_upload_buffer.clear_session(session_id)
        raise


async def session_cleanup_loop(
    store: SessionStore,
    interval_seconds: int = 3600,
    *,
    upload_buffer: UploadBuffer | None = None,
) -> None:
    """Periodically delete expired sessions, prune upload buffer, and recover stale PROCESSING sessions."""
    buffer_to_prune = (
        upload_buffer if upload_buffer is not None else default_upload_buffer
    )
    while True:
        try:
            deleted, recovered = await asyncio.to_thread(
                store.cleanup_expired_and_stale
            )
            pruned_uploads = buffer_to_prune.prune_expired(SESSION_TTL_SECONDS)
            if deleted or recovered or pruned_uploads:
                logger.info(
                    "Session cleanup completed: deleted=%d, recovered=%d, pruned_uploads=%d",
                    deleted,
                    recovered,
                    pruned_uploads,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Session cleanup iteration failed")
        await asyncio.sleep(interval_seconds)
