import asyncio
from collections.abc import Callable
import copy
from datetime import datetime, timedelta, timezone
import re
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
        image_url: str,
        users: list[str],
        default_payer: str | None,
        title_hint: str,
        guild_id: str | None = None,
        default_ledger_id: str | None = None,
        scopes: list[dict] | None = None,
    ) -> dict:
        self._validate_session_id(session_id, for_create=True)
        now = self._now()
        expires_at = now + timedelta(seconds=self.ttl_seconds)
        doc: dict[str, Any] = {
            "sessionId": session_id,
            "status": "PROCESSING",
            "createdAt": now,
            "expiresAt": expires_at,
            "discordInfo": copy.deepcopy(discord_info),
            "imageUrl": image_url,
            "users": list(users),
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
        self.collection_ref.document(session_id).set(doc)
        return copy.deepcopy(doc)

    def get_session(self, session_id: str) -> dict:
        self._validate_session_id(session_id)
        doc_ref = self.collection_ref.document(session_id)
        snapshot = doc_ref.get()
        if not snapshot.exists:
            raise SessionNotFoundError(f"Session '{session_id}' not found.")

        doc = snapshot.to_dict()
        now = self._now()
        if self._is_expired(now, doc.get("expiresAt")):
            raise SessionExpiredError(f"Session '{session_id}' has expired.")

        if doc.get("status") == "PROCESSING" and self._is_stale_processing(
            now, doc.get("createdAt")
        ):
            recovered_doc, _ = self._recover_stale_processing_txn(doc_ref)
            if recovered_doc is None:
                raise SessionNotFoundError(f"Session '{session_id}' not found.")
            if self._is_expired(self._now(), recovered_doc.get("expiresAt")):
                raise SessionExpiredError(f"Session '{session_id}' has expired.")
            return recovered_doc

        return doc

    def mark_ready(self, session_id: str, payload: dict, llm_meta: dict) -> dict:
        self._validate_session_id(session_id)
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

        return self._run_transaction(_mark_ready_in_txn)

    def mark_error(
        self,
        session_id: str,
        error_message: str,
        llm_meta: dict | None = None,
    ) -> dict:
        self._validate_session_id(session_id)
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

        return self._run_transaction(_mark_error_in_txn)

    def claim_for_submit(self, session_id: str) -> tuple[dict, str]:
        self._validate_session_id(session_id)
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

        return self._run_transaction(_claim_in_txn)

    def revert_submit_claim(self, session_id: str, prev_status: str) -> None:
        self._validate_session_id(session_id)
        doc_ref = self.collection_ref.document(session_id)

        def _revert_in_txn(transaction: Any) -> None:
            snapshot = doc_ref.get(transaction=transaction)
            if not snapshot.exists:
                return
            if snapshot.to_dict().get("status") == "SUBMITTING":
                transaction.update(doc_ref, {"status": prev_status})

        self._run_transaction(_revert_in_txn)

    def mark_submitted(
        self,
        session_id: str,
        submitted_result: dict,
        warning: str | None = None,
    ) -> dict:
        self._validate_session_id(session_id)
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
                _, recovered = self._recover_stale_processing_txn(
                    doc_snap.reference, now=now
                )
                if recovered:
                    recovered_count += 1

        return deleted_count, recovered_count
