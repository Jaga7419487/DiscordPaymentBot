# Payment Pipeline & Stateful Boundary Refactor Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Unify `!pm` text, `!pm` UI, and web receipt-split payment execution into one `PaymentPipeline`, encapsulate stateful ledger/Firebase boundaries (`PaymentLedger` and lazy `FirebaseManager`), fix the payback-edit and `!pm\n...` bugs, persist `source_message_id` on every payment log, and relocate `documentation/*.txt` into `docs/`.

**Architecture:** `FirebaseManager` becomes lazy and thread-safe (zero file I/O or SDK init at import time), and `PaymentLedger` encapsulates balances, user CRUD, and an explicit `start_worker()`/`stop_worker()` background thread wired in `src/main.py` and `src/backend.py`. A pure `src/payment/` foundation (`models`, `formatting`, `currency`, `parsing`, `router`) feeds `TextSource`/`UISource` and a shared two-stage `PaymentPipeline` (`prepare_drafts` + `execute_batch`) used by both Discord `!pm` and `src/session_service.py` (with a `from_payment_ops` adapter preserving all existing backend session tests).

**Tech Stack:** Python (`>=3.11.11`, `uv`), `discord.py`, FastAPI, Uvicorn, `firebase-admin` (Cloud Firestore), `requests`, `pytest`, Node.js built-in test runner (`node --test`).

**Spec:** [`docs/superpowers/specs/2026-12-26-payment-refactor-design.md`](../specs/2026-12-26-payment-refactor-design.md)

## Global Constraints

- **Runtime & tooling:** Python `>=3.11.11`, managed by `uv` (`uv run pytest -q`, `node --test tests/test_frontend_math.mjs`), Koyeb deploys `web: python src/main.py`.
- **Zero import-time side effects:** Importing `firebase_manager`, `payment.*`, or `main` MUST NOT write files to disk, initialize `firebase_admin`, query Firestore, or spawn threads.
- **Module isolation:** `payment.models`, `payment.formatting`, `payment.currency`, `payment.parsing`, `payment.router`, `payment.ledger`, `payment.sources.*`, `payment.pipeline`, `split_math`, `session_store`, `backend`, and `session_service` MUST NOT import `firebase_manager` or `payment.payment_logic` at module top level.
- **Event loop & concurrency safety:** Wrap blocking Firestore (`write_log`, `update_log`) and FX (`exchange_currency`) calls in `asyncio.to_thread(...)` inside `PaymentPipeline`. Never `await` between individual `ledger.apply_transfer(...)` calls within a single apply or reverse-order undo batch.
- **Firestore schema:** Keep `users/{username}` unchanged; keep all existing `logs/{logId}` fields (`type`, `timestamp`, `channel`, `enteredBy`, `command`, `payers`, `operation`, `payees`, `amount`, `reason`, `cancelled`, optional `sessionId`) and add `source_message_id: int` (omitted only if absent/non-numeric). No new collections or composite indexes.
- **Discord UI contract:** Leave `src/payment/payment_ui.py` behavior unchanged. Pass `str(prev_draft.amount)` when reopening `InputView` from a `PaymentDraft`.
- **Existing constants & untouched modules:** Use `SUPPORTED_CURRENCY`, `UNIFIED_CURRENCY` (`"HKD"`), `ROUND_OFF_DP` (`3`), `EXCHANGE_RATE_ROUND_OFF_DP` (`6`), `TIMEZONE` (`Asia/Hong_Kong`), `PAYMENT_CHANNEL_ID`, `LOG_CHANNEL_ID`, `USER_MAPPING`, `LOG_SHOW_NUMBER`, `APP_PUBLIC_URL`, `FIREBASE_KEY`, `FIREBASE_KEY_PATH`. Do not convert stateless modules (`utils.py`, `split_math.py`, `bookkeeping.py`, `encryption.py`, `ping_worker.py`, `config_logger.py`, `constants.py`, `src/llm/*`) to classes, and do not modify `frontend/*`.

## Review Focus

1. **Transient Firestore failure inside `PaymentLedger._firebase_worker`:** A failing repo write in the background worker thread must be caught and logged while still calling `self._queue.task_done()` in `finally`, so the worker thread stays alive for subsequent updates and `stop_worker()` never hangs on `_queue.join()`. → Pinned by test in **Task 3**.
2. **`on_warnings` callback raising during `!pm`:** If replying with the `⚠️` warning in the payment channel fails after balances are already updated, `execute_batch` must catch and log the error so `UndoView` still stays live and clickable. → Pinned by test in **Task 4**.
3. **Firestore `update_log` or `write_log("manage", ...)` raising during Undo:** Balance reversals happen contiguously in memory first; a failing Firestore call on one undone record must be logged without aborting remaining reversals' logs or suppressing the Discord `"Undo has been executed!"` / `"All records have been undone!"` reply. → Pinned by test in **Task 4**.
4. **Order-independent eager-import guard tests across pytest collection:** Adding `tests/test_firebase_manager.py` and removing `sys.modules` teardown from `tests/test_discord_image_trigger.py` would load `firebase_manager` before alphabetically later tests (`test_session_store.py`, `test_split_math.py`). Running those two guard tests in a fresh subprocess makes them order-independent and stricter, while keeping `payment.pipeline` free of eager `firebase_manager`/`payment.payment_logic` imports preserves `test_backend_sessions.py`'s in-process guard. → Pinned by tests in **Task 1 & Task 5**.
5. **Reopening `InputView` on Edit after `payback` with float `PaymentDraft.amount`:** `UISource` must pass pre-swap `(ppl_to_pay, False, ppl_get_paid)` and coerce `amount` to `str(prev_draft.amount)` so `AmountModal`'s `TextInput.default` and `InputView.correct_input()` never break on float inputs. → Pinned by tests in **Task 4**.

---

## File Structure

| Action | Path | Responsibility |
|---|---|---|
| Modify | `src/firebase_manager.py` | Lazy, thread-safe `FirebaseManager` class + thin module-level facades; zero import-time side effects. |
| Create | `src/payment/__init__.py` | Empty/minimal package marker (zero side effects). |
| Create | `src/payment/models.py` | Dataclasses: `PaymentDraft`, `PreparedPayment`, `AppliedPayment`, `AcquireResult`, `BatchMetadata`, `ExecutionResult`. |
| Create | `src/payment/formatting.py` | Pure formatters: `build_reason_text`, `build_currency_text`, `record_to_text`, `format_balance_summary`, `format_confirmation`. |
| Create | `src/payment/currency.py` | `exchange_currency` (`timeout=15`) and `process_amount`. |
| Create | `src/payment/parsing.py` | Pure parsers: `IMAGE_EXTENSIONS`, `find_first_image_attachment`, `parse_optional_args`, `parse_payment_cmd`. |
| Create | `src/payment/router.py` | `SourceKind` (`"text" \| "image" \| "ui"`), pure `classify`, `extract_title_hint`. |
| Create | `src/payment/ledger.py` | `PaymentLedger` owning balances, user list, balance math, user CRUD, and explicit `start_worker`/`stop_worker`. |
| Create | `src/payment/sources/__init__.py` | Re-export `TextSource`, `UISource`. |
| Create | `src/payment/sources/text.py` | `TextSource` parsing single-line and multi-line `!pm` text (skipping empty post-strip line 1). |
| Create | `src/payment/sources/ui.py` | `UISource` managing `InputView` acquisition, cancel/timeout replies, and `prev_draft` re-entry. |
| Create | `src/payment/pipeline.py` | Shared `PaymentPipeline` (`prepare_drafts`, `execute_batch`, `run_pm_command`, `from_payment_ops`). |
| Modify | `src/payment/payment_logic.py` | Shrink to explicit runtime helpers (`init_payment_runtime`, `set_default_runtime`, `get_default_ledger`, `get_default_pipeline`), `start_receipt_image_flow`, and thin Discord command wrappers; delete `handle_multi_line_payment`, dead `show_payment_logs`, globals/thread startup, and bogus `payment_ui` import. |
| Modify | `src/session_service.py` | Use `get_firebase_manager().sessions_ref`, delegate apply/log/confirm/undo to `PaymentPipeline`, pass `source_message_id`, remove ~200 lines of duplicated confirmation/undo code. |
| Modify | `src/backend.py` | Store `ledger` and `payment_pipeline` on `app.state`; stop `app.state.ledger` in `lifespan`; forward `payment_pipeline` to `submit_session`. |
| Modify | `src/main.py` | Initialize runtime via `init_payment_runtime()` in `start_bot()`, pass `ledger`/`payment_pipeline` into `start_background_tasks` → `start_fastapi`, stop worker in `finally`. |
| Move & Modify | `documentation/database_structure.txt` → `docs/database_structure.txt` | Move to `docs/` and add `source_message_id (payment, optional): <integer>` under `logs`. |
| Move | `documentation/naming_conventions.txt` → `docs/naming_conventions.txt` | Move to `docs/` unchanged; remove empty `documentation/` directory. |
| Create / Modify | `tests/test_firebase_manager.py`, `tests/test_payment_foundation.py`, `tests/test_payment_ledger.py`, `tests/test_payment_pipeline.py`, `tests/test_discord_image_trigger.py`, `tests/test_backend_sessions.py`, `tests/test_session_store.py`, `tests/test_split_math.py` | Full unit and integration coverage with zero `sys.modules` reload hacks. |

---

### Task 1: Lazy `FirebaseManager` (`src/firebase_manager.py`)

**Files:**
- Modify: `src/firebase_manager.py`
- Modify: `src/session_service.py` (only `get_default_store()` line switching from `sessions_ref` global to `get_firebase_manager().sessions_ref`)
- Modify: `tests/test_session_store.py`, `tests/test_split_math.py` (harden eager-import checks to run in a clean subprocess so test collection order never causes false failures)
- Create: `tests/test_firebase_manager.py`

**Interfaces:**
- Consumes: `constants.FIREBASE_KEY`, `constants.FIREBASE_KEY_PATH`, `constants.TIMEZONE`
- Produces (`src/firebase_manager.py`):
  - `class FirebaseManager`:
    - `__init__(self, *, db=None) -> None`
    - Properties: `db`, `users_ref`, `logs_ref`, `bot_ref`, `bookkeeping_ref`, `sessions_ref`
    - `fetch_payment_list(self) -> dict`
    - `update_user_balance(self, name: str, amount: float, timestamp: datetime) -> None`
    - `get_payment_logs(self, n: int)`
    - `get_logs(self, n: int, command_type: str | None = "payment") -> list[dict]`
    - `write_bot_log(self) -> None`
    - `write_log(self, log_type: str, channel: str, entered_by: str, cmd: str, timestamp: datetime, **kwargs) -> firestore.DocumentReference`
    - `update_log(self, doc_ref: firestore.DocumentReference, **kwargs) -> None`
    - `create_user(self, name: str, timestamp: datetime) -> None`
    - `delete_user(self, name: str) -> None`
    - `add_bookkeeping_record(self, username: str, record_type: RecordType, category: str, name: str, amount: float, timestamp: datetime) -> firestore.DocumentReference`
    - `get_bookkeeping_records(self, n: int, record_type: RecordType | None = None, category: str | None = None) -> list[dict]`
  - `get_firebase_manager() -> FirebaseManager`
  - Thin module-level facade functions mirroring all 11 `FirebaseManager` methods above.

- [ ] **Step 1: Write failing tests in `tests/test_firebase_manager.py`**

```python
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


def test_firebase_manager_methods_with_injected_fake_db():
    import firebase_manager

    written_docs = []
    updated_docs = []
    user_docs = {"jaga": {"balance": 50.0}, "larry": {"balance": -50.0}}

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
            return [FakeDocSnap(k, v) for k, v in user_docs.items()]

        def document(self, doc_id):
            return FakeDocRef(self.name, doc_id)

        def add(self, data):
            ref = FakeDocRef(self.name, f"doc-{len(written_docs) + 1}")
            written_docs.append((self.name, dict(data), ref))
            return (None, ref)

    class FakeDB:
        def collection(self, name):
            return FakeCollection(name)

    mgr = firebase_manager.FirebaseManager(db=FakeDB())
    assert mgr.fetch_payment_list() == {"jaga": 50.0, "larry": -50.0}

    ts = datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc)
    log_ref = mgr.write_log(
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
    mgr.update_log(log_ref, cancelled=True)
    assert updated_docs == [(log_ref.id, {"cancelled": True})]

    mgr.create_user("tom", ts)
    assert user_docs["tom"]["balance"] == 0
    mgr.update_user_balance("tom", 12.5, ts)
    assert user_docs["tom"]["balance"] == 12.5
    mgr.delete_user("tom")
    assert "tom" not in user_docs
    with pytest.raises(ValueError, match="does not exist"):
        mgr.delete_user("tom")


def test_firebase_manager_lazy_init_is_thread_safe_and_reuses_existing_app(monkeypatch, tmp_path):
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_firebase_manager.py -v`
Expected: FAIL (eager import side effects and `FirebaseManager` / `get_firebase_manager` not defined).

- [ ] **Step 3: Implement `FirebaseManager` and thin facades in `src/firebase_manager.py`, update `src/session_service.py:get_default_store()`, and harden subprocess import guards**

- In `src/firebase_manager.py`:
  - Remove module-level `open(FIREBASE_KEY_PATH, "w")`, `credentials.Certificate(...)`, `firebase_admin.initialize_app(...)`, `db = firestore.client()`, and collection globals.
  - Implement `class FirebaseManager` with `__init__(self, *, db=None)`, `self._init_lock = threading.Lock()`, `_ensure_db(self)` (double-checked locking; writes `FIREBASE_KEY` to `FIREBASE_KEY_PATH` and calls `firebase_admin.initialize_app(credentials.Certificate(FIREBASE_KEY_PATH))` only when `not firebase_admin._apps`; caches `firestore.client()` in `self._db`), lazy properties `db`, `users_ref`, `logs_ref`, `bot_ref`, `bookkeeping_ref`, `sessions_ref`, and all 11 methods with identical Firestore schemas and return values.
  - Create `_default_manager = FirebaseManager()`, `get_firebase_manager() -> FirebaseManager`, and thin module-level wrapper functions for all 11 methods.
- In `src/session_service.py:get_default_store()`:
  - Replace `from firebase_manager import sessions_ref` with `from firebase_manager import get_firebase_manager` and pass `get_firebase_manager().sessions_ref` to `SessionStore(...)`.
- In `tests/test_session_store.py` and `tests/test_split_math.py`:
  - Update `test_session_store_does_not_import_firebase_manager` and `test_split_math_does_not_import_firebase_manager` to verify in a fresh `subprocess.run([sys.executable, "-c", ...])` with `PYTHONPATH=src` that importing `session_store` / `split_math` leaves `"firebase_manager" not in sys.modules`.
- In `tests/test_discord_image_trigger.py`:
  - Temporarily add `mod.get_firebase_manager = lambda: mod` inside `_make_fake_firebase_manager()` so existing tests stay green until Task 5 removes `_make_fake_firebase_manager()`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest -q`
Expected: All existing 95 tests + 3 new tests in `tests/test_firebase_manager.py` PASS (98 passed).

- [ ] **Step 5: Commit**

```bash
git add src/firebase_manager.py src/session_service.py tests/test_firebase_manager.py tests/test_session_store.py tests/test_split_math.py tests/test_discord_image_trigger.py
git commit -m "refactor: make FirebaseManager lazy with zero import-time side effects"
```

---

### Task 2: Pure Payment Foundation (`models`, `formatting`, `currency`, `parsing`, `router`)

**Files:**
- Create: `src/payment/__init__.py`
- Create: `src/payment/models.py`
- Create: `src/payment/formatting.py`
- Create: `src/payment/currency.py`
- Create: `src/payment/parsing.py`
- Create: `src/payment/router.py`
- Test: `tests/test_payment_foundation.py`

**Interfaces:**
- Consumes: `constants` (`EXCHANGE_RATE_ROUND_OFF_DP`, `OPEN_EXCHANGE_RATE_API_KEY`, `ROUND_OFF_DP`, `SUPPORTED_CURRENCY`, `UNIFIED_CURRENCY`, `USER_MAPPING`), `utils` (`B`, `I`, `amt_parser`, `get_mapped_name`, `is_valid_amount`)
- Produces:
  - `src/payment/models.py`:
    - `@dataclass class PaymentDraft(ppl_to_pay: str, operation_owe: bool, ppl_get_paid: str, amount: float, service_charge: bool, currency: str, reason: str)`
    - `@dataclass class PreparedPayment(draft: PaymentDraft | None, payers: str, payees: str, operation_text: str, actual_amount: float, reason_text: str, log_content: str)`
    - `@dataclass class AppliedPayment(draft: PaymentDraft | None, payers: str, payees: str, operation_text: str, actual_amount: float, reason_text: str, log_content: str, update: str, log_ref: Any = None)`
    - `@dataclass class AcquireResult(drafts: list[PaymentDraft], errors: list[str], allows_edit: bool, cancelled: bool = False, timed_out: bool = False)`
    - `@dataclass class BatchMetadata(author_id: int, author_name: str, channel_label: str, command_text: str, timestamp: datetime, source_message_id: int | None = None, allows_edit: bool = False, embed_image_url: str | None = None, extra_log_fields: dict[str, Any] = field(default_factory=dict))`
    - `@dataclass class ExecutionResult(applied: list[AppliedPayment], warnings: list[str], undo_task: asyncio.Task | None = None)`
  - `src/payment/formatting.py`:
    - `build_reason_text(reason: str) -> str`
    - `build_currency_text(currency: str, exchange_rate: float) -> str`
    - `record_to_text(author: str, payers: str, operation: str, payees: str, amount: float, reason: str, timestamp=None, currency: str = "", cancelled: bool = False) -> str`
    - `format_balance_summary(payment_records: Mapping[str, float], author_id: int | None = None) -> str`
    - `format_confirmation(applied: Sequence[AppliedPayment]) -> str`
  - `src/payment/currency.py`:
    - `exchange_currency(from_cur: str, amount: float) -> tuple[float, float]`
    - `process_amount(amount: float | str, currency: str, service_charge: bool, *, exchange_fn=exchange_currency) -> tuple[float, float]`
  - `src/payment/parsing.py`:
    - `IMAGE_EXTENSIONS: frozenset[str]` = `frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})`
    - `find_first_image_attachment(attachments) -> object | None`
    - `parse_optional_args(args: list[str]) -> tuple[bool, str, str] | Literal[False]`
    - `parse_payment_cmd(tokens: list[str], valid_users: Collection[str]) -> PaymentDraft | str`
  - `src/payment/router.py`:
    - `SourceKind = Literal["text", "image", "ui"]`
    - `classify(content: str, *, has_image: bool = False, prev_draft: PaymentDraft | None = None) -> SourceKind`
    - `extract_title_hint(content: str) -> str`

- [ ] **Step 1: Write failing tests in `tests/test_payment_foundation.py`**

```python
from types import SimpleNamespace
import pytest

from constants import USER_MAPPING
from payment.currency import exchange_currency, process_amount
from payment.formatting import (
    build_currency_text,
    build_reason_text,
    format_balance_summary,
    format_confirmation,
    record_to_text,
)
from payment.models import AppliedPayment, PaymentDraft
from payment.parsing import (
    IMAGE_EXTENSIONS,
    find_first_image_attachment,
    parse_optional_args,
    parse_payment_cmd,
)
from payment.router import classify, extract_title_hint


@pytest.mark.parametrize(
    ("content", "has_image", "has_prev", "expected"),
    [
        ("!pm", False, False, "ui"),
        ("!pm foo", False, False, "ui"),
        ("!pm", True, False, "image"),
        ("!pm dinner ichiran", True, False, "image"),
        ("!pm dinner at ichiran", True, False, "image"),
        ("!pm larry owe jaga 50 dinner", True, False, "text"),
        ("!pm\njaga owe larry 80", False, False, "text"),
        ("!pm\njaga owe larry 80", True, False, "text"),
        ("!pm\njaga owe larry 80\nlarry owe tom 20", False, False, "text"),
        ("!pm foo\njaga owe larry 80", False, False, "text"),
        ("!pm bad tokens here now", False, False, "text"),
        ("!pm jaga owe larry 80", False, True, "ui"),
        ("!pm", True, True, "ui"),
    ],
)
def test_classify_all_spec_cases(content, has_image, has_prev, expected):
    prev = (
        PaymentDraft("jaga", False, "larry", 10.0, False, "HKD", "")
        if has_prev
        else None
    )
    assert classify(content, has_image=has_image, prev_draft=prev) == expected


def test_extract_title_hint():
    assert extract_title_hint("!pm") == ""
    assert extract_title_hint("!pm   ") == ""
    assert extract_title_hint("!pm dinner ichiran") == "dinner ichiran"
    assert extract_title_hint("!pm   dinner   ") == "dinner"


def test_parse_payment_cmd_valid_and_invalid():
    users = ["jaga", "larry", "741"]
    draft = parse_payment_cmd(
        ["jaga,larry", "paid", "741", "100/2", "-jpy", "sc", "ramen", "night"], users
    )
    assert draft == PaymentDraft(
        ppl_to_pay="jaga,larry",
        operation_owe=False,
        ppl_get_paid="741",
        amount=50.0,
        service_charge=True,
        currency="JPY",
        reason="ramen night",
    )
    assert parse_payment_cmd(["ghost", "owe", "larry", "10"], users) == "Invalid input for provider!"
    assert parse_payment_cmd(["jaga", "steal", "larry", "10"], users) == "Invalid payment operation!"
    assert parse_payment_cmd(["jaga", "owe", "ghost", "10"], users) == "Invalid input for receiver!"
    assert parse_payment_cmd(["jaga,larry", "owe", "jaga", "10"], users) == "Invalid input: one cannot owe himself!"
    assert parse_payment_cmd(["jaga", "owe", "larry", "10/0"], users) == "Invalid amount: Don't divide zero la..."
    assert parse_payment_cmd(["jaga", "owe", "larry", "0"], users) == "Invalid amount: amount cannot be zero!"
    assert parse_payment_cmd(["jaga", "owe", "larry", "10", "-ZZZ"], users) == "Invalid currency!"
    assert parse_optional_args(["sc", "-JPY", "dinner"]) == (True, "JPY", "dinner")


def test_find_first_image_attachment():
    assert IMAGE_EXTENSIONS == frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
    pdf = SimpleNamespace(content_type="application/pdf", filename="a.png")
    oct_jpg = SimpleNamespace(content_type="application/octet-stream", filename="bill.JPG")
    png = SimpleNamespace(content_type="image/png; charset=utf-8", filename="x.bin")
    assert find_first_image_attachment([pdf, oct_jpg, png]) is oct_jpg
    assert find_first_image_attachment([pdf]) is None


def test_currency_exchange_and_process_amount(monkeypatch):
    assert exchange_currency("HKD", 50.0) == (50.0, 1.0)
    captured = {}

    class FakeResp:
        def json(self):
            return {"rates": {"HKD": 7.8, "JPY": 156.0}}

    def fake_get(url, *, headers=None, timeout=None):
        captured["timeout"] = timeout
        return FakeResp()

    monkeypatch.setattr("payment.currency.requests.get", fake_get)
    converted, rate = exchange_currency("JPY", 100.0)
    assert captured["timeout"] == 15
    assert rate == 0.05
    assert converted == pytest.approx(5.0)
    assert process_amount(100.0, "JPY", True, exchange_fn=lambda c, a: (a * 0.05, 0.05)) == (5.5, 0.05)


def test_formatting_helpers_and_confirmation_single_vs_multi():
    assert build_reason_text("") == ""
    assert build_reason_text("lunch") == " (lunch)"
    assert build_reason_text("(lunch)") == " (lunch)"
    assert build_currency_text("HKD", 1.0) == ""
    assert build_currency_text("JPY", 0.05) == " [JPY(1) -> HKD(0.05)]"
    assert "jaga: larry owe jaga $50.0" in record_to_text("jaga", "larry", "owe", "jaga", 50.0, "")

    summary = format_balance_summary({"jaga": 50.0, "larry": -50.0, "741": 0.0}, author_id=int(USER_MAPPING["jaga"]))
    assert "> ### **jaga** should receive *$50.0*" in summary or "> ### **jaga** should receive $*50.0*" in summary
    bad = format_balance_summary({"jaga": 10.0, "larry": -5.0})
    assert "Sum of payments is not zero" in bad and "jaga" in bad

    a1 = AppliedPayment(None, "larry", "jaga", "owe", 50.0, "", "jaga: larry owe jaga $50.0", "-# diff1\n")
    a2 = AppliedPayment(None, "741", "jaga", "owe", 20.0, "", "jaga: 741 owe jaga $20.0", "-# diff2\n")
    single = format_confirmation([a1])
    assert "-# Updated records:\n-# diff1\n" in single
    assert f"<@{USER_MAPPING['larry']}> <@{USER_MAPPING['jaga']}>" in single

    multi = format_confirmation([a1, a2])
    assert "-# Updated:\n-# diff1\n" in multi and "-# Updated:\n-# diff2\n" in multi
    # Order-preserving deduplicated mentions: larry, jaga, 741 (jaga appears once)
    mention_line = multi.splitlines()[-1]
    assert mention_line == f"-# <@{USER_MAPPING['larry']}> <@{USER_MAPPING['jaga']}> <@{USER_MAPPING['741']}>"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_payment_foundation.py -v`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement `src/payment/{__init__,models,formatting,currency,parsing,router}.py`**

- `src/payment/__init__.py`: empty file (no eager imports).
- `src/payment/models.py`: implement the 6 dataclasses in the Interfaces block.
- `src/payment/formatting.py`: port `build_reason_text`, `build_currency_text`, `record_to_text`, `format_balance_summary` (exact logic of `payment_logic.show_payment_record`, including author highlight `> ###` and non-zero sum breakdown), and `format_confirmation` (`N == 1`: `` `{log_content}`{mentions}\n-# Updated records:\n{update} ``; `N > 1`: `` `{log_content}`\n-# Updated:\n{update} `` joined by `"\n\n"` + `{mentions}`; order-preserving deduplicated mentions via `USER_MAPPING`).
- `src/payment/currency.py`: port `exchange_currency` (`timeout=15`) and `process_amount(amount, currency, service_charge, *, exchange_fn=exchange_currency)`.
- `src/payment/parsing.py`: port `IMAGE_EXTENSIONS`, `find_first_image_attachment`, `parse_optional_args`, and `parse_payment_cmd(tokens, valid_users) -> PaymentDraft | str` (importing `amt_parser, is_valid_amount` directly from `utils`).
- `src/payment/router.py`: implement `classify(content, *, has_image=False, prev_draft=None)` per Spec §7.4 and `extract_title_hint(content)` (`parts = content.split(maxsplit=1); return parts[1].strip() if len(parts) > 1 else ""`).

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_payment_foundation.py -v`
Expected: PASS (all tests in `tests/test_payment_foundation.py`).

- [ ] **Step 5: Commit**

```bash
git add src/payment/__init__.py src/payment/models.py src/payment/formatting.py src/payment/currency.py src/payment/parsing.py src/payment/router.py tests/test_payment_foundation.py
git commit -m "feat(payment): add pure payment models, formatting, currency, parsing, and router"
```

---

### Task 3: Stateful `PaymentLedger` (`src/payment/ledger.py`)

**Files:**
- Create: `src/payment/ledger.py`
- Test: `tests/test_payment_ledger.py`

**Interfaces:**
- Consumes: `payment.formatting.format_balance_summary`, `constants.ROUND_OFF_DP`, `utils.B`, lazy `firebase_manager.get_firebase_manager` (imported inside `_get_repo()` only)
- Produces (`src/payment/ledger.py`):
  - `class PaymentLedger`:
    - `__init__(self, repo=None, *, initial_records: Mapping[str, float] | None = None) -> None`
    - `@property def records(self) -> dict[str, float]` (shallow copy)
    - `@property def users(self) -> list[str]` (dynamic `list(self._payment_records.keys())`)
    - `load(self) -> dict[str, float]`
    - `refetch(self) -> dict[str, float]`
    - `start_worker(self) -> None`
    - `stop_worker(self, timeout: float | None = None) -> None`
    - `format_records(self, author_id: int | None = None) -> str`
    - `apply_transfer(self, ppl_to_pay: str, ppl_get_paid: str, amount: float, timestamp: datetime) -> str`
    - `create_user(self, name: str, timestamp: datetime) -> tuple[bool, str]`
    - `delete_user(self, name: str) -> tuple[bool, str]`

- [ ] **Step 1: Write failing tests in `tests/test_payment_ledger.py`**

```python
import threading
from datetime import datetime, timezone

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
    # stop_worker is a safe no-op when never started
    ledger.stop_worker(timeout=1.0)


def test_apply_transfer_math_diff_prose_and_missing_user():
    ts = datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc)
    ledger = PaymentLedger(repo=FakeLedgerRepo(), initial_records={"jaga": 0.0, "larry": 0.0, "741": 0.0})

    diff1 = ledger.apply_transfer("larry,741", "jaga", 25.5, ts)
    assert ledger.records == {"jaga": 51.0, "larry": -25.5, "741": -25.5}
    assert "(new record)" in diff1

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
    ok_dup, dup_msg = ledger.create_user("tom", ts)
    assert not ok_dup and "already exists" in dup_msg

    # First payment triggers transient error in repo; second must still flush without hanging stop_worker
    ledger.apply_transfer("larry", "jaga", 10.0, ts)
    ok_debt, debt_msg = ledger.delete_user("larry")
    assert not ok_debt and "has debts" in debt_msg

    ok_del, del_msg = ledger.delete_user("tom")
    assert ok_del and "Person tom deleted!" in del_msg
    ok_missing, missing_msg = ledger.delete_user("tom")
    assert not ok_missing and "does not exist" in missing_msg

    ledger.stop_worker(timeout=2.0)
    ledger.stop_worker(timeout=2.0)  # idempotent
    assert ("create", "tom", ts) in repo.events
    assert ("delete", "tom") in repo.events
    # At least the second balance update (jaga) succeeded after the transient first-payment failure
    assert any(e[0] == "payment" and e[1] == "jaga" and e[2] == 10.0 for e in repo.events)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_payment_ledger.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'payment.ledger'`.

- [ ] **Step 3: Implement `PaymentLedger` in `src/payment/ledger.py`**

Implement `PaymentLedger` matching the Interfaces block:
- Keep exact `owe(...)` diff-prose branches and `ROUND_OFF_DP` math from `payment_logic.payment_handling`.
- In `_firebase_worker()`, wrap each task execution in `try ... except Exception: logger.exception(...) finally: self._queue.task_done()` so transient Firestore failures never kill the worker thread or hang `stop_worker()`.
- `create_user` returns `(True, f"### Person {name} created!\n{self.format_records()}")` on success or `(False, f"**Failed to create {name}!**\nPerson already exists.")` on duplicate.
- `delete_user` returns `(True, f"### Person {name} deleted!\n{self.format_records()}")` on success, `(False, f"**Failed to delete {name}!**\nPerson does not exist.")` if missing, or `(False, f"**Failed to delete {name}!**\nPerson has debts, cannot be deleted.")` if non-zero.
- `_get_repo()` lazily imports `get_firebase_manager` from `firebase_manager` only when `self._repo is None`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_payment_ledger.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/payment/ledger.py tests/test_payment_ledger.py
git commit -m "feat(payment): encapsulate balances and worker lifecycle in PaymentLedger"
```

---

### Task 4: Input Sources & Unified `PaymentPipeline` (`src/payment/sources/`, `src/payment/pipeline.py`)

**Files:**
- Create: `src/payment/sources/__init__.py`
- Create: `src/payment/sources/text.py`
- Create: `src/payment/sources/ui.py`
- Create: `src/payment/pipeline.py`
- Test: `tests/test_payment_pipeline.py`

**Interfaces:**
- Consumes: `payment.models.*`, `payment.formatting.*`, `payment.currency.*`, `payment.parsing.*`, `payment.router.*`, `payment.ledger.PaymentLedger`, `payment.payment_ui` (`InputView`, `UndoView`), `constants` (`LOG_CHANNEL_ID`, `TIMEZONE`), `utils` (`B`, `channel_to_text`)
- Produces:
  - `src/payment/sources/text.py`: `class TextSource(ledger)` with `async def acquire(self, ctx, *, prev_draft: PaymentDraft | None = None) -> AcquireResult`
  - `src/payment/sources/ui.py`: `class UISource(ledger, *, input_view_cls=InputView)` with `async def acquire(self, ctx, *, prev_draft: PaymentDraft | None = None) -> AcquireResult`
  - `src/payment/sources/__init__.py`: exports `TextSource`, `UISource`
  - `src/payment/pipeline.py`:
    - `class PaymentPipeline`:
      - `__init__(self, ledger, log_store, *, exchange_fn=exchange_currency, undo_view_cls=UndoView, input_view_cls=InputView, task_tracker=None) -> None`
      - `@classmethod def from_payment_ops(cls, payment_ops, *, task_tracker=None) -> PaymentPipeline`
      - `@property def users(self) -> list[str]`
      - `async def prepare_drafts(self, drafts: Sequence[PaymentDraft], *, author_name: str) -> list[PreparedPayment]`
      - `async def execute_batch(self, prepared: Sequence[PreparedPayment], meta: BatchMetadata, *, bot, edit_message=None, reply_to: tuple[int, int | None] | None = None, wait_for_undo: bool = True, on_edit=None, on_applied=None, on_warnings=None) -> ExecutionResult`
      - `async def run_pm_command(self, bot, ctx, *, prev_draft: PaymentDraft | None = None, receipt_starter=None) -> None`

- [ ] **Step 1: Write failing tests in `tests/test_payment_pipeline.py`**

Write tests covering every behavior pinned by Spec §7.4, §7.5, §9, and Review Focus items 2, 3, and 5:
1. `test_text_source_newline_after_pm_and_partial_errors`:
   - `!pm\njaga owe larry 80` → 1 draft, `errors == []`, `allows_edit is False`.
   - `!pm foo\n\njaga owe larry 80\nbad owe larry 10` → 1 draft (`jaga owe larry 80`), 2 errors starting with `"-# Line 1:"` and `"-# Line 4:"`.
2. `test_ui_source_cancel_timeout_and_prev_draft_str_coercion`:
   - Fake `InputView` captures init args; verifies `prev_draft = PaymentDraft("jaga", False, "larry", 10.5, True, "JPY", "ramen")` passes `pay_text="jaga"`, `owe=False`, `paid_text="larry"`, `amount="10.5"` (`isinstance(..., str)`!), `service_charge=True`, `currency="JPY"`, `reason="ramen"`.
   - Cancel → `AcquireResult(drafts=[], errors=[], allows_edit=True, cancelled=True)`.
   - Timeout (`finished=False, cancelled=False`) → replies `B(f"> Input closed. <@{ctx.author.id}> bro gone where?")` on `menu.message` and returns `timed_out=True`.
   - Submit → returns 1 `PaymentDraft` with `amount` coerced to `float` and `allows_edit=True`.
3. `test_pipeline_single_line_text_apply_log_and_undo`:
   - Runs `run_pm_command` on `"!pm larry owe jaga 50 lunch"`.
   - Verifies balance updated (`larry=-50`, `jaga=50`), Firestore `write_log` called with `source_message_id=ctx.message.id` (`int`), `command="!pm larry owe jaga 50 lunch"`, `cancelled=False`, confirmation edited onto `response_msg` with `content=None`, `show_edit_btn=False`, `LOG_CHANNEL_ID` received 1 line.
   - Triggering Undo reverses balances to `0.0`, calls `update_log(ref, cancelled=True)`, sends `__UNDO__` to `LOG_CHANNEL_ID`, writes `"manage"` undo log, replies `B("Undo has been executed!")`.
4. `test_pipeline_multiline_partial_error_and_reverse_order_undo`:
   - Runs `run_pm_command` on `"!pm bad\nlarry owe jaga 30\n741 owe jaga 20"`.
   - Verifies partial-error reply sent, both valid lines applied, both Firestore logs store `source_message_id=ctx.message.id` and `command=ctx.message.content`, `edit_message.edit` called with `content=None`.
   - Triggering Undo reverses in reverse order (`jaga->741 20`, then `jaga->larry 30`), marks both logs cancelled in reverse order, replies `B("All records have been undone!")`.
5. `test_pipeline_ui_payback_edit_reopens_as_entered_not_swapped`:
   - First UI submit enters `jaga` `pay back` (`owe=False`) `larry` `10.0`.
   - Verify balance mutated as post-swap (`larry=-10`, `jaga=10`), `log_content` says `jaga pay back larry $10.0`, and `show_edit_btn=True`.
   - Trigger `undo=True, edit=True` on first `UndoView`; second `InputView` cancels.
   - Assert second `InputView` received pre-swap `pay_text="jaga"`, `owe=False`, `paid_text="larry"`, `amount="10.0"` (`str`), and balances returned to `0.0`.
6. `test_pipeline_pm_warning_reply_before_undo_wait_and_survives_warning_or_undo_log_failure`:
   - Force `LOG_CHANNEL_ID` send (and in a second sub-case `write_log`) to raise during `!pm`.
   - Assert `ctx.reply` received `"⚠️"` warning **before** `undo_view.wait()` unblocks, and triggering Undo afterward still reverses balances and replies `B("Undo has been executed!")`.
   - Also test: if `on_warnings` itself raises, `UndoView` still runs; and if `update_log` raises during Undo, balances still reverse contiguously and `"Undo has been executed!"` reply is still sent.
7. `test_pipeline_non_blocking_web_execute_batch_with_reply_fallback_and_image_embed`:
   - Calls `execute_batch(..., reply_to=(PAYMENT_CHANNEL_ID, 555), wait_for_undo=False)` with `embed_image_url="https://cdn.example/r.png"` and `extra_log_fields={"sessionId": "sess-1"}`.
   - Verifies immediate return with `undo_task`, `source_message_id=555` + `sessionId="sess-1"` in `write_log`, `embed_text.image.url == "https://cdn.example/r.png"`, fallback to `channel.send` on `discord.NotFound`, and background undo working when triggered.
8. `test_pipeline_routes_pm_with_image_to_receipt_starter_and_inline_text_with_image_to_text`:
   - `!pm dinner` + image attachment invokes `receipt_starter(ctx, att, "dinner")` and does not touch ledger.
   - `!pm larry owe jaga 50` + image attachment applies text payment, stores `source_message_id=ctx.message.id`, and does NOT call `receipt_starter`.

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_payment_pipeline.py -v`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement `src/payment/sources/{__init__,text,ui}.py` and `src/payment/pipeline.py`**

Implement each module strictly per Spec §7.4 and §7.5:
- Keep `pipeline.py` free of top-level `firebase_manager` and `payment.payment_logic` imports.
- In `execute_batch`:
  1. Contiguous synchronous `self.ledger.apply_transfer(...)` loop; immediately call `on_applied()` if provided.
  2. Non-blocking `asyncio.to_thread(self.log_store.write_log, ...)` per applied item (fault-isolated into `warnings`).
  3. Build `UndoView` with `format_confirmation(applied)` and optional `embed_image_url`.
  4. Deliver via `edit_message.edit(content=None, ...)` or `reply_to=(channel_id, message_id)` with `channel.send(...)` fallback (fault-isolated when `reply_to` is used).
  5. Post `item.log_content` lines to `LOG_CHANNEL_ID` via `_get_or_fetch_channel` (fault-isolated with exact `"Balances were recorded, but sending audit logs to the Discord log channel failed."` warning).
  6. If `warnings` and `on_warnings`: call `await on_warnings(list(dict.fromkeys(warnings)))` wrapped in `try/except Exception` **before** Step 7.
  7. Run `_watch_undo_view()` inline (`wait_for_undo=True`) or via `task_tracker` (`wait_for_undo=False`). In Undo/Edit: reverse balances contiguously in memory first, then wrap per-item `update_log`, `log_channel.send`, and manage `write_log` in `try/except Exception` (logged with `logger.exception`) so one failing log call never prevents remaining cleanups or the Discord undo reply.
- Implement `PaymentPipeline.from_payment_ops(payment_ops, *, task_tracker=None)` wrapping a `payment_ops` dict/SimpleNamespace into lightweight `_PaymentOpsLedgerAdapter` and `_PaymentOpsLogStoreAdapter`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_payment_pipeline.py -v`
Expected: PASS (all tests in `tests/test_payment_pipeline.py`).

- [ ] **Step 5: Commit**

```bash
git add src/payment/sources/__init__.py src/payment/sources/text.py src/payment/sources/ui.py src/payment/pipeline.py tests/test_payment_pipeline.py
git commit -m "feat(payment): add TextSource, UISource, and unified PaymentPipeline"
```

---

### Task 5: Wire Runtime Lifecycle & Shrink `payment_logic.py`, `session_service.py`, `backend.py`, `main.py`

**Files:**
- Modify: `src/payment/payment_logic.py`
- Modify: `src/session_service.py`
- Modify: `src/backend.py`
- Modify: `src/main.py`
- Modify: `tests/test_discord_image_trigger.py`
- Modify: `tests/test_backend_sessions.py`

**Interfaces:**
- Consumes: `FirebaseManager`/`get_firebase_manager` (Task 1), `payment.models`/`formatting`/`currency`/`parsing` (Task 2), `PaymentLedger` (Task 3), `PaymentPipeline` (Task 4)
- Produces:
  - `src/payment/payment_logic.py`:
    - `init_payment_runtime() -> tuple[PaymentLedger, PaymentPipeline]`
    - `set_default_runtime(ledger: PaymentLedger | None, pipeline: PaymentPipeline | None) -> None`
    - `get_default_ledger() -> PaymentLedger` (raises `RuntimeError` if uninitialized)
    - `get_default_pipeline() -> PaymentPipeline` (raises `RuntimeError` if uninitialized)
    - `start_receipt_image_flow(message, attachment, title_hint: str, *, users: list[str] | None = None) -> None`
    - `payment_system(bot, message, prev_input=None) -> None`
    - `show_payment_record(author_id=None) -> str`, `refetch_payment_record() -> None`, `show_logs(message: list[str]) -> str`, `create_user(bot, message) -> str`, `delete_user(bot, message) -> str`
    - Re-exports: `IMAGE_EXTENSIONS`, `find_first_image_attachment`, `exchange_currency`
  - `src/session_service.py`:
    - `submit_session(body: dict, bot: Any, store: SessionStore, event_bus: SessionEventBus, *, payment_ops: Any = None, payment_pipeline: Any = None) -> dict`
  - `src/backend.py`:
    - `configure_app(target_app, *, bot=None, store=None, event_bus=None, payment_ops=None, payment_pipeline=None, ledger=None, frontend_dir=None) -> FastAPI`
    - `start_fastapi(bot=None, *, ledger=None, payment_pipeline=None) -> None`
  - `src/main.py`:
    - `start_background_tasks(bot, *, ledger=None, payment_pipeline=None) -> None`

- [ ] **Step 1: Update `tests/test_discord_image_trigger.py` and add new wiring tests in `tests/test_backend_sessions.py`**

- In `tests/test_discord_image_trigger.py`:
  - Remove `_ISOLATED_MODULES`, `_make_fake_firebase_manager()`, and `isolated_bot_modules` (`sys.modules` pop/reload hack).
  - Replace with a clean fixture `payment_runtime` that imports `payment.payment_logic` and `main` directly, builds `PaymentLedger(initial_records={"jaga": 0.0, "larry": 0.0, "741": 0.0})` + a fake log store + `PaymentPipeline(...)`, registers them via `set_default_runtime(ledger, pipeline)`, and resets via `set_default_runtime(None, None)` in teardown.
  - Keep all existing test scenarios (image attachment detection, bare `!pm` + image, unmapped author, title hint, missing `APP_PUBLIC_URL`, full inline `!pm` + image, `start_background_tasks` idempotency, `exchange_currency` timeout) AND add tests verifying:
    - `get_default_ledger()` and `get_default_pipeline()` raise `RuntimeError` when runtime is unset.
    - `payment_logic` does not import `amt_parser` or `is_valid_amount` from `payment_ui` (AST or source check).
    - Importing `payment.payment_logic` and `main` in a fresh subprocess spawns zero extra threads and creates no Firebase key file.
- In `tests/test_backend_sessions.py`:
  - In `test_submit_valid_non_hkd_posts_discord_embed_and_rejects_second_submit`, assert `entry["kwargs"]["source_message_id"] == 1455212140129685574` for each payment log.
  - Add `test_submit_session_with_real_payment_pipeline_and_ledger`: exercises `submit_session(..., payment_pipeline=pipeline)` backed by a real `PaymentLedger` and fake log store, verifying balances update, `source_message_id` and `sessionId` are written, and background Undo reverses balances cleanly.
  - Add `test_backend_lifespan_stops_configured_ledger`: configures `backend.app` with a fake ledger implementing `stop_worker()`, enters/exits `TestClient(backend.app)`, and asserts `stop_worker()` was called once.

- [ ] **Step 2: Run targeted tests to verify new assertions fail before wiring changes**

Run: `uv run pytest tests/test_discord_image_trigger.py tests/test_backend_sessions.py -q`
Expected: FAIL (`set_default_runtime`, `payment_pipeline`, `source_message_id`, etc. not yet wired).

- [ ] **Step 3: Refactor `src/payment/payment_logic.py`, `src/session_service.py`, `src/backend.py`, and `src/main.py`**

- **`src/payment/payment_logic.py`:**
  - Delete `handle_multi_line_payment`, dead `show_payment_logs`, module-level `payment_records`/`user_list`/`firebase_queue`/`payment_thread`, and `from payment.payment_ui import ... amt_parser, is_valid_amount`.
  - Implement `_default_ledger`, `_default_pipeline`, `init_payment_runtime()`, `set_default_runtime(ledger, pipeline)`, `get_default_ledger()` (raises `RuntimeError`), `get_default_pipeline()` (raises `RuntimeError`).
  - Keep `start_receipt_image_flow(message, attachment, title_hint, *, users=None)` defaulting `users` to `get_default_ledger().users`.
  - Implement thin `payment_system(bot, message, prev_input=None)` (converting legacy dict `prev_input` to `PaymentDraft` if given, then calling `get_default_pipeline().run_pm_command(bot, message, prev_draft=prev_draft, receipt_starter=start_receipt_image_flow)`), plus `show_payment_record`, `refetch_payment_record`, `show_logs`, `create_user`, `delete_user`.
- **`src/session_service.py`:**
  - Delete `_default_build_reason_text`, `_default_build_currency_text`, `_post_discord_confirmation_and_schedule_undo`, and `_resolve_payment_ops` (replaced by resolving `payment_pipeline` → `PaymentPipeline.from_payment_ops(payment_ops, task_tracker=track_background_task)` → lazy `get_default_pipeline()`).
  - In `submit_session`: build `list[PreparedPayment]` from `split_result.records` using `payment.formatting.build_reason_text` and `build_currency_text`; parse `source_message_id` (`int(raw_msg_id)` guarded with `try/except (TypeError, ValueError)`); build `BatchMetadata(..., source_message_id=source_message_id, embed_image_url=session_doc.get("imageUrl"), extra_log_fields={"sessionId": session_id})`; invoke `pipeline.execute_batch(..., bot=bot, reply_to=(channel_id, source_message_id), wait_for_undo=False, on_applied=mark_applied)`.
  - Preserve `test_no_eager_firebase_or_payment_logic_imports` (keep `from payment.payment_logic import get_default_pipeline` lazy inside the fallback branch only).
- **`src/backend.py`:**
  - Add optional `ledger=None, payment_pipeline=None` to `configure_app` and `start_fastapi`; store on `app.state`.
  - In `lifespan`: call `ledger.stop_worker()` when `getattr(target_app.state, "ledger", None)` is not `None` (remove `sys.modules["payment.payment_logic"]` probe).
  - In `submit_session_endpoint`: forward `payment_pipeline=getattr(request.app.state, "payment_pipeline", None)` alongside `payment_ops`.
- **`src/main.py`:**
  - Update `start_background_tasks(bot, *, ledger=None, payment_pipeline=None)` to pass `ledger`/`payment_pipeline` into `start_fastapi` when provided (keeping zero-extra-arg call shape `start_fastapi(bot)` when both are `None` so existing `test_start_background_tasks_idempotent_on_reconnect` assertions remain exact).
  - Inside `start_bot()`: call `ledger, pipeline = init_payment_runtime()` before `bot.run(BOT_KEY)`, pass them in `on_ready()` → `start_background_tasks(bot, ledger=ledger, payment_pipeline=pipeline)`, and call `ledger.stop_worker()` in a `try ... finally` block around `bot.run(BOT_KEY)`.

- [ ] **Step 4: Run full test suite to verify everything passes**

Run: `uv run pytest -v`
Expected: ALL tests PASS (including `test_no_eager_firebase_or_payment_logic_imports`, `test_split_math_does_not_import_firebase_manager`, `test_session_store_does_not_import_firebase_manager`, and all new tests).

- [ ] **Step 5: Commit**

```bash
git add src/payment/payment_logic.py src/session_service.py src/backend.py src/main.py tests/test_discord_image_trigger.py tests/test_backend_sessions.py
git commit -m "refactor: wire unified PaymentPipeline and PaymentLedger lifecycle across bot and backend"
```

---

### Task 6: Relocate `documentation/*.txt` to `docs/`, Update `database_structure.txt`, and Full Verification

**Files:**
- Move: `documentation/database_structure.txt` → `docs/database_structure.txt`
- Move: `documentation/naming_conventions.txt` → `docs/naming_conventions.txt`
- Modify: `docs/database_structure.txt`

**Interfaces:**
- Consumes: Firestore `logs` schema implemented in Tasks 4 & 5 (`source_message_id: int` optional field).
- Produces: Consolidated `docs/` directory containing `database_structure.txt` (updated) and `naming_conventions.txt` (unchanged), with empty `documentation/` directory removed.

- [ ] **Step 1: Move both files from `documentation/` to `docs/`**

```bash
git mv documentation/database_structure.txt docs/database_structure.txt
git mv documentation/naming_conventions.txt docs/naming_conventions.txt
```

Verify `documentation/` directory is gone (`test ! -d documentation`).

- [ ] **Step 2: Update `docs/database_structure.txt`**

Under `logs (collection)` → `logId (document)`, directly after `├── sessionId (payment, optional): <uuid string>`, add:
```text
│   ├── source_message_id (payment, optional): <integer>
```
Leave `docs/naming_conventions.txt` untouched.

- [ ] **Step 3: Run full verification suite**

Run all checks:
1. `uv run pytest -v` → Expected: 100% PASS, 0 failures.
2. `node --test tests/test_frontend_math.mjs` → Expected: 100% PASS.
3. Import-side-effect smoke check (with dummy test env vars in a clean subprocess):
   ```bash
   BOT_KEY=x PAYMENT_CHANNEL_ID=1 LOG_CHANNEL_ID=2 PROJECT_ID=p PRIVATE_KEY_ID=k PRIVATE_KEY=pk CLIENT_EMAIL=e CLIENT_ID=c CLIENT_X509_CERT_URL=u PYTHONPATH=src uv run python -c "import threading, firebase_admin, firebase_manager, payment.ledger, payment.pipeline, payment.payment_logic, main; assert not firebase_admin._apps; assert threading.active_count() == 1; print('OK')"
   ```
   Expected: prints `OK` with exit code 0 and creates no `discord-payment-bot-firebase-adminsdk.json` file.
4. `test ! -d documentation && test -f docs/database_structure.txt && test -f docs/naming_conventions.txt` → Expected: exit code 0.

- [ ] **Step 4: Commit**

```bash
git add docs/database_structure.txt docs/naming_conventions.txt
git commit -m "docs: move documentation txt files into docs/ and document source_message_id"
```
