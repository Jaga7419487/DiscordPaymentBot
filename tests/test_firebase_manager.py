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
