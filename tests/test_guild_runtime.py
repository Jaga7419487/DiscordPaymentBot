import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from payment.guild_runtime import (
    _UNSET,
    GuildRuntimeManager,
    GuildState,
    LedgerScope,
)
from payment.sync_worker import SyncWorker

TS = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)


class FakeGuildRepo:
    """In-memory Firestore repository double recording all calls for assertions."""

    def __init__(self, initial_guilds=None, *, balance_write_delay: float = 0.0):
        self.guilds: dict[str, dict] = {}
        for gid, data in (initial_guilds or {}).items():
            self.guilds[str(gid)] = {
                "config": dict(data.get("config", {})),
                "users": {k: dict(v) for k, v in data.get("users", {}).items()},
                "ledgers": {
                    k: {
                        **v,
                        "balances": dict(v.get("balances", {})),
                    }
                    for k, v in data.get("ledgers", {}).items()
                },
            }
        self.balance_write_delay = balance_write_delay
        self.events: list[tuple] = []
        self._lock = threading.Lock()

    def record_event(self, event: tuple) -> None:
        with self._lock:
            self.events.append(event)

    def load_guild(self, guild_id: str) -> dict | None:
        gid = str(guild_id)
        self.record_event(("load_guild", gid))
        data = self.guilds.get(gid)
        if data is None:
            return None
        return {
            "config": dict(data["config"]),
            "users": {k: dict(v) for k, v in data["users"].items()},
            "ledgers": {
                k: {**v, "balances": dict(v.get("balances", {}))}
                for k, v in data["ledgers"].items()
            },
        }

    def save_guild_setup(
        self,
        guild_id: str,
        *,
        payment_channel_id: int,
        log_channel_id: int,
        base_currency: str,
        timestamp: datetime,
        initial_users=None,
        is_reconfigure: bool = False,
    ) -> None:
        gid = str(guild_id)
        self.record_event(
            (
                "save_guild_setup",
                gid,
                payment_channel_id,
                log_channel_id,
                base_currency,
                dict(initial_users) if initial_users else None,
                is_reconfigure,
            )
        )
        if not is_reconfigure:
            self.guilds[gid] = {
                "config": {
                    "active": True,
                    "setupComplete": True,
                    "createdAt": timestamp,
                    "updatedAt": timestamp,
                },
                "users": {
                    u: {"discordId": did, "createdAt": timestamp, "updatedAt": timestamp}
                    for u, did in (initial_users or {}).items()
                },
                "ledgers": {
                    "main": {
                        "name": "server",
                        "isMain": True,
                        "baseCurrency": base_currency,
                        "paymentChannelId": payment_channel_id,
                        "logChannelId": log_channel_id,
                        "balances": {u: 0.0 for u in (initial_users or {})},
                        "createdAt": timestamp,
                        "updatedAt": timestamp,
                    }
                },
            }
        else:
            g = self.guilds[gid]
            g["config"]["setupComplete"] = True
            g["config"]["updatedAt"] = timestamp
            main = g["ledgers"]["main"]
            main["baseCurrency"] = base_currency
            main["paymentChannelId"] = payment_channel_id
            main["logChannelId"] = log_channel_id
            main["updatedAt"] = timestamp
            for u, did in (initial_users or {}).items():
                g["users"][u] = {
                    "discordId": did,
                    "createdAt": timestamp,
                    "updatedAt": timestamp,
                }
                main["balances"][u] = 0.0

    def set_guild_active(self, guild_id: str, active: bool, timestamp: datetime) -> None:
        gid = str(guild_id)
        self.record_event(("set_guild_active", gid, active))
        self.guilds[gid]["config"]["active"] = active

    def create_guild_user_batch(
        self,
        guild_id: str,
        username: str,
        discord_id: str | None,
        timestamp: datetime,
    ) -> None:
        gid = str(guild_id)
        self.record_event(("create_guild_user_batch", gid, username, discord_id))
        self.guilds[gid]["users"][username] = {
            "discordId": discord_id,
            "createdAt": timestamp,
            "updatedAt": timestamp,
        }
        self.guilds[gid]["ledgers"]["main"]["balances"][username] = 0.0

    def delete_guild_user_batch(
        self,
        guild_id: str,
        username: str,
        group_ids,
        timestamp: datetime,
    ) -> None:
        gid = str(guild_id)
        self.record_event(("delete_guild_user_batch", gid, username, list(group_ids)))
        self.guilds[gid]["users"].pop(username, None)
        for lid in dict.fromkeys(["main", *group_ids]):
            if lid in self.guilds[gid]["ledgers"]:
                self.guilds[gid]["ledgers"][lid]["balances"].pop(username, None)

    def update_guild_user_link(
        self,
        guild_id: str,
        username: str,
        discord_id: str | None,
        timestamp: datetime,
    ) -> None:
        gid = str(guild_id)
        self.record_event(("update_guild_user_link", gid, username, discord_id))
        self.guilds[gid]["users"][username]["discordId"] = discord_id

    def create_guild_ledger(self, guild_id: str, ledger_id: str, data: dict) -> None:
        gid = str(guild_id)
        self.record_event(("create_guild_ledger", gid, ledger_id, dict(data)))
        self.guilds[gid]["ledgers"][ledger_id] = {
            **data,
            "balances": dict(data.get("balances", {})),
        }

    def update_guild_ledger(
        self,
        guild_id: str,
        ledger_id: str,
        updates: dict,
        *,
        remove_members=(),
    ) -> None:
        gid = str(guild_id)
        self.record_event(
            ("update_guild_ledger", gid, ledger_id, dict(updates), list(remove_members))
        )
        doc = self.guilds[gid]["ledgers"][ledger_id]
        for k, v in updates.items():
            if k.startswith("balances."):
                doc["balances"][k.split(".", 1)[1]] = float(v)
            else:
                doc[k] = v
        for m in remove_members:
            doc["balances"].pop(m, None)

    def delete_guild_ledger(self, guild_id: str, ledger_id: str) -> None:
        gid = str(guild_id)
        self.record_event(("delete_guild_ledger", gid, ledger_id))
        self.guilds[gid]["ledgers"].pop(ledger_id, None)

    def get_guild_ledger(self, guild_id: str, ledger_id: str) -> dict | None:
        gid = str(guild_id)
        self.record_event(("get_guild_ledger", gid, ledger_id))
        g = self.guilds.get(gid)
        if g is None or ledger_id not in g["ledgers"]:
            return None
        doc = g["ledgers"][ledger_id]
        return {**doc, "balances": dict(doc.get("balances", {}))}

    def update_ledger_balances(
        self,
        guild_id: str,
        ledger_id: str,
        balances,
        timestamp: datetime,
    ) -> None:
        if self.balance_write_delay > 0:
            time.sleep(self.balance_write_delay)
        gid = str(guild_id)
        self.record_event(("update_ledger_balances", gid, ledger_id, dict(balances)))
        doc = self.guilds[gid]["ledgers"][ledger_id]
        for u, bal in balances.items():
            doc["balances"][u] = float(bal)


class RecordingSyncWorker:
    """Fake SyncWorker recording flush() ordering against FakeGuildRepo events."""

    def __init__(self, repo: FakeGuildRepo, *, flush_result: bool = True):
        self.repo = repo
        self.flush_result = flush_result
        self.enqueued: list[dict] = []
        self.started = False
        self.stopped = False

    @property
    def is_alive(self) -> bool:
        return self.started and not self.stopped

    def start(self) -> None:
        self.started = True
        self.stopped = False

    def stop(self, timeout=None) -> None:
        self.stopped = True

    def enqueue(self, task: dict) -> None:
        self.enqueued.append(task)

    def flush(self, timeout=None) -> bool:
        self.repo.record_event(("flush", timeout))
        return self.flush_result


def _setup_standard_guild(
    repo: FakeGuildRepo,
    manager: GuildRuntimeManager,
    guild_id: str = "100",
    *,
    pay_ch: int = 1001,
    log_ch: int = 1002,
    currency: str = "HKD",
    users: dict[str, str | None] | None = None,
) -> GuildState:
    ok, _msg, state = manager.save_setup(
        guild_id,
        payment_channel_id=pay_ch,
        log_channel_id=log_ch,
        base_currency=currency,
        timestamp=TS,
        initial_users=users
        if users is not None
        else {"jaga": "101", "larry": "102", "tom": None},
    )
    assert ok is True
    return state


def test_importing_guild_runtime_has_no_side_effects_and_no_eager_imports():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    for var in ("PAYMENT_CHANNEL_ID", "LOG_CHANNEL_ID", "BOT_OWNER_ID"):
        env.pop(var, None)
    code = (
        "import sys, threading; "
        "before = threading.active_count(); "
        "import payment.guild_runtime as gr; "
        "mgr = gr.GuildRuntimeManager(); "
        "assert threading.active_count() == before; "
        "assert 'firebase_manager' not in sys.modules, 'firebase_manager imported eagerly'; "
        "assert 'payment.payment_logic' not in sys.modules, 'payment.payment_logic imported eagerly'; "
        "repo = mgr._get_repo(); "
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


def test_guild_isolation_across_two_servers_and_cache_invalidation():
    repo = FakeGuildRepo()
    worker = RecordingSyncWorker(repo)
    mgr = GuildRuntimeManager(repo, sync_worker=worker)

    state_a = _setup_standard_guild(
        repo,
        mgr,
        "100",
        pay_ch=1001,
        log_ch=1002,
        currency="HKD",
        users={"jaga": "101", "larry": "102"},
    )
    state_b = _setup_standard_guild(
        repo,
        mgr,
        "200",
        pay_ch=2001,
        log_ch=2002,
        currency="USD",
        users={"jaga": "901", "alice": "902"},
    )

    ok_a, _, grp_a = mgr.create_group(
        "100",
        creator_username="jaga",
        name="japan",
        members=["jaga", "larry"],
        base_currency="JPY",
        payment_channel_id=1010,
        timestamp=TS,
    )
    ok_b, _, grp_b = mgr.create_group(
        "200",
        creator_username="jaga",
        name="japan",
        members=["jaga", "alice"],
        base_currency="EUR",
        payment_channel_id=2010,
        timestamp=TS,
    )
    assert ok_a and grp_a is not None
    assert ok_b and grp_b is not None
    assert grp_a.ledger_id != grp_b.ledger_id

    grp_a.apply_transfer("larry", "jaga", 500.0, TS)
    assert grp_a.records == {"jaga": 500.0, "larry": -500.0}
    assert grp_b.records == {"jaga": 0.0, "alice": 0.0}
    assert state_a.get_username_by_discord_id(101) == "jaga"
    assert state_a.get_username_by_discord_id(901) is None
    assert state_b.get_username_by_discord_id(901) == "jaga"
    assert state_b.get_username_by_discord_id(101) is None

    # Cache hit on int vs str guild_id
    assert mgr.get_guild(100) is state_a
    mgr.invalidate_guild("100")
    reloaded = mgr.get_guild("100")
    assert reloaded is not state_a
    assert reloaded.setup_complete is True
    assert reloaded.main_ledger is not None
    assert reloaded.main_ledger.base_currency == "HKD"
    assert reloaded.get_group_by_name("japan") is not None


def test_save_setup_first_time_and_reconfigure_rules():
    repo = FakeGuildRepo()
    worker = RecordingSyncWorker(repo)
    mgr = GuildRuntimeManager(repo, sync_worker=worker)

    # Unregistered guild defaults to setup_complete=False, active=False
    empty = mgr.get_guild("555")
    assert empty.setup_complete is False
    assert empty.active is False
    assert empty.main_ledger is None

    # Unsupported currency rejected
    ok_bad, msg_bad, _ = mgr.save_setup(
        "555",
        payment_channel_id=111,
        log_channel_id=None,
        base_currency="ZZZ",
        timestamp=TS,
    )
    assert ok_bad is False
    assert "ZZZ" in msg_bad

    # First-time setup (log_channel_id=None defaults to payment_channel_id)
    ok, _, state = mgr.save_setup(
        "555",
        payment_channel_id=111,
        log_channel_id=None,
        base_currency="HKD",
        timestamp=TS,
        initial_users={"jaga": "101", "larry": "102"},
    )
    assert ok is True
    assert state.setup_complete is True
    assert state.active is True
    assert state.main_ledger is not None
    assert state.main_ledger.payment_channel_id == 111
    assert state.main_ledger.log_channel_id == 111
    assert state.main_ledger.base_currency == "HKD"
    assert state.main_ledger.records == {"jaga": 0.0, "larry": 0.0}

    # Reconfigure currency while all balances are 0.0 succeeds
    ok_cur, _, state = mgr.save_setup(
        "555",
        payment_channel_id=111,
        log_channel_id=222,
        base_currency="USD",
        timestamp=TS,
    )
    assert ok_cur is True
    assert state.main_ledger.base_currency == "USD"
    assert state.main_ledger.log_channel_id == 222

    # Pause server and add a non-zero balance
    assert mgr.toggle_active("555", TS) is False
    assert state.active is False
    state.main_ledger.apply_transfer("larry", "jaga", 25.0, TS)

    # Reconfigure cannot change currency when main balance != 0.0
    ok_block, msg_block, _ = mgr.save_setup(
        "555",
        payment_channel_id=111,
        log_channel_id=222,
        base_currency="JPY",
        timestamp=TS,
    )
    assert ok_block is False
    assert "non-zero" in msg_block.lower()
    assert state.main_ledger.base_currency == "USD"

    # Reconfigure channels + adding a new user preserves existing balances and active=False
    ok_re, _, state = mgr.save_setup(
        "555",
        payment_channel_id=333,
        log_channel_id=444,
        base_currency="USD",
        timestamp=TS,
        initial_users={"jaga": "101", "tom": "103"},
    )
    assert ok_re is True
    assert state.active is False
    assert state.main_ledger.payment_channel_id == 333
    assert state.main_ledger.log_channel_id == 444
    assert state.main_ledger.records == {"jaga": 25.0, "larry": -25.0, "tom": 0.0}
    assert state.users["tom"] == "103"


def test_create_link_unlink_user_validation_uniqueness_and_flush():
    repo = FakeGuildRepo()
    worker = RecordingSyncWorker(repo)
    mgr = GuildRuntimeManager(repo, sync_worker=worker)
    state = _setup_standard_guild(repo, mgr)
    repo.events.clear()

    # Invalid identifier
    ok_inv, _ = mgr.create_user("100", "bad.name", None, TS)
    assert ok_inv is False
    ok_long, _ = mgr.create_user("100", "a" * 33, None, TS)
    assert ok_long is False

    # Duplicate username
    ok_dup, _ = mgr.create_user("100", "jaga", None, TS)
    assert ok_dup is False

    # Duplicate discord_id rejected on create
    ok_dup_id, msg_dup_id = mgr.create_user("100", "bob", "101", TS)
    assert ok_dup_id is False
    assert "jaga" in msg_dup_id

    # Valid create flushes worker strictly before create_guild_user_batch
    ok_c, _ = mgr.create_user("100", "alice", "201", TS)
    assert ok_c is True
    assert state.users["alice"] == "201"
    assert state.main_ledger.member_balance("alice") == 0.0
    event_names = [e[0] for e in repo.events]
    assert event_names.index("flush") < event_names.index("create_guild_user_batch")

    # Link: reject linking a discordId held by another user
    ok_conflict, msg_conflict = mgr.link_user("100", "tom", "101", TS)
    assert ok_conflict is False
    assert "jaga" in msg_conflict

    # Link: link unlinked user, then overwrite existing link on same username
    ok_l1, _ = mgr.link_user("100", "tom", "301", TS)
    assert ok_l1 is True
    assert state.users["tom"] == "301"
    ok_l2, _ = mgr.link_user("100", "tom", "302", TS)
    assert ok_l2 is True
    assert state.users["tom"] == "302"

    # Unlink preserves balance
    state.main_ledger.apply_transfer("tom", "jaga", 10.0, TS)
    ok_u, _ = mgr.unlink_user("100", "tom", TS)
    assert ok_u is True
    assert state.users["tom"] is None
    assert state.main_ledger.member_balance("tom") == -10.0

    # Flush timeout prevents create_user write
    worker.flush_result = False
    repo.events.clear()
    ok_to, msg_to = mgr.create_user("100", "charlie", None, TS)
    assert ok_to is False
    assert msg_to == "Timed out flushing pending balance writes; please try again."
    assert "charlie" not in state.users
    assert not any(e[0] == "create_guild_user_batch" for e in repo.events)


def test_delete_user_guards_flush_and_group_cascade():
    repo = FakeGuildRepo()
    worker = RecordingSyncWorker(repo)
    mgr = GuildRuntimeManager(repo, sync_worker=worker)
    state = _setup_standard_guild(repo, mgr)

    # Create two groups: "trip" (jaga, larry, tom) and "solo" (jaga)
    ok1, _, trip = mgr.create_group(
        "100", creator_username="jaga", name="trip", members=["jaga", "larry", "tom"], timestamp=TS
    )
    ok2, _, solo = mgr.create_group(
        "100", creator_username="jaga", name="solo", members=["jaga"], timestamp=TS
    )
    assert ok1 and trip is not None
    assert ok2 and solo is not None

    # 1. Block non-zero in main
    state.main_ledger.apply_transfer("tom", "jaga", 20.0, TS)
    ok_m, msg_m = mgr.delete_user("100", "tom", TS)
    assert ok_m is False
    assert "server" in msg_m.lower() or "non-zero" in msg_m.lower()
    # Settle main back to 0
    state.main_ledger.apply_transfer("jaga", "tom", 20.0, TS)

    # 2. Block non-zero in custom group (naming group)
    trip.apply_transfer("tom", "larry", 50.0, TS)
    ok_g, msg_g = mgr.delete_user("100", "tom", TS)
    assert ok_g is False
    assert "trip" in msg_g
    # Settle trip back to 0
    trip.apply_transfer("larry", "tom", 50.0, TS)

    # 3. Block sole remaining member of a group
    ok_sole, msg_sole = mgr.delete_user("100", "jaga", TS)
    assert ok_sole is False
    assert "solo" in msg_sole
    assert "!group delete" in msg_sole

    # 4. Flush timeout blocks delete_user
    worker.flush_result = False
    repo.events.clear()
    ok_to, msg_to = mgr.delete_user("100", "tom", TS)
    assert ok_to is False
    assert msg_to == "Timed out flushing pending balance writes; please try again."
    assert "tom" in state.users
    assert not any(e[0] == "delete_guild_user_batch" for e in repo.events)

    # 5. Successful delete flushes before delete_guild_user_batch and cascades across groups
    worker.flush_result = True
    repo.events.clear()
    ok_del, _ = mgr.delete_user("100", "tom", TS)
    assert ok_del is True
    assert "tom" not in state.users
    assert not state.main_ledger.has_member("tom")
    assert not trip.has_member("tom")
    event_names = [e[0] for e in repo.events]
    assert event_names.index("flush") < event_names.index("delete_guild_user_batch")
    batch_event = next(e for e in repo.events if e[0] == "delete_guild_user_batch")
    assert batch_event[2] == "tom"
    assert trip.ledger_id in batch_event[3]


def test_create_group_validation_defaults_and_uuid():
    repo = FakeGuildRepo()
    worker = RecordingSyncWorker(repo)
    mgr = GuildRuntimeManager(repo, sync_worker=worker)
    _setup_standard_guild(repo, mgr, currency="SGD")

    # Reserved name rejected
    ok_res, _, grp_res = mgr.create_group(
        "100", creator_username="jaga", name="server", members=["jaga"], timestamp=TS
    )
    assert ok_res is False and grp_res is None

    # Unknown member rejected
    ok_unk, msg_unk, _ = mgr.create_group(
        "100", creator_username="jaga", name="trip", members=["ghost"], timestamp=TS
    )
    assert ok_unk is False and "ghost" in msg_unk

    # Auto-includes creator and defaults base_currency to main.base_currency
    ok, _, grp = mgr.create_group(
        "100",
        creator_username="jaga",
        name="osaka",
        members=["larry"],
        base_currency=None,
        payment_channel_id=5001,
        log_channel_id=5002,
        timestamp=TS,
    )
    assert ok is True and grp is not None
    # Valid UUID4 ledger_id
    parsed_uuid = uuid.UUID(grp.ledger_id)
    assert parsed_uuid.version == 4
    assert grp.name == "osaka"
    assert grp.base_currency == "SGD"
    assert grp.is_main is False
    assert grp.payment_channel_id == 5001
    assert grp.log_channel_id == 5002
    assert set(grp.users) == {"larry", "jaga"}

    # Duplicate group name rejected
    ok_dup, _, _ = mgr.create_group(
        "100", creator_username="jaga", name="osaka", members=["jaga"], timestamp=TS
    )
    assert ok_dup is False


def test_edit_group_guards_rename_channels_and_flush():
    repo = FakeGuildRepo()
    worker = RecordingSyncWorker(repo)
    mgr = GuildRuntimeManager(repo, sync_worker=worker)
    state = _setup_standard_guild(repo, mgr)

    ok, _, grp = mgr.create_group(
        "100",
        creator_username="jaga",
        name="japan",
        members=["jaga", "larry"],
        base_currency="JPY",
        payment_channel_id=4001,
        log_channel_id=4002,
        timestamp=TS,
    )
    assert ok and grp is not None
    original_id = grp.ledger_id

    # Create a balance so non-zero guards trigger
    grp.apply_transfer("larry", "jaga", 1000.0, TS)

    # Cannot remove non-zero member
    ok_rem, msg_rem = mgr.edit_group(
        "100", original_id, new_members=["jaga"], timestamp=TS
    )
    assert ok_rem is False and "larry" in msg_rem

    # Cannot empty members to 0
    ok_empty, _ = mgr.edit_group("100", original_id, new_members=[], timestamp=TS)
    assert ok_empty is False

    # Cannot change base currency while non-zero
    ok_cur, msg_cur = mgr.edit_group(
        "100", original_id, new_base_currency="USD", timestamp=TS
    )
    assert ok_cur is False and "non-zero" in msg_cur.lower()

    # Rename preserves ledger_id and channels remain untouched when _UNSET
    ok_ren, _ = mgr.edit_group("100", original_id, new_name="tokyo", timestamp=TS)
    assert ok_ren is True
    assert grp.ledger_id == original_id
    assert grp.name == "tokyo"
    assert state.get_group_by_name("tokyo") is grp
    assert state.get_group_by_name("japan") is None
    assert grp.payment_channel_id == 4001
    assert grp.log_channel_id == 4002

    # Clear payment_channel_id with None while leaving log_channel_id _UNSET
    ok_ch, _ = mgr.edit_group(
        "100",
        original_id,
        payment_channel_id=None,
        log_channel_id=_UNSET,
        timestamp=TS,
    )
    assert ok_ch is True
    assert grp.payment_channel_id is None
    assert grp.log_channel_id == 4002

    # Settle balances -> currency change and member removal succeed (with flush before update)
    grp.apply_transfer("jaga", "larry", 1000.0, TS)
    repo.events.clear()
    ok_both, _ = mgr.edit_group(
        "100",
        original_id,
        new_members=["jaga", "tom"],
        new_base_currency="USD",
        timestamp=TS,
    )
    assert ok_both is True
    assert grp.base_currency == "USD"
    assert set(grp.users) == {"jaga", "tom"}
    assert not grp.has_member("larry")
    event_names = [e[0] for e in repo.events]
    assert event_names.index("flush") < event_names.index("update_guild_ledger")


def test_leave_group_guards_and_flush():
    repo = FakeGuildRepo()
    worker = RecordingSyncWorker(repo)
    mgr = GuildRuntimeManager(repo, sync_worker=worker)
    _setup_standard_guild(repo, mgr)

    ok, _, grp = mgr.create_group(
        "100", creator_username="jaga", name="japan", members=["jaga", "larry"], timestamp=TS
    )
    assert ok and grp is not None

    # Non-zero balance blocks leave
    grp.apply_transfer("larry", "jaga", 100.0, TS)
    ok_nz, msg_nz = mgr.leave_group("100", grp.ledger_id, "larry", TS)
    assert ok_nz is False and "non-zero" in msg_nz.lower()

    # Settle balance -> larry can leave, flushing before update
    grp.apply_transfer("jaga", "larry", 100.0, TS)
    repo.events.clear()
    ok_leave, _ = mgr.leave_group("100", grp.ledger_id, "larry", TS)
    assert ok_leave is True
    assert not grp.has_member("larry")
    event_names = [e[0] for e in repo.events]
    assert event_names.index("flush") < event_names.index("update_guild_ledger")

    # Last remaining member cannot leave (must point to !group delete)
    ok_last, msg_last = mgr.leave_group("100", grp.ledger_id, "jaga", TS)
    assert ok_last is False
    assert "!group delete" in msg_last


def test_delete_group_guards_and_real_sync_worker_flush_barrier():
    # Review Focus #1: queued balance writes must finish BEFORE delete_guild_ledger
    repo = FakeGuildRepo(balance_write_delay=0.03)
    real_worker = SyncWorker(repo=repo)
    mgr = GuildRuntimeManager(repo, sync_worker=real_worker)
    mgr.start_worker()
    try:
        state = _setup_standard_guild(repo, mgr)
        ok, _, grp = mgr.create_group(
            "100", creator_username="jaga", name="japan", members=["jaga", "larry"], timestamp=TS
        )
        assert ok and grp is not None

        # Non-zero blocks delete and lists all non-zero members
        grp.apply_transfer("larry", "jaga", 300.0, TS)
        ok_nz, msg_nz = mgr.delete_group("100", grp.ledger_id)
        assert ok_nz is False
        assert "jaga" in msg_nz and "larry" in msg_nz

        # Settle immediately to 0 and call delete_group right away (racing the slow SyncWorker)
        grp.apply_transfer("jaga", "larry", 300.0, TS)
        ok_del, _ = mgr.delete_group("100", grp.ledger_id)
        assert ok_del is True
        assert state.get_ledger(grp.ledger_id) is None

        # All update_ledger_balances events must appear strictly BEFORE delete_guild_ledger
        balance_indices = [
            i for i, e in enumerate(repo.events) if e[0] == "update_ledger_balances"
        ]
        delete_indices = [
            i for i, e in enumerate(repo.events) if e[0] == "delete_guild_ledger"
        ]
        assert len(balance_indices) == 2
        assert len(delete_indices) == 1
        assert max(balance_indices) < delete_indices[0]
    finally:
        mgr.stop_worker(timeout=2.0)


def test_delete_group_flush_timeout():
    repo = FakeGuildRepo()
    worker = RecordingSyncWorker(repo, flush_result=False)
    mgr = GuildRuntimeManager(repo, sync_worker=worker)
    state = _setup_standard_guild(repo, mgr)
    ok, _, grp = mgr.create_group(
        "100", creator_username="jaga", name="japan", members=["jaga"], timestamp=TS
    )
    assert ok and grp is not None

    ok_del, msg_del = mgr.delete_group("100", grp.ledger_id)
    assert ok_del is False
    assert msg_del == "Timed out flushing pending balance writes; please try again."
    assert state.get_ledger(grp.ledger_id) is grp


def test_resolve_target_ledger_explicit_and_implicit_and_scopes():
    repo = FakeGuildRepo()
    worker = RecordingSyncWorker(repo)
    mgr = GuildRuntimeManager(repo, sync_worker=worker)
    state = _setup_standard_guild(
        repo,
        mgr,
        pay_ch=1001,
        log_ch=1002,
        currency="HKD",
        users={"jaga": "101", "larry": "102", "tom": "103"},
    )
    ok_j, _, grp_japan = mgr.create_group(
        "100",
        creator_username="jaga",
        name="japan",
        members=["jaga", "larry"],
        base_currency="JPY",
        payment_channel_id=2001,
        log_channel_id=2002,
        timestamp=TS,
    )
    ok_s1, _, grp_shared1 = mgr.create_group(
        "100",
        creator_username="jaga",
        name="alpha",
        members=["jaga"],
        base_currency="USD",
        payment_channel_id=3001,
        timestamp=TS,
    )
    ok_s2, _, grp_shared2 = mgr.create_group(
        "100",
        creator_username="jaga",
        name="beta",
        members=["jaga"],
        base_currency="EUR",
        payment_channel_id=3001,
        timestamp=TS,
    )
    assert ok_j and ok_s1 and ok_s2
    assert grp_japan and grp_shared1 and grp_shared2

    # Allowed payment channels & log channel resolution & make_scope
    assert state.get_allowed_payment_channels() == {1001, 2001, 3001}
    assert state.get_log_channel_id("main") == 1002
    assert state.get_log_channel_id(grp_japan.ledger_id) == 2002
    assert state.get_log_channel_id(grp_shared1.ledger_id) == 1002

    scope_japan = state.make_scope(grp_japan.ledger_id)
    assert isinstance(scope_japan, LedgerScope)
    assert scope_japan.guild_id == "100"
    assert scope_japan.ledger is grp_japan
    assert scope_japan.log_channel_id == 2002
    assert scope_japan.main_payment_channel_id == 1001
    assert set(scope_japan.group_payment_channel_ids) == {2001, 3001}
    assert state.make_scope("nonexistent") is None

    # Explicit server/main (works even for unlinked caller)
    assert state.resolve_target_ledger(2001, 999999, explicit_target="server") == (
        state.main_ledger,
        None,
        False,
    )
    assert state.resolve_target_ledger(2001, 999999, explicit_target="MAIN") == (
        state.main_ledger,
        None,
        False,
    )

    # Explicit group: unlinked caller blocked
    ledger, err, auto = state.resolve_target_ledger(1001, 999999, explicit_target="japan")
    assert ledger is None and auto is False
    assert err is not None and err.startswith("Your Discord account is not linked")
    assert "<#1001>" in err

    # Explicit group: missing group
    ledger, err, auto = state.resolve_target_ledger(1001, 101, explicit_target="korea")
    assert ledger is None and auto is False
    assert err == "Group 'korea' not found."

    # Explicit group: non-member blocked
    ledger, err, auto = state.resolve_target_ledger(1001, 103, explicit_target="japan")
    assert ledger is None and auto is False
    assert err == "You are not a member of group 'japan'."

    # Explicit group: member succeeds
    assert state.resolve_target_ledger(1001, 101, explicit_target="japan") == (
        grp_japan,
        None,
        False,
    )

    # Implicit in uniquely linked channel: member auto-selects
    assert state.resolve_target_ledger(2001, 101) == (grp_japan, None, True)
    # Implicit in uniquely linked channel: non-member falls back to main
    assert state.resolve_target_ledger(2001, 103) == (state.main_ledger, None, False)
    # Implicit in uniquely linked channel: unlinked falls back to main
    assert state.resolve_target_ledger(2001, 999999) == (state.main_ledger, None, False)
    # Implicit in channel linked to 2+ groups: falls back to main
    assert state.resolve_target_ledger(3001, 101) == (state.main_ledger, None, False)
    # Implicit in main payment channel: main
    assert state.resolve_target_ledger(1001, 101) == (state.main_ledger, None, False)

    # Explicit empty target returns exact -g usage error
    ledger, err, auto = state.resolve_target_ledger(1001, 101, explicit_target="   ")
    assert ledger is None and auto is False
    assert (
        err
        == "Please specify a group name after -g (e.g. -g japan or -g server)."
    )

    # Implicit in main payment channel still defaults to main even if a group links main's channel
    ok_same, _, _grp_same = mgr.create_group(
        "100",
        creator_username="jaga",
        name="mainlink",
        members=["jaga"],
        payment_channel_id=1001,
        timestamp=TS,
    )
    assert ok_same is True
    assert state.resolve_target_ledger(1001, 101) == (state.main_ledger, None, False)

    # build_scopes_for_discord_user
    unlinked_scopes = state.build_scopes_for_discord_user(999999)
    assert len(unlinked_scopes) == 1
    assert unlinked_scopes[0]["ledgerId"] == "main"
    assert unlinked_scopes[0]["defaultPayer"] is None

    jaga_scopes = state.build_scopes_for_discord_user(101)
    assert [s["name"] for s in jaga_scopes] == [
        "server",
        "alpha",
        "beta",
        "japan",
        "mainlink",
    ]
    assert jaga_scopes[0]["isMain"] is True
    assert jaga_scopes[0]["defaultPayer"] == "jaga"
    assert jaga_scopes[3]["ledgerId"] == grp_japan.ledger_id
    assert jaga_scopes[3]["baseCurrency"] == "JPY"
    assert set(jaga_scopes[3]["users"]) == {"jaga", "larry"}

    tom_scopes = state.build_scopes_for_discord_user(103)
    assert [s["name"] for s in tom_scopes] == ["server"]
    assert tom_scopes[0]["defaultPayer"] == "tom"


def test_delete_user_real_sync_worker_flush_barrier():
    # Review Focus #1: settling a user to $0 and immediately running !delete must flush
    # all queued balance writes before delete_guild_user_batch so deleted fields are not resurrected.
    repo = FakeGuildRepo(balance_write_delay=0.03)
    real_worker = SyncWorker(repo=repo)
    mgr = GuildRuntimeManager(repo, sync_worker=real_worker)
    mgr.start_worker()
    try:
        state = _setup_standard_guild(repo, mgr)
        ok, _, trip = mgr.create_group(
            "100",
            creator_username="jaga",
            name="trip",
            members=["jaga", "larry", "tom"],
            timestamp=TS,
        )
        assert ok and trip is not None

        state.main_ledger.apply_transfer("tom", "jaga", 50.0, TS)
        trip.apply_transfer("tom", "larry", 80.0, TS)
        # Immediately settle both ledgers to $0 and delete tom without waiting manually
        state.main_ledger.apply_transfer("jaga", "tom", 50.0, TS)
        trip.apply_transfer("larry", "tom", 80.0, TS)

        ok_del, _ = mgr.delete_user("100", "tom", TS)
        assert ok_del is True
        assert "tom" not in state.users
        assert "tom" not in repo.guilds["100"]["ledgers"]["main"]["balances"]
        assert "tom" not in repo.guilds["100"]["ledgers"][trip.ledger_id]["balances"]

        balance_indices = [
            i for i, e in enumerate(repo.events) if e[0] == "update_ledger_balances"
        ]
        delete_indices = [
            i for i, e in enumerate(repo.events) if e[0] == "delete_guild_user_batch"
        ]
        assert len(balance_indices) == 4
        assert len(delete_indices) == 1
        assert max(balance_indices) < delete_indices[0]
    finally:
        mgr.stop_worker(timeout=2.0)


def test_edit_group_and_leave_group_flush_timeout():
    repo = FakeGuildRepo()
    worker = RecordingSyncWorker(repo, flush_result=False)
    mgr = GuildRuntimeManager(repo, sync_worker=worker)
    _setup_standard_guild(repo, mgr)

    ok, _, grp = mgr.create_group(
        "100",
        creator_username="jaga",
        name="japan",
        members=["jaga", "larry"],
        timestamp=TS,
    )
    assert ok and grp is not None
    repo.events.clear()

    ok_edit, msg_edit = mgr.edit_group(
        "100", grp.ledger_id, new_members=["jaga"], timestamp=TS
    )
    assert ok_edit is False
    assert msg_edit == "Timed out flushing pending balance writes; please try again."
    assert grp.has_member("larry")
    assert not any(e[0] == "update_guild_ledger" for e in repo.events)

    ok_leave, msg_leave = mgr.leave_group("100", grp.ledger_id, "larry", TS)
    assert ok_leave is False
    assert msg_leave == "Timed out flushing pending balance writes; please try again."
    assert grp.has_member("larry")
    assert not any(e[0] == "update_guild_ledger" for e in repo.events)


def test_refetch_ledger_and_validate_undo_target():
    repo = FakeGuildRepo()
    worker = RecordingSyncWorker(repo)
    mgr = GuildRuntimeManager(repo, sync_worker=worker)
    state = _setup_standard_guild(repo, mgr)

    ok, _, grp = mgr.create_group(
        "100", creator_username="jaga", name="japan", members=["jaga", "larry", "tom"], timestamp=TS
    )
    assert ok and grp is not None

    # External balance change in repo -> refetch_ledger picks it up
    repo.guilds["100"]["ledgers"][grp.ledger_id]["balances"] = {
        "jaga": 120.0,
        "larry": -120.0,
        "tom": 0.0,
    }
    refetched = mgr.refetch_ledger("100", grp.ledger_id)
    assert refetched == {"jaga": 120.0, "larry": -120.0, "tom": 0.0}
    assert grp.records == {"jaga": 120.0, "larry": -120.0, "tom": 0.0}
    assert mgr.refetch_ledger("100", "nonexistent") is None

    # validate_undo_target succeeds when ledger and all users exist
    assert mgr.validate_undo_target("100", grp.ledger_id, ["jaga", "larry"]) is grp
    # Returns None if a user is not in ledger
    assert mgr.validate_undo_target("100", grp.ledger_id, ["jaga", "ghost"]) is None

    # Member leaves group -> validate_undo_target returns None for that user
    ok_leave, _ = mgr.leave_group("100", grp.ledger_id, "tom", TS)
    assert ok_leave is True
    assert mgr.validate_undo_target("100", grp.ledger_id, ["jaga", "tom"]) is None

    # Deleted server user -> validate_undo_target on main returns None
    ok_del_u, _ = mgr.delete_user("100", "tom", TS)
    assert ok_del_u is True
    assert mgr.validate_undo_target("100", "main", ["jaga", "tom"]) is None

    # Settle and delete group -> validate_undo_target returns None
    grp.replace_records({"jaga": 0.0, "larry": 0.0})
    ok_del, _ = mgr.delete_group("100", grp.ledger_id)
    assert ok_del is True
    assert mgr.validate_undo_target("100", grp.ledger_id, ["jaga", "larry"]) is None
    assert state.get_ledger(grp.ledger_id) is None


def test_refetch_ledger_flushes_worker_and_skips_stale_overwrite_on_concurrent_transfer():
    # 1. Flush runs before Firestore read so queued writes are not overwritten by stale remote data
    repo = FakeGuildRepo(balance_write_delay=0.03)
    real_worker = SyncWorker(repo=repo)
    mgr = GuildRuntimeManager(repo, sync_worker=real_worker)
    mgr.start_worker()
    try:
        state = _setup_standard_guild(repo, mgr)
        assert mgr.repo is repo
        state.main_ledger.apply_transfer("larry", "jaga", 40.0, TS)
        # Immediately call refetch_ledger before background worker finishes writing
        refetched = mgr.refetch_ledger("100", "main")
        assert refetched == {"jaga": 40.0, "larry": -40.0, "tom": 0.0}
        assert state.main_ledger.records == {"jaga": 40.0, "larry": -40.0, "tom": 0.0}
    finally:
        mgr.stop_worker(timeout=2.0)

    # 2. If a concurrent apply_transfer runs while get_guild_ledger is in flight,
    # refetch_ledger must skip overwriting in-memory balances and return None
    repo2 = FakeGuildRepo()
    worker2 = RecordingSyncWorker(repo2)
    mgr2 = GuildRuntimeManager(repo2, sync_worker=worker2)
    state2 = _setup_standard_guild(repo2, mgr2)
    orig_get_ledger = repo2.get_guild_ledger

    def concurrent_get_ledger(guild_id: str, ledger_id: str):
        stale_doc = orig_get_ledger(guild_id, ledger_id)
        # Simulate a new transfer arriving while the Firestore read is in flight
        state2.main_ledger.apply_transfer("larry", "jaga", 75.0, TS)
        return stale_doc

    repo2.get_guild_ledger = concurrent_get_ledger  # type: ignore[method-assign]
    result = mgr2.refetch_ledger("100", "main")
    assert result is None
    assert state2.main_ledger.records == {"jaga": 75.0, "larry": -75.0, "tom": 0.0}

    # 3. If a concurrent apply_transfer runs DURING sync_worker.flush() (enqueued behind the flush sentinel,
    # so Firestore still holds stale pre-transfer balances when flush returns), refetch_ledger MUST skip
    # overwriting in-memory balances and return None
    repo3 = FakeGuildRepo()
    worker3 = RecordingSyncWorker(repo3)
    mgr3 = GuildRuntimeManager(repo3, sync_worker=worker3)
    state3 = _setup_standard_guild(repo3, mgr3)
    orig_flush3 = worker3.flush

    def flush_with_concurrent_transfer(timeout=None):
        # Simulate a transfer occurring while flush() is waiting on an earlier write;
        # the new write has NOT yet reached Firestore when flush() returns.
        state3.main_ledger.apply_transfer("larry", "jaga", 90.0, TS)
        return orig_flush3(timeout=timeout)

    worker3.flush = flush_with_concurrent_transfer  # type: ignore[method-assign]
    result3 = mgr3.refetch_ledger("100", "main")
    assert result3 is None
    assert state3.main_ledger.records == {"jaga": 90.0, "larry": -90.0, "tom": 0.0}

    # 4. Flush timeout returns None without calling get_guild_ledger
    worker2.flush_result = False
    assert mgr2.refetch_ledger("100", "main") is None


def test_structural_mutations_preserve_concurrent_transfers_and_reverify_zero_after_flush():
    repo = FakeGuildRepo()
    worker = RecordingSyncWorker(repo)
    mgr = GuildRuntimeManager(repo, sync_worker=worker)
    state = _setup_standard_guild(repo, mgr)

    ok, _, grp = mgr.create_group(
        "100",
        creator_username="jaga",
        name="trip",
        members=["jaga", "larry", "tom"],
        base_currency="   ",  # whitespace-only defaults to main currency
        timestamp=TS,
    )
    assert ok and grp is not None
    assert grp.base_currency == "HKD"

    # Simulate a concurrent transfer on unrelated members (larry -> jaga) during create_guild_user_batch
    orig_create_batch = repo.create_guild_user_batch

    def create_with_concurrent_transfer(*args, **kwargs):
        state.main_ledger.apply_transfer("larry", "jaga", 55.0, TS)
        return orig_create_batch(*args, **kwargs)

    repo.create_guild_user_batch = create_with_concurrent_transfer  # type: ignore[method-assign]
    ok_add, _ = mgr.create_user("100", "alice", "201", TS)
    assert ok_add is True
    # Concurrent transfer MUST NOT be clobbered by create_user
    assert state.main_ledger.records["jaga"] == 55.0
    assert state.main_ledger.records["larry"] == -55.0
    assert state.main_ledger.records["alice"] == 0.0

    # Simulate a concurrent transfer making tom non-zero during flush in leave_group -> blocked before Firestore write
    orig_flush = worker.flush
    injected = {"done": False}

    def flush_with_transfer(timeout=None):
        if not injected["done"]:
            injected["done"] = True
            grp.apply_transfer("tom", "jaga", 15.0, TS)
        return orig_flush(timeout=timeout)

    worker.flush = flush_with_transfer  # type: ignore[method-assign]
    repo.events.clear()
    ok_leave, msg_leave = mgr.leave_group("100", grp.ledger_id, "tom", TS)
    assert ok_leave is False
    assert "non-zero" in msg_leave.lower()
    assert grp.has_member("tom")
    assert not any(e[0] == "update_guild_ledger" for e in repo.events)

    # resolve_target_ledger rejects setup_complete=False even if main_ledger is populated
    incomplete = GuildState(
        guild_id="999",
        active=True,
        setup_complete=False,
        main_ledger=state.main_ledger,
    )
    ledger_res, err_res, auto_res = incomplete.resolve_target_ledger(1001, 101)
    assert ledger_res is None and auto_res is False
    assert err_res is not None and "!setup" in err_res

