import os
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_importing_firebase_manager_has_no_side_effects(tmp_path):
    """Importing firebase_manager must not write FIREBASE_KEY_PATH or init firebase_admin."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    script = (
        "import firebase_admin, firebase_manager\n"
        "assert not firebase_admin._apps\n"
        "assert firebase_manager.get_firebase_manager()._db is None\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / "discord-payment-bot-firebase-adminsdk.json").exists()


def test_firebase_manager_methods_with_injected_fake_db(monkeypatch):
    import firebase_manager

    written_docs = []
    updated_docs = []
    user_docs = {"jaga": {"balance": 50.0}, "larry": {"balance": -50.0}}
    query_calls = []

    class FakeDocSnap:
        def __init__(self, doc_id, data, exists=True):
            self.id = doc_id
            self._data = data
            self.exists = exists

        def to_dict(self):
            return dict(self._data)

    class FakeDocRef:
        def __init__(self, col_name, doc_id):
            self.col_name = col_name
            self.id = doc_id

        def set(self, data, merge=False):
            if self.col_name == "users":
                if merge and self.id in user_docs:
                    user_docs[self.id].update(data)
                else:
                    user_docs[self.id] = dict(data)

        def get(self):
            exists = self.id in user_docs
            return FakeDocSnap(self.id, user_docs.get(self.id, {}), exists=exists)

        def delete(self):
            user_docs.pop(self.id, None)

        def update(self, kwargs):
            updated_docs.append((self.id, dict(kwargs)))

    class FakeCollection:
        def __init__(self, name):
            self.name = name

        def stream(self):
            if self.name == "users":
                return [FakeDocSnap(k, v) for k, v in user_docs.items()]
            return [
                FakeDocSnap(ref.id, data)
                for col, data, ref in written_docs
                if col == self.name
            ]

        def document(self, doc_id):
            return FakeDocRef(self.name, doc_id)

        def add(self, data):
            ref = FakeDocRef(self.name, f"doc-{len(written_docs) + 1}")
            written_docs.append((self.name, dict(data), ref))
            return (None, ref)

        def where(self, *args, **kwargs):
            query_calls.append((self.name, "where", args, kwargs))
            return self

        def order_by(self, *args, **kwargs):
            query_calls.append((self.name, "order_by", args, kwargs))
            return self

        def limit(self, n):
            query_calls.append((self.name, "limit", n))
            return self

    class FakeDB:
        def collection(self, name):
            return FakeCollection(name)

    mgr = firebase_manager.FirebaseManager(db=FakeDB())
    monkeypatch.setattr(firebase_manager, "_default_manager", mgr)
    assert firebase_manager.get_firebase_manager() is mgr
    assert firebase_manager.fetch_payment_list() == {"jaga": 50.0, "larry": -50.0}

    ts = datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc)
    log_ref = firebase_manager.write_log(
        "payment",
        "payment",
        "jaga",
        "!pm larry owe jaga 50",
        ts,
        payers="larry",
        operation="owe",
        payees="jaga",
        amount=50.0,
        reason="",
        cancelled=False,
        source_message_id=123456,
    )
    assert written_docs[-1][1]["source_message_id"] == 123456
    firebase_manager.update_log(log_ref, cancelled=True)
    assert updated_docs == [(log_ref.id, {"cancelled": True})]

    payment_logs = list(firebase_manager.get_payment_logs(5))
    assert len(payment_logs) == 1
    assert payment_logs[0].to_dict()["command"] == "!pm larry owe jaga 50"
    assert [c[:2] for c in query_calls] == [
        ("logs", "where"),
        ("logs", "order_by"),
        ("logs", "limit"),
    ]
    assert query_calls[-1] == ("logs", "limit", 5)

    query_calls.clear()
    logs = firebase_manager.get_logs(5, command_type="payment")
    assert len(logs) == 1
    assert logs[0]["enteredBy"] == "jaga"
    assert [c[:2] for c in query_calls] == [
        ("logs", "where"),
        ("logs", "order_by"),
        ("logs", "limit"),
    ]
    assert query_calls[-1] == ("logs", "limit", 5)

    firebase_manager.write_bot_log()
    assert written_docs[-1][0] == "bot"
    assert "startTime" in written_docs[-1][1]

    bk_ref = firebase_manager.add_bookkeeping_record(
        "jaga", "expense", "food", "ramen", 88.5, ts
    )
    assert bk_ref.col_name == "bookkeeping"
    query_calls.clear()
    bk_records = firebase_manager.get_bookkeeping_records(
        10, record_type="expense", category="food"
    )
    assert len(bk_records) == 1
    assert bk_records[0]["name"] == "ramen"
    assert bk_records[0]["amount"] == 88.5
    assert [c[:2] for c in query_calls] == [
        ("bookkeeping", "where"),
        ("bookkeeping", "where"),
        ("bookkeeping", "limit"),
    ]
    assert query_calls[0][2] == ("type", "==", "expense")
    assert query_calls[1][2] == ("category", "==", "food")
    assert query_calls[-1] == ("bookkeeping", "limit", 10)

    firebase_manager.create_user("tom", ts)
    assert user_docs["tom"]["balance"] == 0
    firebase_manager.update_user_balance("tom", 12.5, ts)
    assert user_docs["tom"]["balance"] == 12.5
    firebase_manager.delete_user("tom")
    assert "tom" not in user_docs
    with pytest.raises(ValueError, match="does not exist"):
        firebase_manager.delete_user("tom")


def test_firebase_manager_lazy_init_is_thread_safe_and_reuses_existing_app(
    monkeypatch, tmp_path
):
    import firebase_manager

    init_calls = []
    client_calls = []
    fake_db = SimpleNamespace(collection=lambda name: f"col:{name}")

    monkeypatch.setattr(firebase_manager, "FIREBASE_KEY_PATH", str(tmp_path / "key.json"))
    monkeypatch.setattr(firebase_manager.firebase_admin, "_apps", {})
    monkeypatch.setattr(firebase_manager.credentials, "Certificate", lambda p: f"cert:{p}")

    def fake_init_app(cred):
        init_calls.append(cred)
        firebase_manager.firebase_admin._apps["[DEFAULT]"] = object()

    def fake_client():
        client_calls.append(True)
        return fake_db

    monkeypatch.setattr(firebase_manager.firebase_admin, "initialize_app", fake_init_app)
    monkeypatch.setattr(firebase_manager.firestore, "client", fake_client)

    mgr = firebase_manager.FirebaseManager()
    barrier = threading.Barrier(4)
    results = []

    def worker():
        barrier.wait()
        results.append(mgr.sessions_ref)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results == ["col:sessions"] * 4
    assert len(init_calls) == 1
    assert len(client_calls) == 1
    assert (tmp_path / "key.json").is_file()

    # A second FirebaseManager reuses the already-initialized firebase_admin app
    mgr2 = firebase_manager.FirebaseManager()
    assert mgr2.users_ref == "col:users"
    assert len(init_calls) == 1
    assert len(client_calls) == 2


class _FakeDocSnap:
    def __init__(self, doc_id, data, exists=True):
        self.id = doc_id
        self._data = data
        self.exists = exists

    def to_dict(self):
        return _deep_copy(self._data) if self.exists else None


def _deep_copy(value):
    if isinstance(value, dict):
        return {k: _deep_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deep_copy(v) for v in value]
    return value


def _deep_merge(target: dict, source: dict) -> dict:
    result = _deep_copy(target)
    for k, v in source.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = _deep_copy(v)
    return result


def _apply_dot_updates(doc: dict, updates: dict, delete_sentinel) -> dict:
    result = _deep_copy(doc)
    for field_path, val in updates.items():
        parts = field_path.split(".")
        cursor = result
        for part in parts[:-1]:
            if part not in cursor or not isinstance(cursor[part], dict):
                if val is delete_sentinel:
                    cursor = None
                    break
                cursor[part] = {}
            cursor = cursor[part]
        if cursor is None:
            continue
        leaf = parts[-1]
        if val is delete_sentinel:
            cursor.pop(leaf, None)
        else:
            cursor[leaf] = _deep_copy(val)
    return result


class _FakeQuery:
    def __init__(self, db, path, filters=None, orders=None, limit_n=None):
        self._db = db
        self._path = path
        self._filters = list(filters or [])
        self._orders = list(orders or [])
        self._limit_n = limit_n

    def where(self, *args, filter=None):
        if filter is not None:
            spec = (filter.field_path, filter.op_string, filter.value)
        else:
            spec = (args[0], args[1], args[2])
        return _FakeQuery(
            self._db,
            self._path,
            self._filters + [spec],
            self._orders,
            self._limit_n,
        )

    def order_by(self, field, direction="ASCENDING"):
        return _FakeQuery(
            self._db,
            self._path,
            self._filters,
            self._orders + [(field, direction)],
            self._limit_n,
        )

    def limit(self, n):
        return _FakeQuery(
            self._db,
            self._path,
            self._filters,
            self._orders,
            n,
        )

    def stream(self):
        from firebase_admin import firestore as fb_firestore

        docs = []
        for path, data in self._db.docs.items():
            if len(path) == len(self._path) + 1 and path[:-1] == self._path:
                if self._matches(data):
                    docs.append((path[-1], data))

        for field, direction in reversed(self._orders):
            reverse = direction in (fb_firestore.Query.DESCENDING, "DESCENDING")
            docs.sort(key=lambda item: item[1].get(field), reverse=reverse)

        if self._limit_n is not None:
            docs = docs[: self._limit_n]

        return [_FakeDocSnap(doc_id, data, exists=True) for doc_id, data in docs]

    def _matches(self, data):
        for field, op, expected in self._filters:
            actual = data.get(field)
            if op == "==" and actual != expected:
                return False
            if op == "!=" and actual == expected:
                return False
            if op == "<" and not (actual < expected):
                return False
            if op == "<=" and not (actual <= expected):
                return False
            if op == ">" and not (actual > expected):
                return False
            if op == ">=" and not (actual >= expected):
                return False
        return True


class _FakeDocumentRef:
    def __init__(self, db, path):
        self._db = db
        self._path = path
        self.id = path[-1]

    def collection(self, name):
        return _FakeCollectionRef(self._db, self._path + (name,))

    def get(self):
        if self._path not in self._db.docs:
            return _FakeDocSnap(self.id, {}, exists=False)
        return _FakeDocSnap(self.id, self._db.docs[self._path], exists=True)

    def set(self, data, merge=False):
        if merge and self._path in self._db.docs:
            self._db.docs[self._path] = _deep_merge(self._db.docs[self._path], data)
        else:
            self._db.docs[self._path] = _deep_copy(data)

    def update(self, data):
        from firebase_admin import firestore as fb_firestore

        if self._path not in self._db.docs:
            raise KeyError(f"Document does not exist: {'/'.join(self._path)}")
        self._db.docs[self._path] = _apply_dot_updates(
            self._db.docs[self._path], data, fb_firestore.DELETE_FIELD
        )

    def delete(self):
        self._db.docs.pop(self._path, None)


class _FakeCollectionRef:
    def __init__(self, db, path):
        self._db = db
        self._path = path

    def document(self, doc_id):
        return _FakeDocumentRef(self._db, self._path + (doc_id,))

    def add(self, data):
        self._db._auto_id += 1
        doc_id = f"auto-{self._db._auto_id}"
        ref = self.document(doc_id)
        ref.set(data)
        return (None, ref)

    def stream(self):
        return _FakeQuery(self._db, self._path).stream()

    def where(self, *args, filter=None):
        return _FakeQuery(self._db, self._path).where(*args, filter=filter)

    def order_by(self, field, direction="ASCENDING"):
        return _FakeQuery(self._db, self._path).order_by(field, direction=direction)

    def limit(self, n):
        return _FakeQuery(self._db, self._path).limit(n)


class _FakeWriteBatch:
    def __init__(self, db):
        self._db = db
        self._ops = []

    def set(self, ref, data, merge=False):
        self._ops.append(("set", ref._path, _deep_copy(data), merge))
        return self

    def update(self, ref, data):
        self._ops.append(("update", ref._path, dict(data)))
        return self

    def delete(self, ref):
        self._ops.append(("delete", ref._path))
        return self

    def commit(self):
        from firebase_admin import firestore as fb_firestore

        staged = _deep_copy(self._db.docs)
        for op in self._ops:
            kind = op[0]
            if kind == "set":
                _, path, data, merge = op
                if merge and path in staged:
                    staged[path] = _deep_merge(staged[path], data)
                else:
                    staged[path] = _deep_copy(data)
            elif kind == "update":
                _, path, data = op
                if path not in staged:
                    raise KeyError(f"Document does not exist: {'/'.join(path)}")
                staged[path] = _apply_dot_updates(
                    staged[path], data, fb_firestore.DELETE_FIELD
                )
            elif kind == "delete":
                _, path = op
                staged.pop(path, None)
        self._db.docs = staged
        self._db.batch_commits += 1
        self._ops.clear()


class _FakeFirestoreDB:
    def __init__(self):
        self.docs: dict[tuple[str, ...], dict] = {}
        self._auto_id = 0
        self.batch_commits = 0

    def collection(self, name):
        return _FakeCollectionRef(self, (name,))

    def batch(self):
        return _FakeWriteBatch(self)


def test_load_guild_returns_none_when_missing():
    import firebase_manager

    db = _FakeFirestoreDB()
    mgr = firebase_manager.FirebaseManager(db=db)
    assert mgr.load_guild("missing") is None


def test_save_guild_setup_and_reconfigure_preserves_balances():
    import firebase_manager

    db = _FakeFirestoreDB()
    mgr = firebase_manager.FirebaseManager(db=db)
    t1 = datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 26, 2, 0, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 12, 26, 3, 0, 0, tzinfo=timezone.utc)

    mgr.save_guild_setup(
        "g1",
        payment_channel_id=11,
        log_channel_id=22,
        base_currency="HKD",
        timestamp=t1,
        initial_users={"jaga": "1001", "tom": None},
    )
    assert db.batch_commits == 1

    loaded = mgr.load_guild("g1")
    assert loaded is not None
    assert loaded["config"]["setupComplete"] is True
    assert loaded["config"]["active"] is True
    assert loaded["config"]["createdAt"] == t1
    assert loaded["users"]["jaga"]["discordId"] == "1001"
    assert loaded["users"]["tom"]["discordId"] is None
    main = loaded["ledgers"]["main"]
    assert main["name"] == "server"
    assert main["isMain"] is True
    assert main["baseCurrency"] == "HKD"
    assert main["paymentChannelId"] == 11
    assert main["logChannelId"] == 22
    assert main["balances"] == {"jaga": 0.0, "tom": 0.0}

    # Mutate balance and pause guild, then reconfigure
    mgr.update_ledger_balances("g1", "main", {"jaga": 42.0}, t2)
    mgr.set_guild_active("g1", False, t2)

    mgr.save_guild_setup(
        "g1",
        payment_channel_id=99,
        log_channel_id=88,
        base_currency="HKD",
        timestamp=t3,
        initial_users={"larry": "2002"},
        is_reconfigure=True,
    )
    assert db.batch_commits == 2

    reloaded = mgr.load_guild("g1")
    assert reloaded is not None
    assert reloaded["config"]["setupComplete"] is True
    assert reloaded["config"]["active"] is False
    assert reloaded["config"]["createdAt"] == t1
    assert reloaded["config"]["updatedAt"] == t3
    assert reloaded["users"]["larry"]["discordId"] == "2002"
    reloaded_main = reloaded["ledgers"]["main"]
    assert reloaded_main["paymentChannelId"] == 99
    assert reloaded_main["logChannelId"] == 88
    assert reloaded_main["balances"] == {"jaga": 42.0, "tom": 0.0, "larry": 0.0}

    mgr.set_guild_active("g1", True, t3)
    assert mgr.load_guild("g1")["config"]["active"] is True


def test_guild_user_batches_ledger_crud_and_disjoint_balance_updates():
    import firebase_manager

    db = _FakeFirestoreDB()
    mgr = firebase_manager.FirebaseManager(db=db)
    t1 = datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 26, 2, 0, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 12, 26, 3, 0, 0, tzinfo=timezone.utc)
    t4 = datetime(2026, 12, 26, 4, 0, 0, tzinfo=timezone.utc)

    mgr.save_guild_setup(
        "g1",
        payment_channel_id=10,
        log_channel_id=20,
        base_currency="HKD",
        timestamp=t1,
        initial_users={"jaga": "1001"},
    )

    mgr.create_guild_user_batch("g1", "tom", "2002", t2)
    loaded = mgr.load_guild("g1")
    assert loaded["users"]["tom"]["discordId"] == "2002"
    assert loaded["ledgers"]["main"]["balances"] == {"jaga": 0.0, "tom": 0.0}

    # Disjoint partial balance updates must not clobber each other
    mgr.update_ledger_balances("g1", "main", {"jaga": 25.5}, t2)
    mgr.update_ledger_balances("g1", "main", {"tom": -25.5}, t3)
    assert mgr.get_guild_ledger("g1", "main")["balances"] == {
        "jaga": 25.5,
        "tom": -25.5,
    }

    # Link and unlink
    mgr.update_guild_user_link("g1", "tom", "9999", t3)
    assert mgr.load_guild("g1")["users"]["tom"]["discordId"] == "9999"
    mgr.update_guild_user_link("g1", "tom", None, t4)
    assert mgr.load_guild("g1")["users"]["tom"]["discordId"] is None

    # Custom ledger CRUD + remove_members via DELETE_FIELD
    mgr.create_guild_ledger(
        "g1",
        "grp-1",
        {
            "name": "japan",
            "isMain": False,
            "baseCurrency": "JPY",
            "paymentChannelId": None,
            "logChannelId": None,
            "balances": {"jaga": 0.0, "tom": 0.0, "alice": 0.0},
            "createdBy": "jaga",
            "createdAt": t2,
            "updatedAt": t2,
        },
    )
    assert mgr.get_guild_ledger("g1", "grp-1")["name"] == "japan"
    assert mgr.get_guild_ledger("g1", "does-not-exist") is None

    mgr.update_guild_ledger(
        "g1",
        "grp-1",
        {"name": "tokyo", "updatedAt": t3},
        remove_members=["alice"],
    )
    grp = mgr.get_guild_ledger("g1", "grp-1")
    assert grp["name"] == "tokyo"
    assert set(grp["balances"].keys()) == {"jaga", "tom"}

    # Delete user batch deletes users/tom and removes tom from main and grp-1
    mgr.delete_guild_user_batch("g1", "tom", ["grp-1"], t4)
    after = mgr.load_guild("g1")
    assert "tom" not in after["users"]
    assert "tom" not in after["ledgers"]["main"]["balances"]
    assert after["ledgers"]["main"]["balances"]["jaga"] == 25.5
    assert "tom" not in after["ledgers"]["grp-1"]["balances"]
    assert after["ledgers"]["grp-1"]["balances"]["jaga"] == 0.0

    # Delete custom ledger
    mgr.delete_guild_ledger("g1", "grp-1")
    assert mgr.get_guild_ledger("g1", "grp-1") is None


def test_guild_logs_write_and_query_isolation():
    import firebase_manager

    db = _FakeFirestoreDB()
    mgr = firebase_manager.FirebaseManager(db=db)
    t1 = datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 26, 2, 0, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 12, 26, 3, 0, 0, tzinfo=timezone.utc)

    ref = mgr.write_guild_log(
        "g1",
        "payment",
        "payment",
        101,
        "jaga",
        "!pm tom owe jaga 500 -g japan",
        t1,
        ledger_id="grp-1",
        ledger_name="japan",
        payers="tom",
        operation="owe",
        payees="jaga",
        amount=500.0,
        currency="JPY",
        reason="ramen",
        cancelled=False,
    )
    stored = ref.get().to_dict()
    assert stored["channelId"] == 101
    assert stored["ledgerId"] == "grp-1"
    assert stored["ledgerName"] == "japan"
    assert stored["currency"] == "JPY"
    assert stored["type"] == "payment"

    mgr.write_guild_log(
        "g1",
        "payment",
        "payment",
        101,
        "tom",
        "!pm jaga owe tom 300 -g japan",
        t2,
        ledger_id="grp-1",
        ledger_name="japan",
        amount=300.0,
        currency="JPY",
    )
    mgr.write_guild_log(
        "g1",
        "manage",
        "payment",
        101,
        "jaga",
        "!group rename japan tokyo",
        t3,
        ledger_id="grp-1",
        ledger_name="tokyo",
    )
    # Main ledger log in g1
    mgr.write_guild_log(
        "g1",
        "payment",
        "payment",
        101,
        "jaga",
        "!pm tom owe jaga 50",
        t3,
        amount=50.0,
        currency="HKD",
    )
    # Same ledger_id in another guild g2
    mgr.write_guild_log(
        "g2",
        "payment",
        "payment",
        202,
        "alice",
        "!pm bob owe alice 100 -g japan",
        t3,
        ledger_id="grp-1",
        ledger_name="japan",
        amount=100.0,
        currency="JPY",
    )

    grp_payments = mgr.get_guild_logs(
        "g1", 5, ledger_id="grp-1", command_type="payment"
    )
    assert [log["amount"] for log in grp_payments] == [300.0, 500.0]
    assert all(log["ledgerId"] == "grp-1" for log in grp_payments)
    assert all(log["channelId"] == 101 for log in grp_payments)

    limited = mgr.get_guild_logs(
        "g1", 1, ledger_id="grp-1", command_type="payment"
    )
    assert [log["amount"] for log in limited] == [300.0]

    all_grp_logs = mgr.get_guild_logs("g1", 10, ledger_id="grp-1", command_type=None)
    assert [log["type"] for log in all_grp_logs] == ["manage", "payment", "payment"]

    main_logs = mgr.get_guild_logs("g1", 5)
    assert len(main_logs) == 1
    assert main_logs[0]["ledgerId"] == "main"
    assert main_logs[0]["currency"] == "HKD"


def test_two_guilds_store_same_username_and_main_ledger_without_collision():
    import firebase_manager

    db = _FakeFirestoreDB()
    mgr = firebase_manager.FirebaseManager(db=db)
    ts = datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc)

    mgr.save_guild_setup(
        "g1",
        payment_channel_id=10,
        log_channel_id=11,
        base_currency="HKD",
        timestamp=ts,
        initial_users={"jaga": "111"},
    )
    mgr.save_guild_setup(
        "g2",
        payment_channel_id=20,
        log_channel_id=21,
        base_currency="USD",
        timestamp=ts,
        initial_users={"jaga": "222"},
    )
    mgr.update_ledger_balances("g1", "main", {"jaga": 100.0}, ts)
    mgr.update_ledger_balances("g2", "main", {"jaga": -50.0}, ts)

    g1 = mgr.load_guild("g1")
    g2 = mgr.load_guild("g2")
    assert g1["users"]["jaga"]["discordId"] == "111"
    assert g2["users"]["jaga"]["discordId"] == "222"
    assert g1["ledgers"]["main"]["baseCurrency"] == "HKD"
    assert g2["ledgers"]["main"]["baseCurrency"] == "USD"
    assert g1["ledgers"]["main"]["balances"]["jaga"] == 100.0
    assert g2["ledgers"]["main"]["balances"]["jaga"] == -50.0


def test_firestore_indexes_json_matches_spec():
    import json

    repo_root = Path(__file__).resolve().parent.parent
    indexes_path = repo_root / "firestore.indexes.json"
    assert indexes_path.is_file(), "firestore.indexes.json must exist at repo root"
    parsed = json.loads(indexes_path.read_text(encoding="utf-8"))
    assert parsed == {
        "indexes": [
            {
                "collectionGroup": "logs",
                "queryScope": "COLLECTION",
                "fields": [
                    {"fieldPath": "ledgerId", "order": "ASCENDING"},
                    {"fieldPath": "type", "order": "ASCENDING"},
                    {"fieldPath": "timestamp", "order": "DESCENDING"},
                ],
            },
            {
                "collectionGroup": "logs",
                "queryScope": "COLLECTION",
                "fields": [
                    {"fieldPath": "ledgerId", "order": "ASCENDING"},
                    {"fieldPath": "timestamp", "order": "DESCENDING"},
                ],
            },
        ],
        "fieldOverrides": [],
    }

