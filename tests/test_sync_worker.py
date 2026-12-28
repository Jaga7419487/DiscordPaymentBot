import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from payment.ledger import PaymentLedger
from payment.sync_worker import SyncWorker


class FakeSyncRepo:
    def __init__(self, *, fail_first_update: bool = False):
        self.fail_first_update = fail_first_update
        self.events: list[tuple] = []

    def update_ledger_balances(self, guild_id, ledger_id, balances, timestamp):
        if self.fail_first_update:
            self.fail_first_update = False
            raise RuntimeError("transient firestore error")
        self.events.append(("update_balances", guild_id, ledger_id, dict(balances), timestamp))

    def create_user(self, user, timestamp):
        self.events.append(("create", user, timestamp))

    def delete_user(self, user):
        self.events.append(("delete", user))

    def update_user_balance(self, user, balance, timestamp):
        self.events.append(("payment", user, balance, timestamp))


def test_sync_worker_init_spawns_zero_threads_and_start_stop_are_idempotent():
    before = threading.active_count()
    repo = FakeSyncRepo()
    worker = SyncWorker(repo=repo)

    assert threading.active_count() == before
    assert worker.is_alive is False
    # flush() returns True immediately when worker is not alive
    assert worker.flush(timeout=0.1) is True
    # stop() is a safe no-op when never started
    worker.stop(timeout=1.0)
    assert worker.is_alive is False

    worker.start()
    try:
        assert worker.is_alive is True
        thread = worker._worker_thread
        assert thread is not None
        assert thread.name == "payment-sync-worker"
        assert thread.daemon is False
        assert threading.active_count() == before + 1

        # Idempotent start() reuses the same single thread
        worker.start()
        assert worker._worker_thread is thread
        assert threading.active_count() == before + 1
    finally:
        worker.stop(timeout=2.0)

    assert worker.is_alive is False
    assert worker._worker_thread is None
    # Idempotent stop()
    worker.stop(timeout=2.0)
    assert worker.is_alive is False


def test_sync_worker_fifo_ordering_across_guilds_and_task_types():
    ts = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    repo = FakeSyncRepo()
    worker = SyncWorker(repo_getter=lambda: repo)
    worker.start()
    try:
        worker.enqueue(
            {
                "type": "update_balances",
                "guild_id": "g1",
                "ledger_id": "main",
                "balances": {"jaga": 10.0, "larry": -10.0},
                "timestamp": ts,
            }
        )
        worker.enqueue(
            {
                "type": "update_balances",
                "guild_id": "g2",
                "ledger_id": "japan",
                "balances": {"alice": 500.0, "bob": -500.0},
                "timestamp": ts,
            }
        )
        worker.enqueue(
            {
                "type": "update_balances",
                "guild_id": "g1",
                "ledger_id": "main",
                "balances": {"jaga": 0.0, "larry": 0.0},
                "timestamp": ts,
            }
        )
        worker.enqueue({"type": "create", "user": "tom", "timestamp": ts})
        worker.enqueue({"type": "payment", "user": "tom", "balance": 5.0, "timestamp": ts})
        worker.enqueue({"type": "delete", "user": "tom"})
        worker.enqueue({"type": "unknown_noop"})

        assert worker.flush(timeout=2.0) is True
    finally:
        worker.stop(timeout=2.0)

    assert repo.events == [
        ("update_balances", "g1", "main", {"jaga": 10.0, "larry": -10.0}, ts),
        ("update_balances", "g2", "japan", {"alice": 500.0, "bob": -500.0}, ts),
        ("update_balances", "g1", "main", {"jaga": 0.0, "larry": 0.0}, ts),
        ("create", "tom", ts),
        ("payment", "tom", 5.0, ts),
        ("delete", "tom"),
    ]


def test_sync_worker_survives_transient_exception_and_flushes_subsequent_tasks():
    ts = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    repo = FakeSyncRepo(fail_first_update=True)
    worker = SyncWorker(repo=repo)
    worker.start()
    try:
        worker.enqueue(
            {
                "type": "update_balances",
                "guild_id": "g1",
                "ledger_id": "main",
                "balances": {"jaga": 10.0},
                "timestamp": ts,
            }
        )
        worker.enqueue(
            {
                "type": "update_balances",
                "guild_id": "g1",
                "ledger_id": "main",
                "balances": {"jaga": 0.0, "larry": 0.0},
                "timestamp": ts,
            }
        )
        assert worker.flush(timeout=2.0) is True
        assert worker.is_alive is True
    finally:
        worker.stop(timeout=2.0)

    assert repo.events == [
        ("update_balances", "g1", "main", {"jaga": 0.0, "larry": 0.0}, ts),
    ]


def test_sync_worker_flush_timeout_and_clean_release():
    started = threading.Event()
    release = threading.Event()
    ts = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)

    class BlockingRepo:
        def __init__(self):
            self.events = []

        def update_ledger_balances(self, guild_id, ledger_id, balances, timestamp):
            started.set()
            release.wait(timeout=5.0)
            self.events.append((guild_id, ledger_id, dict(balances), timestamp))

    repo = BlockingRepo()
    worker = SyncWorker(repo=repo)
    worker.start()
    try:
        worker.enqueue(
            {
                "type": "update_balances",
                "guild_id": "g1",
                "ledger_id": "main",
                "balances": {"jaga": 0.0},
                "timestamp": ts,
            }
        )
        assert started.wait(timeout=2.0), "worker never reached blocking repo call"

        t0 = time.monotonic()
        flushed = worker.flush(timeout=0.05)
        elapsed = time.monotonic() - t0
        assert flushed is False
        assert elapsed < 0.5, f"flush hung for {elapsed:.3f}s despite timeout=0.05"
    finally:
        release.set()

    assert worker.flush(timeout=2.0) is True
    worker.stop(timeout=2.0)
    assert repo.events == [("g1", "main", {"jaga": 0.0}, ts)]


def test_sync_worker_stop_respects_timeout_and_preserves_live_thread():
    started = threading.Event()
    release = threading.Event()
    ts = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)

    class BlockingRepo:
        def __init__(self):
            self.events = []

        def update_ledger_balances(self, guild_id, ledger_id, balances, timestamp):
            started.set()
            release.wait(timeout=5.0)
            self.events.append((guild_id, ledger_id, dict(balances), timestamp))

    repo = BlockingRepo()
    worker = SyncWorker(repo=repo)
    worker.start()
    thread = worker._worker_thread
    assert thread is not None

    try:
        worker.enqueue(
            {
                "type": "update_balances",
                "guild_id": "g1",
                "ledger_id": "main",
                "balances": {"jaga": 10.0},
                "timestamp": ts,
            }
        )
        assert started.wait(timeout=2.0)

        t0 = time.monotonic()
        worker.stop(timeout=0.05)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5
        assert thread.is_alive()
        assert worker._worker_thread is thread
    finally:
        release.set()

    worker.stop(timeout=2.0)
    assert not thread.is_alive()
    assert worker._worker_thread is None
    assert len(repo.events) == 1


def test_two_ledgers_share_one_sync_worker_thread_and_tag_tasks():
    ts = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    repo = FakeSyncRepo()
    before = threading.active_count()
    worker = SyncWorker(repo=repo)
    worker.start()

    try:
        assert threading.active_count() == before + 1

        main_ledger = PaymentLedger(
            repo=repo,
            initial_records={"jaga": 0.0, "larry": 0.0},
            guild_id="guild_1",
            ledger_id="main",
            name="server",
            is_main=True,
            base_currency="HKD",
            sync_worker=worker,
        )
        group_ledger = PaymentLedger(
            repo=repo,
            initial_records={"jaga": 0.0, "alice": 0.0},
            guild_id="guild_2",
            ledger_id="japan",
            name="japan",
            is_main=False,
            base_currency="JPY",
            sync_worker=worker,
        )

        # start_worker/stop_worker on shared-worker ledgers must be no-ops
        main_ledger.start_worker()
        group_ledger.start_worker()
        assert threading.active_count() == before + 1
        main_ledger.stop_worker(timeout=1.0)
        assert worker.is_alive is True

        # Deduplicates repeated user names while preserving order
        main_ledger.apply_transfer("larry,jaga", "jaga", 20.0, ts)
        group_ledger.apply_transfer("alice", "jaga", 1500.0, ts)

        assert worker.flush(timeout=2.0) is True
    finally:
        worker.stop(timeout=2.0)

    assert len(repo.events) == 2
    assert repo.events[0] == (
        "update_balances",
        "guild_1",
        "main",
        {"larry": -20.0, "jaga": 20.0},
        ts,
    )
    assert list(repo.events[0][3].keys()) == ["larry", "jaga"]
    assert repo.events[1] == (
        "update_balances",
        "guild_2",
        "japan",
        {"alice": -1500.0, "jaga": 1500.0},
        ts,
    )


def test_importing_sync_worker_does_not_import_firebase_or_payment_logic():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    for var in ("PAYMENT_CHANNEL_ID", "LOG_CHANNEL_ID", "BOT_OWNER_ID"):
        env.pop(var, None)
    code = (
        "import sys, threading; "
        "before = threading.active_count(); "
        "import payment.sync_worker; "
        "w = payment.sync_worker.SyncWorker(); "
        "assert threading.active_count() == before; "
        "assert 'firebase_manager' not in sys.modules, 'firebase_manager imported eagerly'; "
        "assert 'payment.payment_logic' not in sys.modules, 'payment.payment_logic imported eagerly'; "
        "assert w.flush(timeout=0.1) is True"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_sync_worker_flush_after_timed_out_stop_joins_instead_of_hanging():
    started = threading.Event()
    release = threading.Event()
    ts = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)

    class BlockingRepo:
        def __init__(self):
            self.events = []

        def update_ledger_balances(self, guild_id, ledger_id, balances, timestamp):
            started.set()
            release.wait(timeout=5.0)
            self.events.append((guild_id, ledger_id, dict(balances), timestamp))

    repo = BlockingRepo()
    worker = SyncWorker(repo=repo)
    worker.start()
    try:
        worker.enqueue(
            {
                "type": "update_balances",
                "guild_id": "g1",
                "ledger_id": "main",
                "balances": {"jaga": 10.0},
                "timestamp": ts,
            }
        )
        assert started.wait(timeout=2.0)

        # stop() times out while worker is still executing the blocking task,
        # leaving _stop_requested=True and a None sentinel queued.
        worker.stop(timeout=0.05)
        assert worker.is_alive is True

        # Calling flush() while blocked returns False promptly on timeout
        assert worker.flush(timeout=0.05) is False

        # Releasing the worker lets flush() join the exiting thread and return True
        release.set()
        assert worker.flush(timeout=2.0) is True
        assert worker.is_alive is False
    finally:
        release.set()
        worker.stop(timeout=2.0)

    assert len(repo.events) == 1

