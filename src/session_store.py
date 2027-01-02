import asyncio
from collections.abc import Callable
import copy
from datetime import datetime, timedelta, timezone
import re
import threading
from typing import Any

from firebase_admin import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

STALE_PROCESSING_ERROR_MESSAGE = (
    "Receipt parsing timed out or was interrupted — you can enter items manually."
)

_SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


class SessionError(Exception):
    """Base error for receipt splitting sessions."""


class SessionNotFoundError(SessionError):
    """Raised when a session document does not exist."""


class SessionExpiredError(SessionError):
    """Raised when a session has passed its expiration timestamp."""


class SessionConflictError(SessionError):
    """Raised when a session state transition conflicts with its current status."""


class SessionEventBus:
    """In-process pub/sub bus delivering session snapshots to SSE subscribers."""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue]] = {}

    def subscribe(self, session_id: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        self._subscribers.setdefault(session_id, set()).add(queue)
        return queue

    def unsubscribe(self, session_id: str, queue: asyncio.Queue) -> None:
        queues = self._subscribers.get(session_id)
        if not queues:
            return
        queues.discard(queue)
        if not queues:
            self._subscribers.pop(session_id, None)

    def publish(self, session_id: str, snapshot: dict) -> None:
        queues = list(self._subscribers.get(session_id, ()))
        for queue in queues:
            queue.put_nowait(copy.deepcopy(snapshot))


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_dt(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


class SessionStore:
    """Firestore-backed persistence and lifecycle transitions for receipt sessions."""

    def __init__(
        self,
        collection_ref: Any,
        ttl_seconds: int = 7200,
        stale_processing_seconds: float = 75.0,
        clock: Callable[[], datetime] = _utc_now,
        transaction_runner: Callable[[Callable[[Any], Any]], Any] | None = None,
    ) -> None:
        self.collection_ref = collection_ref
        self.ttl_seconds = ttl_seconds
        self.stale_processing_seconds = stale_processing_seconds
        self.clock = clock
        self.transaction_runner = transaction_runner
        self._cache_lock = threading.RLock()
        self._cache: dict[str, dict] = {}
        self._pending_persist: dict[str, dict] = {}
        self._flush_locks: dict[str, threading.Lock] = {}

    @staticmethod
    def _should_cache(doc: dict, *, defer_persist: bool = False) -> bool:
        return defer_persist or doc.get("mode") == "quick_web"

    def _update_cache_if_tracked(self, session_id: str, doc: dict) -> None:
        with self._cache_lock:
            if session_id in self._cache or self._should_cache(doc):
                self._cache[session_id] = copy.deepcopy(doc)

    @staticmethod
    def _validate_session_id(session_id: str, *, for_create: bool = False) -> None:
        if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
            if for_create:
                raise ValueError(f"Invalid session_id: {session_id!r}.")
            raise SessionNotFoundError(f"Session '{session_id}' not found.")

    def _run_transaction(self, fn: Callable[[Any], Any]) -> Any:
        if self.transaction_runner is not None:
            return self.transaction_runner(fn)

        client = getattr(self.collection_ref, "_client", None)
        if client is None:
            raise RuntimeError(
                "Collection reference has no Firestore client and no transaction_runner was provided."
            )

        transaction = client.transaction()
        if isinstance(transaction, firestore.Transaction):

            @firestore.transactional
            def _run_firestore_txn(txn: firestore.Transaction) -> Any:
                return fn(txn)

            return _run_firestore_txn(transaction)

        if hasattr(transaction, "__enter__"):
            with transaction as txn:
                return fn(txn)
        return fn(transaction)

    def _now(self) -> datetime:
        return _normalize_dt(self.clock())

    def _is_expired(self, now: datetime, expires_at: datetime | None) -> bool:
        if expires_at is None:
            return False
        return _normalize_dt(now) >= _normalize_dt(expires_at)

    def _is_stale_processing(self, now: datetime, created_at: datetime | None) -> bool:
        if created_at is None:
            return False
        elapsed = (_normalize_dt(now) - _normalize_dt(created_at)).total_seconds()
        return elapsed > self.stale_processing_seconds

    def _recover_stale_processing_txn(
        self, doc_ref: Any, now: datetime | None = None
    ) -> tuple[dict | None, bool]:
        def _recover_in_txn(transaction: Any) -> tuple[dict | None, bool]:
            snapshot = doc_ref.get(transaction=transaction)
            if not snapshot.exists:
                return None, False

            doc = snapshot.to_dict()
            check_now = now if now is not None else self._now()
            if (
                doc.get("status") == "PROCESSING"
                and not self._is_expired(check_now, doc.get("expiresAt"))
                and self._is_stale_processing(check_now, doc.get("createdAt"))
            ):
                updates = {
                    "status": "ERROR",
                    "error": STALE_PROCESSING_ERROR_MESSAGE,
                }
                transaction.update(doc_ref, updates)
                updated = copy.deepcopy(doc)
                updated.update(updates)
                return updated, True
            return doc, False

        return self._run_transaction(_recover_in_txn)

    def create_session(
        self,
        session_id: str,
        discord_info: dict,
        image_url: str | None = None,
        users: list[str] | None = None,
        default_payer: str | None = None,
        title_hint: str = "",
        guild_id: str | None = None,
        default_ledger_id: str | None = None,
        scopes: list[dict] | None = None,
        status: str = "PROCESSING",
        mode: str = "receipt",
        defer_persist: bool = False,
    ) -> dict:
        self._validate_session_id(session_id, for_create=True)
        now = self._now()
        expires_at = now + timedelta(seconds=self.ttl_seconds)
        doc: dict[str, Any] = {
            "sessionId": session_id,
            "mode": mode,
            "status": status,
            "createdAt": now,
            "expiresAt": expires_at,
            "discordInfo": copy.deepcopy(discord_info),
            "imageUrl": image_url,
            "users": list(users or ()),
            "defaultPayer": default_payer,
            "titleHint": title_hint,
            "payload": None,
            "llmMeta": None,
            "error": None,
            "submittedAt": None,
            "submittedResult": None,
        }
        if guild_id is not None:
            doc["guildId"] = str(guild_id)
        if default_ledger_id is not None:
            doc["defaultLedgerId"] = str(default_ledger_id)
        if scopes is not None:
            doc["scopes"] = copy.deepcopy(scopes)

        if defer_persist:
            with self._cache_lock:
                self._cache[session_id] = copy.deepcopy(doc)
                self._pending_persist[session_id] = copy.deepcopy(doc)
        else:
            self.collection_ref.document(session_id).set(doc)
            if self._should_cache(doc):
                with self._cache_lock:
                    self._cache[session_id] = copy.deepcopy(doc)
        return copy.deepcopy(doc)

    def get_cached_session(self, session_id: str) -> dict | None:
        """Fast non-blocking cache hit; raises SessionExpiredError if expired, None on miss."""
        self._validate_session_id(session_id)
        with self._cache_lock:
            cached = self._cache.get(session_id)
            if cached is None:
                return None
            if self._is_expired(self._now(), cached.get("expiresAt")):
                self._cache.pop(session_id, None)
                self._pending_persist.pop(session_id, None)
                raise SessionExpiredError(f"Session '{session_id}' has expired.")
            return copy.deepcopy(cached)

    def flush_deferred_session(self, session_id: str) -> bool:
        """Persist a pending deferred session to Firestore without overwriting claimed/submitted state."""
        self._validate_session_id(session_id)
        with self._cache_lock:
            if session_id not in self._pending_persist:
                return False
            flush_lock = self._flush_locks.setdefault(session_id, threading.Lock())

        with flush_lock:
            with self._cache_lock:
                doc = self._pending_persist.get(session_id)
                if doc is None:
                    return False
                cached = self._cache.get(session_id)
                if cached is not None and cached.get("status") in (
                    "SUBMITTING",
                    "SUBMITTED",
                ):
                    self._pending_persist.pop(session_id, None)
                    return False
                if self._is_expired(self._now(), doc.get("expiresAt")):
                    self._pending_persist.pop(session_id, None)
                    self._cache.pop(session_id, None)
                    return False
                doc_to_write = copy.deepcopy(doc)

            self.collection_ref.document(session_id).set(doc_to_write)
            with self._cache_lock:
                self._pending_persist.pop(session_id, None)
            return True

    def get_session(self, session_id: str) -> dict:
        self._validate_session_id(session_id)
        cached = self.get_cached_session(session_id)
        if cached is not None:
            now = self._now()
            if not (
                cached.get("status") == "PROCESSING"
                and self._is_stale_processing(now, cached.get("createdAt"))
            ):
                return cached
            self.flush_deferred_session(session_id)

        doc_ref = self.collection_ref.document(session_id)
        snapshot = doc_ref.get()
        if not snapshot.exists:
            raise SessionNotFoundError(f"Session '{session_id}' not found.")

        doc = snapshot.to_dict()
        now = self._now()
        if self._is_expired(now, doc.get("expiresAt")):
            with self._cache_lock:
                self._cache.pop(session_id, None)
                self._pending_persist.pop(session_id, None)
            raise SessionExpiredError(f"Session '{session_id}' has expired.")

        if doc.get("status") == "PROCESSING" and self._is_stale_processing(
            now, doc.get("createdAt")
        ):
            recovered_doc, _ = self._recover_stale_processing_txn(doc_ref)
            if recovered_doc is None:
                raise SessionNotFoundError(f"Session '{session_id}' not found.")
            if self._is_expired(self._now(), recovered_doc.get("expiresAt")):
                with self._cache_lock:
                    self._cache.pop(session_id, None)
                    self._pending_persist.pop(session_id, None)
                raise SessionExpiredError(f"Session '{session_id}' has expired.")
            doc = recovered_doc

        if self._should_cache(doc):
            with self._cache_lock:
                existing = self._cache.get(session_id)
                if existing is not None:
                    existing_status = existing.get("status")
                    doc_status = doc.get("status")
                    if (
                        existing_status in ("SUBMITTING", "SUBMITTED")
                        and doc_status not in ("SUBMITTING", "SUBMITTED")
                    ) or (
                        existing_status == "SUBMITTED"
                        and doc_status == "SUBMITTING"
                    ):
                        return copy.deepcopy(existing)
                self._cache[session_id] = copy.deepcopy(doc)

        return doc

    def mark_ready(self, session_id: str, payload: dict, llm_meta: dict) -> dict:
        self._validate_session_id(session_id)
        self.flush_deferred_session(session_id)
        doc_ref = self.collection_ref.document(session_id)

        def _mark_ready_in_txn(transaction: Any) -> dict:
            snapshot = doc_ref.get(transaction=transaction)
            if not snapshot.exists:
                raise SessionNotFoundError(f"Session '{session_id}' not found.")

            doc = snapshot.to_dict()
            if doc.get("status") in ("SUBMITTING", "SUBMITTED"):
                return doc

            updates = {
                "status": "READY",
                "payload": copy.deepcopy(payload),
                "llmMeta": copy.deepcopy(llm_meta),
                "error": None,
            }
            transaction.update(doc_ref, updates)
            updated = copy.deepcopy(doc)
            updated.update(updates)
            return updated

        updated = self._run_transaction(_mark_ready_in_txn)
        self._update_cache_if_tracked(session_id, updated)
        return updated

    def mark_error(
        self,
        session_id: str,
        error_message: str,
        llm_meta: dict | None = None,
    ) -> dict:
        self._validate_session_id(session_id)
        self.flush_deferred_session(session_id)
        doc_ref = self.collection_ref.document(session_id)

        def _mark_error_in_txn(transaction: Any) -> dict:
            snapshot = doc_ref.get(transaction=transaction)
            if not snapshot.exists:
                raise SessionNotFoundError(f"Session '{session_id}' not found.")

            doc = snapshot.to_dict()
            if doc.get("status") in ("SUBMITTING", "SUBMITTED"):
                return doc

            updates: dict[str, Any] = {
                "status": "ERROR",
                "error": error_message,
            }
            if llm_meta is not None:
                updates["llmMeta"] = copy.deepcopy(llm_meta)
            transaction.update(doc_ref, updates)
            updated = copy.deepcopy(doc)
            updated.update(updates)
            return updated

        updated = self._run_transaction(_mark_error_in_txn)
        self._update_cache_if_tracked(session_id, updated)
        return updated

    def claim_for_submit(self, session_id: str) -> tuple[dict, str]:
        self._validate_session_id(session_id)
        with self._cache_lock:
            cached = self._cache.get(session_id)
            if cached is not None and self._is_expired(
                self._now(), cached.get("expiresAt")
            ):
                self._cache.pop(session_id, None)
                self._pending_persist.pop(session_id, None)
                raise SessionExpiredError(f"Session '{session_id}' has expired.")

        self.flush_deferred_session(session_id)
        doc_ref = self.collection_ref.document(session_id)

        def _claim_in_txn(transaction: Any) -> tuple[dict, str]:
            snapshot = doc_ref.get(transaction=transaction)
            if not snapshot.exists:
                raise SessionNotFoundError(f"Session '{session_id}' not found.")

            doc = snapshot.to_dict()
            now = self._now()
            if self._is_expired(now, doc.get("expiresAt")):
                raise SessionExpiredError(f"Session '{session_id}' has expired.")

            prev_status = doc.get("status")
            if prev_status in ("SUBMITTING", "SUBMITTED"):
                raise SessionConflictError(
                    "Session has already been submitted or is currently being submitted."
                )
            if prev_status == "PROCESSING":
                raise SessionConflictError(
                    "Still parsing receipt; wait or retry shortly."
                )
            if prev_status not in ("READY", "ERROR"):
                raise SessionConflictError(
                    f"Session cannot be submitted from status '{prev_status}'."
                )

            transaction.update(doc_ref, {"status": "SUBMITTING"})
            updated = copy.deepcopy(doc)
            updated["status"] = "SUBMITTING"
            return updated, prev_status

        try:
            updated, prev_status = self._run_transaction(_claim_in_txn)
        except SessionExpiredError:
            with self._cache_lock:
                self._cache.pop(session_id, None)
                self._pending_persist.pop(session_id, None)
            raise

        self._update_cache_if_tracked(session_id, updated)
        return updated, prev_status

    def revert_submit_claim(self, session_id: str, prev_status: str) -> None:
        self._validate_session_id(session_id)
        doc_ref = self.collection_ref.document(session_id)

        def _revert_in_txn(transaction: Any) -> dict | None:
            snapshot = doc_ref.get(transaction=transaction)
            if not snapshot.exists:
                return None
            doc = snapshot.to_dict()
            if doc.get("status") == "SUBMITTING":
                transaction.update(doc_ref, {"status": prev_status})
                reverted = copy.deepcopy(doc)
                reverted["status"] = prev_status
                return reverted
            return None

        reverted = self._run_transaction(_revert_in_txn)
        if reverted is not None:
            self._update_cache_if_tracked(session_id, reverted)

    def mark_submitted(
        self,
        session_id: str,
        submitted_result: dict,
        warning: str | None = None,
    ) -> dict:
        self._validate_session_id(session_id)
        self.flush_deferred_session(session_id)
        doc_ref = self.collection_ref.document(session_id)
        snapshot = doc_ref.get()
        if not snapshot.exists:
            raise SessionNotFoundError(f"Session '{session_id}' not found.")

        doc = snapshot.to_dict()
        now = self._now()
        updates: dict[str, Any] = {
            "status": "SUBMITTED",
            "submittedAt": now,
            "submittedResult": copy.deepcopy(submitted_result),
        }
        if warning is not None:
            updates["warning"] = warning
        doc_ref.update(updates)
        doc.update(updates)
        with self._cache_lock:
            self._pending_persist.pop(session_id, None)
        self._update_cache_if_tracked(session_id, doc)
        return doc

    def cleanup_expired_and_stale(self) -> tuple[int, int]:
        now = self._now()
        expired_cutoff = now - timedelta(seconds=self.ttl_seconds)

        deleted_count = 0
        deleted_ids: set[str] = set()
        expired_query = self.collection_ref.where(
            filter=FieldFilter("createdAt", "<", expired_cutoff)
        )
        for doc_snap in expired_query.stream():
            doc_snap.reference.delete()
            deleted_ids.add(doc_snap.id)
            deleted_count += 1

        recovered_count = 0
        processing_query = self.collection_ref.where(
            filter=FieldFilter("status", "==", "PROCESSING")
        )
        for doc_snap in processing_query.stream():
            if doc_snap.id in deleted_ids:
                continue
            data = doc_snap.to_dict()
            created_at = data.get("createdAt")
            if created_at is not None and _normalize_dt(created_at) < expired_cutoff:
                continue
            if self._is_stale_processing(now, created_at):
                recovered_doc, recovered = self._recover_stale_processing_txn(
                    doc_snap.reference, now=now
                )
                if recovered:
                    recovered_count += 1
                    if recovered_doc is not None:
                        self._update_cache_if_tracked(doc_snap.id, recovered_doc)

        with self._cache_lock:
            for sid, doc in list(self._cache.items()):
                if sid in deleted_ids or self._is_expired(now, doc.get("expiresAt")):
                    self._cache.pop(sid, None)
                    self._pending_persist.pop(sid, None)
            for sid, doc in list(self._pending_persist.items()):
                if sid in deleted_ids or self._is_expired(now, doc.get("expiresAt")):
                    self._pending_persist.pop(sid, None)
                    self._cache.pop(sid, None)
            for sid, lock in list(self._flush_locks.items()):
                if (
                    sid not in self._cache
                    and sid not in self._pending_persist
                    and not lock.locked()
                ):
                    self._flush_locks.pop(sid, None)

        return deleted_count, recovered_count
