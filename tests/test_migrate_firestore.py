import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _deep_copy(value):
    if isinstance(value, dict):
        return {k: _deep_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deep_copy(v) for v in value]
    return value


class _FakeDocSnap:
    def __init__(self, doc_id: str, data: dict | None, exists: bool = True):
        self.id = doc_id
        self._data = data
        self.exists = exists

    def to_dict(self):
        return _deep_copy(self._data) if self.exists and self._data is not None else None


class _FakeDocumentRef:
    def __init__(self, db: "_FakeFirestoreDB", path: tuple[str, ...]):
        self._db = db
        self._path = path
        self.id = path[-1]

    def collection(self, name: str) -> "_FakeCollectionRef":
        return _FakeCollectionRef(self._db, self._path + (name,))

    def get(self) -> _FakeDocSnap:
        if self._path not in self._db.docs:
            return _FakeDocSnap(self.id, None, exists=False)
        return _FakeDocSnap(self.id, self._db.docs[self._path], exists=True)

    def set(self, data: dict, merge: bool = False) -> None:
        self._db.write_count += 1
        if merge and self._path in self._db.docs:
            merged = _deep_copy(self._db.docs[self._path])
            merged.update(_deep_copy(data))
            self._db.docs[self._path] = merged
        else:
            self._db.docs[self._path] = _deep_copy(data)

    def delete(self) -> None:
        self._db.delete_count += 1
        self._db.docs.pop(self._path, None)


class _FakeCollectionRef:
    def __init__(self, db: "_FakeFirestoreDB", path: tuple[str, ...]):
        self._db = db
        self._path = path

    def document(self, doc_id: str) -> _FakeDocumentRef:
        return _FakeDocumentRef(self._db, self._path + (doc_id,))

    def stream(self):
        results = []
        for path, data in list(self._db.docs.items()):
            if len(path) == len(self._path) + 1 and path[:-1] == self._path:
                results.append(_FakeDocSnap(path[-1], data, exists=True))
        return results


class _FakeWriteBatch:
    def __init__(self, db: "_FakeFirestoreDB"):
        self._db = db
        self._ops: list[tuple[str, _FakeDocumentRef, dict, bool]] = []

    def set(self, doc_ref: _FakeDocumentRef, data: dict, merge: bool = False) -> None:
        self._ops.append(("set", doc_ref, _deep_copy(data), merge))

    def delete(self, doc_ref: _FakeDocumentRef) -> None:
        self._ops.append(("delete", doc_ref, {}, False))

    def commit(self) -> None:
        # Mirror Firestore's 500-operation per-batch ceiling.
        assert len(self._ops) <= 500, f"Batch exceeded 500 writes: {len(self._ops)}"
        self._db.batch_commits += 1
        for op, ref, data, merge in self._ops:
            if op == "set":
                ref.set(data, merge=merge)
            elif op == "delete":
                ref.delete()
        self._ops.clear()


class _FakeFirestoreDB:
    def __init__(self):
        self.docs: dict[tuple[str, ...], dict] = {}
        self.write_count: int = 0
        self.delete_count: int = 0
        self.batch_commits: int = 0

    def collection(self, name: str) -> _FakeCollectionRef:
        return _FakeCollectionRef(self, (name,))

    def batch(self) -> _FakeWriteBatch:
        return _FakeWriteBatch(self)

    def seed(self, path: tuple[str, ...], data: dict) -> None:
        self.docs[path] = _deep_copy(data)

    def subcollection_docs(self, *prefix: str) -> dict[str, dict]:
        return {
            path[-1]: _deep_copy(data)
            for path, data in self.docs.items()
            if len(path) == len(prefix) + 1 and path[:-1] == prefix
        }


def _seed_legacy_db() -> _FakeFirestoreDB:
    db = _FakeFirestoreDB()
    ts = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    db.seed(("users", "jaga"), {"balance": 50.0, "lastUpdated": ts})
    db.seed(("users", "larry"), {"balance": -50.0, "lastUpdated": ts})
    db.seed(("users", "guest"), {"balance": 0.0, "lastUpdated": ts})

    db.seed(
        ("logs", "log-1"),
        {
            "type": "payment",
            "timestamp": ts,
            "channel": "payment",
            "enteredBy": "jaga",
            "command": "!pm larry owe jaga 50",
            "payers": "larry",
            "operation": "owe",
            "payees": "jaga",
            "amount": 50.0,
            "reason": "dinner",
            "cancelled": False,
        },
    )
    db.seed(
        ("logs", "log-2"),
        {
            "type": "manage",
            "timestamp": ts,
            "channel": "payment",
            "enteredBy": "jaga",
            "command": "!create guest",
        },
    )
    return db


def test_importing_migrate_script_has_no_side_effects(tmp_path):
    """Importing scripts/migrate_firestore.py must not init firebase_admin or touch disk."""
    env = dict(os.environ)
    for var in ("PAYMENT_CHANNEL_ID", "LOG_CHANNEL_ID", "BOT_OWNER_ID"):
        env.pop(var, None)
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{REPO_ROOT / 'src'}"
    script = (
        "import threading, firebase_admin\n"
        "import scripts.migrate_firestore as m\n"
        "assert threading.active_count() == 1\n"
        "assert not firebase_admin._apps\n"
        "assert isinstance(m.LEGACY_USER_MAPPING, dict)\n"
        "assert len(m.LEGACY_USER_MAPPING) == 10\n"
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


def test_legacy_user_mapping_matches_original_snapshot():
    from scripts.migrate_firestore import LEGACY_USER_MAPPING

    assert LEGACY_USER_MAPPING == {
        "jaga": "635760265975169044",
        "larry": "641546398764105759",
        "741": "688994217745580067",
        "sdr": "616617935204777985",
        "tom": "707067744851329077",
        "hjl": "410441332012613634",
        "ryan": "619092133936365570",
        "6uo": "597352233490841601",
        "inevitable": "695475297675640882",
        "andes": "621959791698247680",
    }


def test_dry_run_performs_zero_writes_and_returns_accurate_summary():
    from scripts.migrate_firestore import migrate_legacy_firestore

    db = _seed_legacy_db()
    legacy_snapshot = _deep_copy(db.docs)

    summary = migrate_legacy_firestore(
        db,
        guild_id="g1",
        payment_channel_id=1001,
        log_channel_id=1002,
    )

    assert db.write_count == 0
    assert db.delete_count == 0
    assert db.docs == legacy_snapshot
    assert summary["users_count"] == 3
    assert summary["links_matched"] == 2
    assert summary["balances_total"] == 0.0
    assert summary["logs_count"] == 2
    assert summary["applied"] is False


def test_apply_writes_guild_users_main_ledger_and_logs_without_touching_legacy():
    from scripts.migrate_firestore import LEGACY_USER_MAPPING, migrate_legacy_firestore

    db = _seed_legacy_db()
    legacy_users_before = db.subcollection_docs("users")
    legacy_logs_before = db.subcollection_docs("logs")
    now = datetime(2026, 12, 27, 10, 0, 0, tzinfo=timezone.utc)

    summary = migrate_legacy_firestore(
        db,
        guild_id="g1",
        payment_channel_id=1001,
        log_channel_id=1002,
        base_currency="HKD",
        apply=True,
        now=now,
    )

    assert summary["applied"] is True
    assert summary["users_count"] == 3
    assert summary["links_matched"] == 2
    assert summary["balances_total"] == 0.0
    assert summary["logs_count"] == 2
    assert db.delete_count == 0

    guild_doc = db.docs[("guilds", "g1")]
    assert guild_doc["active"] is True
    assert guild_doc["setupComplete"] is True
    assert guild_doc["createdAt"] is not None
    assert guild_doc["updatedAt"] is not None

    migrated_users = db.subcollection_docs("guilds", "g1", "users")
    assert set(migrated_users.keys()) == {"jaga", "larry", "guest"}
    assert migrated_users["jaga"]["discordId"] == LEGACY_USER_MAPPING["jaga"]
    assert migrated_users["larry"]["discordId"] == LEGACY_USER_MAPPING["larry"]
    assert migrated_users["guest"]["discordId"] is None

    main_ledger = db.docs[("guilds", "g1", "ledgers", "main")]
    assert main_ledger["name"] == "server"
    assert main_ledger["isMain"] is True
    assert main_ledger["baseCurrency"] == "HKD"
    assert main_ledger["paymentChannelId"] == 1001
    assert main_ledger["logChannelId"] == 1002
    assert main_ledger["balances"] == {"jaga": 50.0, "larry": -50.0, "guest": 0.0}

    migrated_logs = db.subcollection_docs("guilds", "g1", "logs")
    assert set(migrated_logs.keys()) == {"log-1", "log-2"}

    log1 = migrated_logs["log-1"]
    assert log1["ledgerId"] == "main"
    assert log1["ledgerName"] == "server"
    assert log1["channelId"] == 1001
    assert log1["currency"] == "HKD"
    assert log1["payers"] == "larry"
    assert log1["payees"] == "jaga"
    assert log1["amount"] == 50.0

    log2 = migrated_logs["log-2"]
    assert log2["ledgerId"] == "main"
    assert log2["ledgerName"] == "server"
    assert log2["channelId"] == 1001
    assert "currency" not in log2
    assert log2["command"] == "!create guest"

    # Legacy top-level collections must remain completely untouched
    assert db.subcollection_docs("users") == legacy_users_before
    assert db.subcollection_docs("logs") == legacy_logs_before


def test_rerun_without_force_refuses_cleanly_without_overwriting():
    from scripts.migrate_firestore import migrate_legacy_firestore

    db = _seed_legacy_db()
    migrate_legacy_firestore(
        db,
        guild_id="g1",
        payment_channel_id=1001,
        log_channel_id=1002,
        apply=True,
    )
    # Mutate guild doc to prove refusal does not overwrite
    db.docs[("guilds", "g1")]["active"] = False
    writes_before = db.write_count

    with pytest.raises((RuntimeError, FileExistsError, ValueError), match="already exists"):
        migrate_legacy_firestore(
            db,
            guild_id="g1",
            payment_channel_id=1001,
            log_channel_id=1002,
            apply=True,
            force=False,
        )

    assert db.write_count == writes_before
    assert db.docs[("guilds", "g1")]["active"] is False


def test_rerun_with_force_is_idempotent_and_preserves_log_ids():
    from scripts.migrate_firestore import migrate_legacy_firestore

    db = _seed_legacy_db()
    legacy_users_before = db.subcollection_docs("users")
    legacy_logs_before = db.subcollection_docs("logs")

    migrate_legacy_firestore(
        db,
        guild_id="g1",
        payment_channel_id=1001,
        log_channel_id=1002,
        apply=True,
    )
    summary = migrate_legacy_firestore(
        db,
        guild_id="g1",
        payment_channel_id=1001,
        log_channel_id=1002,
        apply=True,
        force=True,
    )

    assert summary["applied"] is True
    migrated_logs = db.subcollection_docs("guilds", "g1", "logs")
    assert set(migrated_logs.keys()) == {"log-1", "log-2"}
    assert len(migrated_logs) == 2
    assert db.delete_count == 0
    assert db.subcollection_docs("users") == legacy_users_before
    assert db.subcollection_docs("logs") == legacy_logs_before


def test_lowercasing_warnings_and_existing_currency_preserved():
    from scripts.migrate_firestore import migrate_legacy_firestore

    db = _FakeFirestoreDB()
    ts = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    db.seed(("users", "Jaga"), {"balance": 50.0, "lastUpdated": ts})
    db.seed(("users", "bad.user"), {"balance": -20.0, "lastUpdated": ts})
    db.seed(
        ("logs", "pay-jpy"),
        {
            "type": "payment",
            "timestamp": ts,
            "channel": "others",
            "enteredBy": "jaga",
            "command": "!pm",
            "currency": "JPY",
        },
    )

    summary = migrate_legacy_firestore(
        db,
        guild_id="g2",
        payment_channel_id=2001,
        log_channel_id=2002,
        base_currency="HKD",
        apply=True,
    )

    assert summary["balances_total"] == pytest.approx(30.0)
    assert any("bad.user" in w for w in summary["warnings"])
    assert any("non-zero" in w.lower() for w in summary["warnings"])

    migrated_users = db.subcollection_docs("guilds", "g2", "users")
    assert "jaga" in migrated_users
    assert migrated_users["jaga"]["discordId"] == "635760265975169044"

    migrated_log = db.docs[("guilds", "g2", "logs", "pay-jpy")]
    assert migrated_log["currency"] == "JPY"
    assert isinstance(migrated_log["channelId"], int)


def test_invalid_base_currency_raises_value_error():
    from scripts.migrate_firestore import migrate_legacy_firestore

    db = _seed_legacy_db()
    with pytest.raises(ValueError, match="Unsupported base currency"):
        migrate_legacy_firestore(
            db,
            guild_id="g1",
            payment_channel_id=1001,
            log_channel_id=1002,
            base_currency="NOTACURRENCY",
        )


def test_large_log_collection_batches_within_firestore_limit():
    from scripts.migrate_firestore import migrate_legacy_firestore

    db = _FakeFirestoreDB()
    ts = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    db.seed(("users", "jaga"), {"balance": 0.0, "lastUpdated": ts})
    for i in range(550):
        db.seed(
            ("logs", f"log-{i}"),
            {
                "type": "payment",
                "timestamp": ts,
                "channel": "payment",
                "enteredBy": "jaga",
                "command": "!pm",
            },
        )

    summary = migrate_legacy_firestore(
        db,
        guild_id="g-large",
        payment_channel_id=1001,
        log_channel_id=1002,
        apply=True,
    )

    assert summary["logs_count"] == 550
    assert len(db.subcollection_docs("guilds", "g-large", "logs")) == 550
    assert db.batch_commits >= 2


def test_cli_main_dry_run_apply_and_custom_user_mapping(monkeypatch, tmp_path, capsys):
    import scripts.migrate_firestore as mod

    db = _seed_legacy_db()
    monkeypatch.setattr(mod, "_init_firestore_client", lambda: db)

    mapping_file = tmp_path / "mapping.json"
    mapping_file.write_text(json.dumps({"guest": "999999999999999999"}), encoding="utf-8")

    # Dry-run default
    rc = mod.main(
        [
            "--guild-id",
            "g1",
            "--payment-channel-id",
            "1001",
            "--log-channel-id",
            "1002",
            "--user-mapping",
            str(mapping_file),
        ]
    )
    assert rc == 0
    assert db.write_count == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out.upper()

    # Apply with custom mapping & currency
    rc = mod.main(
        [
            "--guild-id",
            "g1",
            "--payment-channel-id",
            "1001",
            "--log-channel-id",
            "1002",
            "--base-currency",
            "USD",
            "--user-mapping",
            str(mapping_file),
            "--apply",
        ]
    )
    assert rc == 0
    assert db.docs[("guilds", "g1", "users", "guest")]["discordId"] == "999999999999999999"
    assert db.docs[("guilds", "g1", "users", "jaga")]["discordId"] is None
    assert db.docs[("guilds", "g1", "ledgers", "main")]["baseCurrency"] == "USD"

    # Re-run without --force returns exit code 1
    rc = mod.main(
        [
            "--guild-id",
            "g1",
            "--payment-channel-id",
            "1001",
            "--log-channel-id",
            "1002",
            "--apply",
        ]
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "already exists" in err.lower()


def test_cli_explicit_dry_run_flag_and_pre_init_validation(monkeypatch, capsys):
    import scripts.migrate_firestore as mod

    db = _seed_legacy_db()
    init_calls = 0

    def counting_init():
        nonlocal init_calls
        init_calls += 1
        return db

    monkeypatch.setattr(mod, "_init_firestore_client", counting_init)

    # Explicit --dry-run succeeds with zero writes
    rc = mod.main(
        [
            "--guild-id",
            "g1",
            "--payment-channel-id",
            "1001",
            "--log-channel-id",
            "1002",
            "--dry-run",
        ]
    )
    assert rc == 0
    assert init_calls == 1
    assert db.write_count == 0
    assert "DRY RUN" in capsys.readouterr().out.upper()

    # Mutually exclusive --dry-run and --apply rejected by argparse
    with pytest.raises(SystemExit) as exc_info:
        mod.parse_args(
            [
                "--guild-id",
                "g1",
                "--payment-channel-id",
                "1001",
                "--log-channel-id",
                "1002",
                "--dry-run",
                "--apply",
            ]
        )
    assert exc_info.value.code == 2

    # Invalid --base-currency fails fast BEFORE _init_firestore_client() is called
    init_calls = 0
    rc_bad_cur = mod.main(
        [
            "--guild-id",
            "g1",
            "--payment-channel-id",
            "1001",
            "--log-channel-id",
            "1002",
            "--base-currency",
            "NOTACURRENCY",
        ]
    )
    assert rc_bad_cur == 1
    assert init_calls == 0
    assert "unsupported base currency" in capsys.readouterr().err.lower()

    # Empty/whitespace --guild-id fails fast BEFORE _init_firestore_client() is called
    rc_bad_gid = mod.main(
        [
            "--guild-id",
            "   ",
            "--payment-channel-id",
            "1001",
            "--log-channel-id",
            "1002",
        ]
    )
    assert rc_bad_gid == 1
    assert init_calls == 0
    assert "guild_id" in capsys.readouterr().err.lower()

