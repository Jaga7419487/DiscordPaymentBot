import asyncio
import copy
import sys
from datetime import datetime, timedelta, timezone

import pytest

from session_store import (
    STALE_PROCESSING_ERROR_MESSAGE,
    SessionConflictError,
    SessionError,
    SessionEventBus,
    SessionExpiredError,
    SessionNotFoundError,
    SessionStore,
)


class FakeDocumentSnapshot:
    def __init__(self, doc_ref, data):
        self.reference = doc_ref
        self.id = doc_ref.id
        self._data = copy.deepcopy(data) if data is not None else None

    @property
    def exists(self) -> bool:
        return self._data is not None

    def to_dict(self):
        return copy.deepcopy(self._data) if self._data is not None else None


class FakeDocumentReference:
    def __init__(self, collection, doc_id: str):
        self._collection = collection
        self.id = doc_id

    def set(self, data: dict) -> None:
        self._collection._docs[self.id] = copy.deepcopy(data)

    def get(self, transaction=None) -> FakeDocumentSnapshot:
        return FakeDocumentSnapshot(self, self._collection._docs.get(self.id))

    def update(self, data: dict) -> None:
        if self.id not in self._collection._docs:
            raise KeyError(f"Document {self.id} does not exist")
        self._collection._docs[self.id].update(copy.deepcopy(data))

    def delete(self) -> None:
        self._collection._docs.pop(self.id, None)


class FakeTransaction:
    def update(self, doc_ref: FakeDocumentReference, data: dict) -> None:
        doc_ref.update(data)


class FakeFirestoreClient:
    def transaction(self) -> FakeTransaction:
        return FakeTransaction()


class FakeQuery:
    def __init__(self, collection, filters):
        self._collection = collection
        self._filters = filters

    def where(self, *args, filter=None):
        if filter is not None:
            new_filter = (filter.field_path, filter.op_string, filter.value)
        else:
            new_filter = args
        return FakeQuery(self._collection, [*self._filters, new_filter])

    def stream(self):
        results = []
        for doc_id, data in list(self._collection._docs.items()):
            if self._matches(data):
                ref = FakeDocumentReference(self._collection, doc_id)
                results.append(FakeDocumentSnapshot(ref, data))
        return results

    def _matches(self, data: dict) -> bool:
        for field, op, value in self._filters:
            if field not in data:
                return False
            actual = data[field]
            if op == "==" and not (actual == value):
                return False
            if op == "<" and not (actual < value):
                return False
            if op == "<=" and not (actual <= value):
                return False
            if op == ">" and not (actual > value):
                return False
            if op == ">=" and not (actual >= value):
                return False
        return True


class FakeCollectionReference:
    def __init__(self):
        self._docs: dict[str, dict] = {}
        self._client = FakeFirestoreClient()

    def document(self, doc_id: str) -> FakeDocumentReference:
        return FakeDocumentReference(self, doc_id)

    def where(self, *args, filter=None) -> FakeQuery:
        return FakeQuery(self, []).where(*args, filter=filter)


class MutableClock:
    def __init__(self, start: datetime):
        self.current = start

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _make_store(start: datetime | None = None, *, use_runner: bool = True):
    base = start or datetime(2026, 12, 25, 14, 0, 0, tzinfo=timezone.utc)
    clock = MutableClock(base)
    collection = FakeCollectionReference()
    runner = (lambda fn: fn(FakeTransaction())) if use_runner else None
    store = SessionStore(
        collection,
        ttl_seconds=7200,
        stale_processing_seconds=75.0,
        clock=clock,
        transaction_runner=runner,
    )
    return store, collection, clock


def _create_sample(store: SessionStore, session_id: str = "sess-1") -> dict:
    return store.create_session(
        session_id=session_id,
        discord_info={
            "userId": "635760265975169044",
            "userName": "jaga",
            "channelId": "878318098896281650",
            "messageId": "1455212140129685574",
        },
        image_url="https://cdn.discordapp.com/attachments/receipt.jpg",
        users=["jaga", "larry", "741"],
        default_payer="jaga",
        title_hint="Ichiran Ramen",
    )


def test_create_session_sets_expected_schema_and_ttl():
    store, collection, clock = _make_store()
    doc = _create_sample(store)

    assert doc["sessionId"] == "sess-1"
    assert doc["status"] == "PROCESSING"
    assert doc["createdAt"] == clock.current
    assert doc["expiresAt"] == clock.current + timedelta(hours=2)
    assert doc["discordInfo"]["userName"] == "jaga"
    assert doc["imageUrl"] == "https://cdn.discordapp.com/attachments/receipt.jpg"
    assert doc["users"] == ["jaga", "larry", "741"]
    assert doc["defaultPayer"] == "jaga"
    assert doc["titleHint"] == "Ichiran Ramen"
    assert doc["payload"] is None
    assert doc["llmMeta"] is None
    assert doc["error"] is None
    assert doc["submittedAt"] is None
    assert doc["submittedResult"] is None
    assert "guildId" not in doc
    assert "defaultLedgerId" not in doc
    assert "scopes" not in doc
    assert "sess-1" in collection._docs


def test_create_session_persists_optional_guild_and_scopes():
    store, collection, _ = _make_store()
    scopes = [
        {
            "ledgerId": "main",
            "name": "server",
            "isMain": True,
            "baseCurrency": "HKD",
            "users": ["jaga", "larry", "741"],
            "defaultPayer": "jaga",
        },
        {
            "ledgerId": "grp-japan",
            "name": "japan",
            "isMain": False,
            "baseCurrency": "JPY",
            "users": ["jaga", "larry"],
            "defaultPayer": "jaga",
        },
    ]
    doc = store.create_session(
        session_id="sess-scoped",
        discord_info={
            "userId": "635760265975169044",
            "userName": "jaga",
            "channelId": "878318098896281650",
            "messageId": "1455212140129685574",
        },
        image_url="https://cdn.discordapp.com/attachments/receipt.jpg",
        users=["jaga", "larry"],
        default_payer="jaga",
        title_hint="Ichiran",
        guild_id="999888777",
        default_ledger_id="grp-japan",
        scopes=scopes,
    )

    # Mutate input to verify deep copy
    scopes[1]["users"].append("intruder")

    assert doc["guildId"] == "999888777"
    assert doc["defaultLedgerId"] == "grp-japan"
    assert len(doc["scopes"]) == 2
    assert doc["scopes"][1]["ledgerId"] == "grp-japan"
    assert doc["scopes"][1]["baseCurrency"] == "JPY"
    assert doc["scopes"][1]["users"] == ["jaga", "larry"]

    stored = collection._docs["sess-scoped"]
    assert stored["guildId"] == "999888777"
    assert stored["defaultLedgerId"] == "grp-japan"
    assert stored["scopes"][1]["users"] == ["jaga", "larry"]



def test_get_session_missing_and_expired():
    store, _, clock = _make_store()

    with pytest.raises(SessionNotFoundError):
        store.get_session("does-not-exist")
    assert issubclass(SessionNotFoundError, SessionError)

    _create_sample(store)
    doc = store.get_session("sess-1")
    assert doc["status"] == "PROCESSING"

    # Exactly at expiresAt -> expired
    clock.advance(hours=2)
    with pytest.raises(SessionExpiredError):
        store.get_session("sess-1")

    # After expiresAt -> expired
    clock.advance(seconds=10)
    with pytest.raises(SessionExpiredError):
        store.get_session("sess-1")


def test_get_session_recovers_stale_processing_to_error():
    store, collection, clock = _make_store()
    _create_sample(store)

    # Exactly at stale_processing_seconds -> still PROCESSING
    clock.advance(seconds=75)
    assert store.get_session("sess-1")["status"] == "PROCESSING"

    # Older than stale_processing_seconds -> transitions to ERROR
    clock.advance(seconds=1)
    recovered = store.get_session("sess-1")
    assert recovered["status"] == "ERROR"
    assert recovered["error"] == STALE_PROCESSING_ERROR_MESSAGE
    assert "timed out or was interrupted" in recovered["error"].lower()
    assert collection._docs["sess-1"]["status"] == "ERROR"
    assert collection._docs["sess-1"]["error"] == STALE_PROCESSING_ERROR_MESSAGE


def test_mark_ready_and_mark_error_and_claim_lifecycle():
    store, _, _ = _make_store()
    _create_sample(store, "sess-ready")
    _create_sample(store, "sess-err")
    _create_sample(store, "sess-proc")

    ready_doc = store.mark_ready(
        "sess-ready",
        payload={"title": "Ramen", "currency": "HKD", "serviceChargeDetected": True, "items": []},
        llm_meta={"provider": "gemini", "model": "gemini-3.5-flash-lite", "latencyMs": 1200},
    )
    assert ready_doc["status"] == "READY"
    assert ready_doc["error"] is None
    assert ready_doc["payload"]["title"] == "Ramen"
    assert ready_doc["llmMeta"]["provider"] == "gemini"

    err_doc = store.mark_error("sess-err", "LLM timed out", llm_meta={"provider": "gemini"})
    assert err_doc["status"] == "ERROR"
    assert err_doc["error"] == "LLM timed out"
    assert err_doc["llmMeta"] == {"provider": "gemini"}

    # Claim from READY succeeds once
    claimed_ready, prev_ready = store.claim_for_submit("sess-ready")
    assert prev_ready == "READY"
    assert claimed_ready["status"] == "SUBMITTING"

    # Second claim while SUBMITTING raises SessionConflictError
    with pytest.raises(SessionConflictError):
        store.claim_for_submit("sess-ready")

    # Mark submitted -> subsequent claim raises SessionConflictError
    submitted = store.mark_submitted(
        "sess-ready",
        submitted_result={"payer": "jaga", "records": [{"debtor": "larry", "amount": 50.0}]},
        warning="Discord reply failed",
    )
    assert submitted["status"] == "SUBMITTED"
    assert submitted["submittedAt"] is not None
    assert submitted["submittedResult"]["payer"] == "jaga"
    assert submitted["warning"] == "Discord reply failed"

    with pytest.raises(SessionConflictError):
        store.claim_for_submit("sess-ready")

    # Claim from ERROR succeeds once (manual entry fallback)
    claimed_err, prev_err = store.claim_for_submit("sess-err")
    assert prev_err == "ERROR"
    assert claimed_err["status"] == "SUBMITTING"

    # Claim from PROCESSING raises SessionConflictError
    with pytest.raises(SessionConflictError):
        store.claim_for_submit("sess-proc")


def test_claim_for_submit_missing_expired_and_client_transaction_fallback():
    store, _, clock = _make_store(use_runner=False)

    with pytest.raises(SessionNotFoundError):
        store.claim_for_submit("missing")

    _create_sample(store, "sess-1")
    store.mark_ready("sess-1", payload={"title": "T", "items": []}, llm_meta={})

    claimed, prev = store.claim_for_submit("sess-1")
    assert prev == "READY"
    assert claimed["status"] == "SUBMITTING"

    _create_sample(store, "sess-expired")
    store.mark_ready("sess-expired", payload={"title": "T", "items": []}, llm_meta={})
    clock.advance(hours=2, seconds=1)
    with pytest.raises(SessionExpiredError):
        store.claim_for_submit("sess-expired")


def test_revert_submit_claim_restores_previous_status_and_ignores_submitted():
    store, _, _ = _make_store()
    _create_sample(store, "sess-r")
    _create_sample(store, "sess-e")

    store.mark_ready("sess-r", payload={"title": "A", "items": []}, llm_meta={})
    _, prev_r = store.claim_for_submit("sess-r")
    assert prev_r == "READY"
    store.revert_submit_claim("sess-r", prev_r)
    assert store.get_session("sess-r")["status"] == "READY"

    # Can claim again after revert
    _, prev_r2 = store.claim_for_submit("sess-r")
    assert prev_r2 == "READY"
    store.mark_submitted("sess-r", submitted_result={"records": []})
    # Reverting after SUBMITTED must NOT overwrite SUBMITTED
    store.revert_submit_claim("sess-r", "READY")
    assert store.get_session("sess-r")["status"] == "SUBMITTED"

    store.mark_error("sess-e", "oops")
    _, prev_e = store.claim_for_submit("sess-e")
    assert prev_e == "ERROR"
    store.revert_submit_claim("sess-e", prev_e)
    assert store.get_session("sess-e")["status"] == "ERROR"


def test_cleanup_expired_and_stale():
    store, collection, clock = _make_store()

    # T = 0: two sessions that will expire after 2h
    _create_sample(store, "expired-ready")
    store.mark_ready("expired-ready", payload={"title": "Old", "items": []}, llm_meta={})
    _create_sample(store, "expired-proc")

    # T = 1h50m: stale PROCESSING within 2h window (will be > 75s old at T=2h01m)
    clock.advance(hours=1, minutes=50)
    _create_sample(store, "stale-proc")
    _create_sample(store, "active-ready")
    store.mark_ready("active-ready", payload={"title": "Fresh", "items": []}, llm_meta={})

    # T = 2h00m30s: fresh PROCESSING (only 30s old at T=2h01m)
    clock.advance(minutes=10, seconds=30)
    _create_sample(store, "fresh-proc")

    # T = 2h01m00s: run cleanup
    clock.advance(seconds=30)
    deleted, recovered = store.cleanup_expired_and_stale()

    assert deleted == 2
    assert recovered == 1
    assert "expired-ready" not in collection._docs
    assert "expired-proc" not in collection._docs
    assert collection._docs["stale-proc"]["status"] == "ERROR"
    assert collection._docs["stale-proc"]["error"] == STALE_PROCESSING_ERROR_MESSAGE
    assert collection._docs["fresh-proc"]["status"] == "PROCESSING"
    assert collection._docs["active-ready"]["status"] == "READY"


def test_session_event_bus_publish_subscribe_unsubscribe():
    async def _run():
        bus = SessionEventBus()
        q1 = bus.subscribe("sess-1")
        q2 = bus.subscribe("sess-1")
        q_other = bus.subscribe("sess-2")

        snapshot = {"sessionId": "sess-1", "status": "READY"}
        bus.publish("sess-1", snapshot)

        assert await asyncio.wait_for(q1.get(), timeout=1.0) == snapshot
        assert await asyncio.wait_for(q2.get(), timeout=1.0) == snapshot
        assert q_other.empty()

        bus.unsubscribe("sess-1", q1)
        bus.publish("sess-1", {"sessionId": "sess-1", "status": "SUBMITTED"})
        assert q1.empty()
        assert (await asyncio.wait_for(q2.get(), timeout=1.0))["status"] == "SUBMITTED"

        # Unsubscribe remaining and verify idempotent cleanup
        bus.unsubscribe("sess-1", q2)
        bus.unsubscribe("sess-1", q2)
        bus.unsubscribe("unknown", q1)
        assert "sess-1" not in bus._subscribers

    asyncio.run(_run())


def test_mark_ready_and_mark_error_transactional_guards_and_missing():
    txn_calls = 0

    def counting_runner(fn):
        nonlocal txn_calls
        txn_calls += 1
        return fn(FakeTransaction())

    base = datetime(2026, 12, 25, 14, 0, 0, tzinfo=timezone.utc)
    clock = MutableClock(base)
    collection = FakeCollectionReference()
    store = SessionStore(
        collection,
        ttl_seconds=7200,
        stale_processing_seconds=75.0,
        clock=clock,
        transaction_runner=counting_runner,
    )

    with pytest.raises(SessionNotFoundError):
        store.mark_ready("missing-sess", payload={"title": "X", "items": []}, llm_meta={})
    with pytest.raises(SessionNotFoundError):
        store.mark_error("missing-sess", "boom")

    # SUBMITTING must not be overwritten by mark_ready or mark_error
    _create_sample(store, "sess-submitting")
    store.mark_ready("sess-submitting", payload={"title": "Orig", "items": []}, llm_meta={"p": 1})
    store.claim_for_submit("sess-submitting")

    after_ready = store.mark_ready(
        "sess-submitting",
        payload={"title": "Overwrite", "items": []},
        llm_meta={"p": 2},
    )
    assert after_ready["status"] == "SUBMITTING"
    assert after_ready["payload"]["title"] == "Orig"
    assert collection._docs["sess-submitting"]["status"] == "SUBMITTING"
    assert collection._docs["sess-submitting"]["payload"]["title"] == "Orig"

    after_err = store.mark_error("sess-submitting", "late timeout")
    assert after_err["status"] == "SUBMITTING"
    assert after_err["error"] is None
    assert collection._docs["sess-submitting"]["status"] == "SUBMITTING"
    assert collection._docs["sess-submitting"]["error"] is None

    # SUBMITTED must not be overwritten by mark_ready or mark_error
    store.mark_submitted("sess-submitting", submitted_result={"records": []})

    after_ready_sub = store.mark_ready(
        "sess-submitting",
        payload={"title": "Overwrite2", "items": []},
        llm_meta={"p": 3},
    )
    assert after_ready_sub["status"] == "SUBMITTED"
    assert after_ready_sub["payload"]["title"] == "Orig"
    assert collection._docs["sess-submitting"]["status"] == "SUBMITTED"

    after_err_sub = store.mark_error("sess-submitting", "very late error")
    assert after_err_sub["status"] == "SUBMITTED"
    assert after_err_sub["error"] is None
    assert collection._docs["sess-submitting"]["status"] == "SUBMITTED"

    # All transactional methods used _run_transaction
    assert txn_calls >= 8


@pytest.mark.parametrize("concurrent_status", ["READY", "SUBMITTED"])
def test_stale_recovery_does_not_overwrite_ready_or_submitted(concurrent_status):
    base = datetime(2026, 12, 25, 14, 0, 0, tzinfo=timezone.utc)
    clock = MutableClock(base)
    collection = FakeCollectionReference()

    # Track whether a concurrent transition should fire right before the stale-recovery txn reads
    mutate_on_txn = {"enabled": False, "target_id": None}

    def racing_runner(fn):
        if mutate_on_txn["enabled"] and mutate_on_txn["target_id"] in collection._docs:
            collection._docs[mutate_on_txn["target_id"]]["status"] = concurrent_status
            if concurrent_status == "READY":
                collection._docs[mutate_on_txn["target_id"]]["payload"] = {"title": "Saved", "items": []}
            else:
                collection._docs[mutate_on_txn["target_id"]]["submittedResult"] = {"records": []}
            mutate_on_txn["enabled"] = False
        return fn(FakeTransaction())

    store = SessionStore(
        collection,
        ttl_seconds=7200,
        stale_processing_seconds=75.0,
        clock=clock,
        transaction_runner=racing_runner,
    )

    # Case 1: get_session race
    _create_sample(store, "sess-get-race")
    clock.advance(seconds=80)
    mutate_on_txn["enabled"] = True
    mutate_on_txn["target_id"] = "sess-get-race"

    doc = store.get_session("sess-get-race")
    assert doc["status"] == concurrent_status
    assert doc["error"] is None
    assert collection._docs["sess-get-race"]["status"] == concurrent_status
    assert collection._docs["sess-get-race"]["error"] is None

    # Case 2: cleanup_expired_and_stale race
    _create_sample(store, "sess-cleanup-race")
    clock.advance(seconds=80)
    mutate_on_txn["enabled"] = True
    mutate_on_txn["target_id"] = "sess-cleanup-race"

    deleted, recovered = store.cleanup_expired_and_stale()
    assert deleted == 0
    assert recovered == 0
    assert collection._docs["sess-cleanup-race"]["status"] == concurrent_status
    assert collection._docs["sess-cleanup-race"]["error"] is None


def test_revert_submit_claim_runs_in_transaction_and_ignores_non_submitting():
    txn_calls = 0

    def counting_runner(fn):
        nonlocal txn_calls
        txn_calls += 1
        return fn(FakeTransaction())

    base = datetime(2026, 12, 25, 14, 0, 0, tzinfo=timezone.utc)
    clock = MutableClock(base)
    collection = FakeCollectionReference()
    store = SessionStore(
        collection,
        ttl_seconds=7200,
        stale_processing_seconds=75.0,
        clock=clock,
        transaction_runner=counting_runner,
    )

    _create_sample(store, "sess-proc")
    store.revert_submit_claim("sess-proc", "ERROR")
    assert collection._docs["sess-proc"]["status"] == "PROCESSING"

    _create_sample(store, "sess-sub")
    store.mark_ready("sess-sub", payload={"title": "A", "items": []}, llm_meta={})
    store.claim_for_submit("sess-sub")
    store.mark_submitted("sess-sub", submitted_result={"records": []})

    before_calls = txn_calls
    store.revert_submit_claim("sess-sub", "READY")
    assert txn_calls == before_calls + 1
    assert collection._docs["sess-sub"]["status"] == "SUBMITTED"


@pytest.mark.parametrize(
    "bad_id",
    ["a/b", "a/b/c", "..", ".", "", "a" * 129, "has space", "sess.1"],
)
def test_invalid_session_id_rejected_across_store_methods(bad_id):
    store, collection, _ = _make_store()

    # Spy on collection.document to ensure Firestore path traversal is never attempted
    called_document_ids = []
    original_document = collection.document

    def spy_document(doc_id: str):
        called_document_ids.append(doc_id)
        return original_document(doc_id)

    collection.document = spy_document

    with pytest.raises(ValueError):
        _create_sample(store, bad_id)
    with pytest.raises(SessionNotFoundError):
        store.get_session(bad_id)
    with pytest.raises(SessionNotFoundError):
        store.get_cached_session(bad_id)
    with pytest.raises(SessionNotFoundError):
        store.flush_deferred_session(bad_id)
    with pytest.raises(SessionNotFoundError):
        store.claim_for_submit(bad_id)
    with pytest.raises(SessionNotFoundError):
        store.mark_ready(bad_id, payload={"title": "X", "items": []}, llm_meta={})
    with pytest.raises(SessionNotFoundError):
        store.mark_error(bad_id, "err")
    with pytest.raises(SessionNotFoundError):
        store.revert_submit_claim(bad_id, "READY")
    with pytest.raises(SessionNotFoundError):
        store.mark_submitted(bad_id, submitted_result={"records": []})

    assert called_document_ids == []


def test_session_store_does_not_import_firebase_manager():
    import os
    import subprocess
    from pathlib import Path

    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            'import sys, session_store; assert "firebase_manager" not in sys.modules',
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def _create_quick_web_sample(
    store: SessionStore,
    session_id: str = "qw-1",
    *,
    defer_persist: bool = True,
) -> dict:
    return store.create_session(
        session_id=session_id,
        discord_info={
            "userId": "635760265975169044",
            "userName": "jaga",
            "channelId": "878318098896281650",
            "messageId": "1455212140129685574",
        },
        image_url=None,
        users=["jaga", "larry", "741"],
        default_payer="jaga",
        title_hint="",
        guild_id="999888777",
        default_ledger_id="main",
        scopes=[
            {
                "ledgerId": "main",
                "name": "server",
                "isMain": True,
                "baseCurrency": "HKD",
                "users": ["jaga", "larry", "741"],
                "defaultPayer": "jaga",
            }
        ],
        status="READY",
        mode="quick_web",
        defer_persist=defer_persist,
    )


def test_create_quick_web_session_deferred_persist_zero_firestore_write_until_flush():
    store, collection, clock = _make_store()
    doc = _create_quick_web_sample(store, "qw-defer", defer_persist=True)

    # Zero Firestore writes immediately
    assert collection._docs == {}
    assert doc["sessionId"] == "qw-defer"
    assert doc["status"] == "READY"
    assert doc["mode"] == "quick_web"
    assert doc["imageUrl"] is None
    assert doc["createdAt"] == clock.current
    assert doc["expiresAt"] == clock.current + timedelta(hours=2)

    # Cache hit via both get_cached_session and get_session without Firestore access
    cached = store.get_cached_session("qw-defer")
    assert cached is not None
    assert cached["status"] == "READY"
    assert cached["mode"] == "quick_web"

    fetched = store.get_session("qw-defer")
    assert fetched["status"] == "READY"
    assert fetched["mode"] == "quick_web"
    assert collection._docs == {}

    # Mutating returned copy must not pollute internal cache
    cached["status"] = "MUTATED"
    assert store.get_cached_session("qw-defer")["status"] == "READY"

    # Flush persists doc to Firestore once; second flush is a no-op returning False
    assert store.flush_deferred_session("qw-defer") is True
    assert "qw-defer" in collection._docs
    assert collection._docs["qw-defer"]["status"] == "READY"
    assert collection._docs["qw-defer"]["mode"] == "quick_web"
    assert store.flush_deferred_session("qw-defer") is False


def test_claim_for_submit_before_flush_succeeds_and_blocks_late_flush():
    store, collection, _ = _make_store()
    _create_quick_web_sample(store, "qw-race", defer_persist=True)
    assert collection._docs == {}

    # Claim BEFORE background flush has run
    claimed, prev = store.claim_for_submit("qw-race")
    assert prev == "READY"
    assert claimed["status"] == "SUBMITTING"
    assert collection._docs["qw-race"]["status"] == "SUBMITTING"
    assert store.get_cached_session("qw-race")["status"] == "SUBMITTING"

    # Late flush must return False and NOT overwrite SUBMITTING
    assert store.flush_deferred_session("qw-race") is False
    assert collection._docs["qw-race"]["status"] == "SUBMITTING"
    assert store.get_cached_session("qw-race")["status"] == "SUBMITTING"

    # Second claim raises SessionConflictError
    with pytest.raises(SessionConflictError):
        store.claim_for_submit("qw-race")

    # Mark submitted -> late flush still returns False and does NOT overwrite SUBMITTED
    submitted = store.mark_submitted(
        "qw-race",
        submitted_result={"mode": "quick_web", "entries": []},
    )
    assert submitted["status"] == "SUBMITTED"
    assert store.flush_deferred_session("qw-race") is False
    assert collection._docs["qw-race"]["status"] == "SUBMITTED"
    assert store.get_cached_session("qw-race")["status"] == "SUBMITTED"

    with pytest.raises(SessionConflictError):
        store.claim_for_submit("qw-race")


def test_quick_web_cache_expiry_and_cleanup_eviction():
    store, collection, clock = _make_store()
    _create_quick_web_sample(store, "qw-exp-read", defer_persist=True)
    _create_quick_web_sample(store, "qw-exp-cleanup", defer_persist=True)
    _create_quick_web_sample(store, "qw-exp-flushed", defer_persist=False)

    # Advance past 2-hour TTL
    clock.advance(hours=2, seconds=1)

    # get_cached_session raises SessionExpiredError and evicts cache entry
    with pytest.raises(SessionExpiredError):
        store.get_cached_session("qw-exp-read")
    assert store.get_cached_session("qw-exp-read") is None

    # get_session also raises SessionExpiredError for cached expired entry (even flushed)
    with pytest.raises(SessionExpiredError):
        store.get_session("qw-exp-flushed")
    assert store.get_cached_session("qw-exp-flushed") is None

    # cleanup_expired_and_stale evicts expired cache & pending entries as well as Firestore doc
    deleted, recovered = store.cleanup_expired_and_stale()
    assert deleted == 1  # qw-exp-flushed was in Firestore
    assert recovered == 0
    assert "qw-exp-flushed" not in collection._docs
    assert store.get_cached_session("qw-exp-cleanup") is None
    assert store.flush_deferred_session("qw-exp-cleanup") is False


def test_concurrent_flush_and_claim_for_submit_never_races_or_overwrites():
    import threading

    store, collection, _ = _make_store()
    _create_quick_web_sample(store, "qw-concurrent", defer_persist=True)

    entered_set = threading.Event()
    release_set = threading.Event()
    original_document = collection.document

    class SlowSetDocRef:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def set(self, data: dict) -> None:
            entered_set.set()
            assert release_set.wait(timeout=2.0)
            self._inner.set(data)

    collection.document = lambda doc_id: SlowSetDocRef(original_document(doc_id))

    flush_result: list[bool] = []
    claim_result: list[tuple[dict, str]] = []
    errors: list[Exception] = []

    def run_flush():
        try:
            flush_result.append(store.flush_deferred_session("qw-concurrent"))
        except Exception as exc:
            errors.append(exc)

    def run_claim():
        try:
            claim_result.append(store.claim_for_submit("qw-concurrent"))
        except Exception as exc:
            errors.append(exc)

    t_flush = threading.Thread(target=run_flush)
    t_flush.start()
    assert entered_set.wait(timeout=2.0)

    # Start claim_for_submit while flush is mid-RPC to Firestore
    t_claim = threading.Thread(target=run_claim)
    t_claim.start()

    # Release the in-flight flush write
    release_set.set()
    t_flush.join(timeout=2.0)
    t_claim.join(timeout=2.0)

    assert errors == []
    assert flush_result == [True]
    assert len(claim_result) == 1
    assert claim_result[0][0]["status"] == "SUBMITTING"
    assert claim_result[0][1] == "READY"
    assert collection._docs["qw-concurrent"]["status"] == "SUBMITTING"
    assert store.get_cached_session("qw-concurrent")["status"] == "SUBMITTING"


@pytest.mark.parametrize(
    ("initial_firestore_status", "concurrent_transition"),
    [
        ("READY", "SUBMITTING"),
        ("READY", "SUBMITTED"),
        ("SUBMITTING", "SUBMITTED"),
    ],
)
def test_cold_cache_get_session_does_not_overwrite_submitting_or_submitted(
    initial_firestore_status, concurrent_transition
):
    import threading

    store, collection, _ = _make_store()
    # Create flushed quick_web session, then clear _cache to simulate a cold cache after restart
    _create_quick_web_sample(store, "qw-cold", defer_persist=False)
    if initial_firestore_status == "SUBMITTING":
        store.claim_for_submit("qw-cold")
    store._cache.clear()

    entered_get = threading.Event()
    release_get = threading.Event()
    original_document = collection.document

    class SlowNonTxnGetDocRef:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def get(self, transaction=None):
            snap = self._inner.get(transaction=transaction)
            # Pause only the cold-cache non-transactional get_session() read after snapshot is taken
            if transaction is None and not entered_get.is_set():
                entered_get.set()
                assert release_get.wait(timeout=2.0)
            return snap

    collection.document = lambda doc_id: SlowNonTxnGetDocRef(original_document(doc_id))

    get_result: list[dict] = []
    errors: list[Exception] = []

    def run_cold_get():
        try:
            get_result.append(store.get_session("qw-cold"))
        except Exception as exc:
            errors.append(exc)

    t_get = threading.Thread(target=run_cold_get)
    t_get.start()
    assert entered_get.wait(timeout=2.0)

    # While get_session()'s stale Firestore read is in flight, transition session concurrently
    if initial_firestore_status == "READY":
        store.claim_for_submit("qw-cold")
    if concurrent_transition == "SUBMITTED":
        store.mark_submitted("qw-cold", submitted_result={"mode": "quick_web", "entries": []})

    assert store.get_cached_session("qw-cold")["status"] == concurrent_transition

    # Allow stale cold-cache get_session() to finish
    release_get.set()
    t_get.join(timeout=2.0)

    assert errors == []
    assert len(get_result) == 1
    assert get_result[0]["status"] == concurrent_transition
    assert store.get_cached_session("qw-cold")["status"] == concurrent_transition
    assert store.get_session("qw-cold")["status"] == concurrent_transition



