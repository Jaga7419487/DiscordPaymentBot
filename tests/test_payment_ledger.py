import os
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

from payment.ledger import PaymentLedger


class FakeLedgerRepo:
    def __init__(self, initial=None, *, fail_first_payment=False):
        self.initial = dict(initial or {"jaga": 0.0, "larry": 0.0, "741": 0.0})
        self.fail_first_payment = fail_first_payment
        self.events = []

    def fetch_payment_list(self):
        self.events.append(("fetch",))
        return dict(self.initial)

    def create_user(self, name, ts):
        self.events.append(("create", name, ts))

    def delete_user(self, name):
        self.events.append(("delete", name))

    def update_user_balance(self, user, balance, ts):
        if self.fail_first_payment:
            self.fail_first_payment = False
            raise RuntimeError("transient firestore error")
        self.events.append(("payment", user, balance, ts))


def test_ledger_init_has_no_io_or_threads():
    before = threading.active_count()
    repo = FakeLedgerRepo()
    ledger = PaymentLedger(repo=repo, initial_records={"jaga": 0.0, "larry": 0.0})
    assert threading.active_count() == before
    assert repo.events == []
    assert ledger.users == ["jaga", "larry"]
    # records returns a shallow copy so callers cannot mutate internal state
    snapshot = ledger.records
    snapshot["jaga"] = 999.0
    assert ledger.records["jaga"] == 0.0
    # stop_worker is a safe no-op when never started
    ledger.stop_worker(timeout=1.0)


def test_apply_transfer_math_diff_prose_and_missing_user():
    ts = datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc)
    ledger = PaymentLedger(
        repo=FakeLedgerRepo(),
        initial_records={"jaga": 0.0, "larry": 0.0, "741": 0.0},
    )

    diff1 = ledger.apply_transfer("larry,741", "jaga", 25.5, ts)
    assert ledger.records == {"jaga": 51.0, "larry": -25.5, "741": -25.5}
    assert "(new record)" in diff1

    # Same-sign updates (p -> c and !p -> !c)
    diff_same_sign = ledger.apply_transfer("larry", "jaga", 4.5, ts)
    assert ledger.records == {"jaga": 55.5, "larry": -30.0, "741": -25.5}
    assert "needs to pay: $25.5 → $30.0" in diff_same_sign
    assert "should receive: $51.0 → $55.5" in diff_same_sign

    # Undo same-sign step back to 51.0 / -25.5 / -25.5
    ledger.apply_transfer("jaga", "larry", 4.5, ts)

    # Reverse settles balances to zero
    diff2 = ledger.apply_transfer("jaga", "larry,741", 25.5, ts)
    assert ledger.records == {"jaga": 0.0, "larry": 0.0, "741": 0.0}
    assert "doesn't need to pay" in diff2

    # Sign flip (!p -> c and p -> !c)
    ledger.apply_transfer("larry", "jaga", 10.0, ts)
    diff3 = ledger.apply_transfer("jaga", "larry", 30.0, ts)
    assert ledger.records["larry"] == 20.0
    assert ledger.records["jaga"] == -20.0
    assert "needs to pay $10.0 → **larry** should receive $20.0" in diff3
    assert "should receive $10.0 → **jaga** needs to pay $20.0" in diff3

    assert ledger.apply_transfer("ghost", "jaga", 5.0, ts) == "**ERROR: Person not found**"
    # Missing payee must also fail cleanly without partially mutating payer balance
    before_missing = ledger.records
    assert ledger.apply_transfer("larry", "ghost", 5.0, ts) == "**ERROR: Person not found**"
    assert ledger.records == before_missing


def test_create_delete_load_and_worker_lifecycle_survives_transient_error():
    ts = datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc)
    repo = FakeLedgerRepo({"jaga": 0.0, "larry": 0.0}, fail_first_payment=True)
    ledger = PaymentLedger(repo=repo)
    assert ledger.load() == {"jaga": 0.0, "larry": 0.0}

    ledger.start_worker()
    worker = ledger._worker_thread
    ledger.start_worker()  # idempotent
    assert ledger._worker_thread is worker

    ok, msg = ledger.create_user("tom", ts)
    assert ok and "Person tom created!" in msg
    assert "tom" in ledger.users
    ok_dup, dup_msg = ledger.create_user("tom", ts)
    assert not ok_dup and "already exists" in dup_msg

    # First payment triggers transient error in repo; second must still flush without hanging stop_worker
    ledger.apply_transfer("larry", "jaga", 10.0, ts)
    ok_debt, debt_msg = ledger.delete_user("larry")
    assert not ok_debt and "has debts" in debt_msg

    ok_del, del_msg = ledger.delete_user("tom")
    assert ok_del and "Person tom deleted!" in del_msg
    assert "tom" not in ledger.users
    ok_missing, missing_msg = ledger.delete_user("tom")
    assert not ok_missing and "does not exist" in missing_msg

    ledger.stop_worker(timeout=2.0)
    ledger.stop_worker(timeout=2.0)  # idempotent
    assert ("create", "tom", ts) in repo.events
    assert ("delete", "tom") in repo.events
    # At least the second balance update (jaga) succeeded after the transient first-payment failure
    assert any(
        e[0] == "payment" and e[1] == "jaga" and e[2] == 10.0 for e in repo.events
    )


def test_refetch_and_format_records():
    repo = FakeLedgerRepo({"jaga": 15.0, "larry": -15.0})
    ledger = PaymentLedger(repo=repo, initial_records={"jaga": 0.0})
    assert ledger.refetch() == {"jaga": 15.0, "larry": -15.0}
    summary = ledger.format_records()
    assert "**jaga** should receive $*15.0*" in summary
    assert "**larry** needs to pay $*15.0*" in summary


def test_importing_payment_ledger_does_not_eager_import_firebase_or_payment_logic():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    code = (
        "import sys; "
        "import payment.ledger; "
        "ledger = payment.ledger.PaymentLedger(); "
        "assert 'firebase_manager' not in sys.modules, 'firebase_manager imported eagerly'; "
        "assert 'payment.payment_logic' not in sys.modules, 'payment.payment_logic imported eagerly'; "
        "repo = ledger._get_repo(); "
        "import firebase_manager; "
        "assert repo is firebase_manager.get_firebase_manager()"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_stop_worker_respects_timeout_and_preserves_live_worker():
    import time

    started = threading.Event()
    release = threading.Event()
    ts = datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc)

    class BlockingRepo:
        def __init__(self):
            self.events = []

        def update_user_balance(self, user, balance, timestamp):
            started.set()
            release.wait(timeout=5.0)
            self.events.append(("payment", user, balance, timestamp))

    repo = BlockingRepo()
    ledger = PaymentLedger(repo=repo, initial_records={"jaga": 0.0, "larry": 0.0})
    ledger.start_worker()
    worker = ledger._worker_thread
    assert worker is not None
    assert worker.name == "payment-ledger-worker"

    try:
        ledger.apply_transfer("larry", "jaga", 15.0, ts)
        assert started.wait(timeout=2.0), "worker never reached blocking repo call"

        t0 = time.monotonic()
        ledger.stop_worker(timeout=0.05)
        elapsed = time.monotonic() - t0

        assert elapsed < 0.5, f"stop_worker hung for {elapsed:.3f}s despite timeout=0.05"
        assert worker.is_alive()
        assert ledger._worker_thread is worker
    finally:
        release.set()

    ledger.stop_worker(timeout=2.0)
    assert not worker.is_alive()
    assert ledger._worker_thread is None
    assert len(repo.events) == 2


def test_ledger_member_helpers_and_replace_records():
    import pytest

    ledger = PaymentLedger(initial_records={"jaga": 0.0, "larry": 0.0})
    assert ledger.all_balances_zero() is True
    assert ledger.has_member("jaga") is True
    assert ledger.has_member("ghost") is False
    assert ledger.member_balance("jaga") == 0.0

    with pytest.raises(KeyError):
        ledger.member_balance("ghost")

    source = {"jaga": 25.0, "larry": -25.0}
    ledger.replace_records(source)
    source["jaga"] = 999.0  # mutating input must not mutate ledger
    assert ledger.records == {"jaga": 25.0, "larry": -25.0}
    assert ledger.all_balances_zero() is False
    assert ledger.member_balance("jaga") == 25.0
    assert ledger.member_balance("larry") == -25.0

    ledger.replace_records({"jaga": 0.0, "larry": 0.0})
    assert ledger.all_balances_zero() is True


def test_ledger_format_records_server_and_group_headers_with_user_map():
    main_ledger = PaymentLedger(
        initial_records={"jaga": 15.0, "larry": -15.0},
        guild_id="g1",
        ledger_id="main",
        name="server",
        is_main=True,
        base_currency="HKD",
    )
    main_summary = main_ledger.format_records(
        author_id=1001,
        user_discord_map={"jaga": "1001", "larry": "1002"},
    )
    assert main_summary.startswith("### Server (HKD)\n")
    assert "> ### **jaga** should receive $*15.0*" in main_summary
    assert "**larry** needs to pay $*15.0*" in main_summary

    group_ledger = PaymentLedger(
        initial_records={"jaga": 500.0, "alice": -500.0},
        guild_id="g1",
        ledger_id="japan",
        name="japan",
        is_main=False,
        base_currency="JPY",
        payment_channel_id=111,
        log_channel_id=222,
    )
    assert group_ledger.payment_channel_id == 111
    assert group_ledger.log_channel_id == 222
    group_summary = group_ledger.format_records(
        author_id=2002,
        user_discord_map={"jaga": "1001", "alice": "2002"},
    )
    assert group_summary.startswith("### Group: japan (JPY)\n")
    assert "**jaga** should receive $*500.0*" in group_summary
    assert "> ### **alice** needs to pay $*500.0*" in group_summary


def test_ledger_load_with_guild_id_uses_get_guild_ledger():
    class GuildLedgerRepo:
        def __init__(self, doc):
            self.doc = doc
            self.calls = []

        def get_guild_ledger(self, guild_id, ledger_id):
            self.calls.append((guild_id, ledger_id))
            return self.doc

        def fetch_payment_list(self):
            raise AssertionError("fetch_payment_list must not be called when guild_id is set")

    repo = GuildLedgerRepo({"balances": {"jaga": 40.0, "alice": -40.0}})
    ledger = PaymentLedger(
        repo=repo,
        guild_id="12345",
        ledger_id="japan",
        name="japan",
        is_main=False,
        base_currency="JPY",
    )
    loaded = ledger.load()
    assert loaded == {"jaga": 40.0, "alice": -40.0}
    assert ledger.records == {"jaga": 40.0, "alice": -40.0}
    assert repo.calls == [("12345", "japan")]

    # Missing ledger document loads cleanly as empty dict
    missing_repo = GuildLedgerRepo(None)
    missing_ledger = PaymentLedger(
        repo=missing_repo,
        guild_id="12345",
        ledger_id="deleted",
        name="deleted",
        is_main=False,
    )
    assert missing_ledger.refetch() == {}
    assert missing_repo.calls == [("12345", "deleted")]


def test_ledger_mutation_version_expected_version_and_atomic_member_updates():
    ts = datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc)
    ledger = PaymentLedger(initial_records={"jaga": 0.0, "larry": 0.0})
    assert ledger.mutation_version == 0

    ledger.add_members(["tom", "jaga"])  # jaga already exists, tom is new
    assert ledger.mutation_version == 1
    assert ledger.records == {"jaga": 0.0, "larry": 0.0, "tom": 0.0}

    # Apply transfer increments version
    ledger.apply_transfer("larry", "jaga", 25.0, ts)
    v_after_transfer = ledger.mutation_version
    assert v_after_transfer == 2

    # Stale expected_version must NOT overwrite balances
    assert ledger.replace_records({"jaga": 0.0, "larry": 0.0, "tom": 0.0}, expected_version=1) is False
    assert ledger.records == {"jaga": 25.0, "larry": -25.0, "tom": 0.0}

    # Matching expected_version succeeds
    assert (
        ledger.replace_records({"jaga": 30.0, "larry": -30.0, "tom": 0.0}, expected_version=v_after_transfer)
        is True
    )
    assert ledger.records == {"jaga": 30.0, "larry": -30.0, "tom": 0.0}

    # remove_members removes tom without touching jaga/larry and bumps mutation_version
    ledger.remove_members(["tom"])
    assert ledger.mutation_version == v_after_transfer + 1
    assert ledger.records == {"jaga": 30.0, "larry": -30.0}


def test_ledger_load_handles_null_balances_cleanly():
    class NullBalancesRepo:
        def get_guild_ledger(self, guild_id, ledger_id):
            return {"name": "server", "balances": None}

    ledger = PaymentLedger(
        repo=NullBalancesRepo(),
        initial_records={"jaga": 10.0},
        guild_id="g1",
        ledger_id="main",
    )
    assert ledger.load() == {}
    assert ledger.records == {}


