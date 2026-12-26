# Payment Pipeline & Stateful Boundary Refactor — Design Spec

**Date:** 2026-12-26
**Status:** Approved
**Related Issues:** Supersedes [#5 — Payment Input Refactor](https://github.com/Jaga7419487/DiscordPaymentBot/issues/5) (updated for PR #6 / Issue #3) and addresses the concrete stateful-encapsulation slice of [#4 — Refactor codebase to class-based structure](https://github.com/Jaga7419487/DiscordPaymentBot/issues/4).

---

## 1. Intent & Why

The codebase has two compounding maintenance problems concentrated in the payment subsystem (~40% of `src/` lives in `src/payment/payment_logic.py` and `src/session_service.py`):

1. **Three duplicated apply → log → confirm → undo flows with drifting behavior:**
   - `payment_system` (`src/payment/payment_logic.py`) for single-line `!pm` text and Discord `InputView` UI.
   - `handle_multi_line_payment` (`src/payment/payment_logic.py`) for multi-line `!pm` text.
   - `submit_session` + `_post_discord_confirmation_and_schedule_undo` (`src/session_service.py`) for the PR #6 web receipt splitter.
   Drift already exists across them (e.g., `asyncio.to_thread` wrapping, `LOG_CHANNEL_ID` fault isolation, `command` field values, clearing `"Processing..."`, and background vs. inline `UndoView.wait()`).
2. **Import-time side effects and module-level mutable globals:**
   - `src/firebase_manager.py` writes `FIREBASE_KEY_PATH` to disk and calls `firebase_admin.initialize_app` + `firestore.client()` at import time.
   - `src/payment/payment_logic.py` fetches Firestore balances, stores mutable globals (`payment_records`, `user_list`, `firebase_queue`), and starts a non-daemon `payment_thread` at import time.
   - This forced workarounds across the repo: `_resolve_payment_ops` in `src/session_service.py`, `sys.modules` probing in `src/backend.py` lifespan shutdown, and a `sys.modules`-wiping `isolated_bot_modules` fixture in `tests/test_discord_image_trigger.py`.

Additionally, two concrete `!pm` bugs exist today:
- **Edit after `payback` swaps parties:** `parse_payment` swaps `ppl_to_pay`/`ppl_get_paid` for ledger accounting, and `payment_system` passes those post-swap names back into `prev_input` with the original `operation_owe=False`, reopening `A payback B` as `B pay back A`.
- **Newline immediately after `!pm`:** `!pm\njaga owe larry 80` enters `handle_multi_line_payment`, strips `!pm` from line 1 leaving `[]`, and emits a spurious `-# Line 1: Invalid format` error.

Finally, payment logs do not yet persist `source_message_id` — which is especially important for receipt-split submissions because Firestore `sessions` documents are deleted after 2 hours (`SESSION_TTL_SECONDS`) while `logs` documents are permanent.

The goal is **keeping the codebase clean, unified, and naturally testable** without over-engineering stateless modules or breaking any PR #6 functionality.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- **Eliminate import-time side effects** in `src/firebase_manager.py` and `src/payment/`: importing them must never touch disk, initialize `firebase_admin`, query Firestore, or spawn threads.
- **Encapsulate mutable ledger state and worker lifecycle** in a `PaymentLedger` class with explicit `load()`, `start_worker()`, and `stop_worker()` wired at bot startup and FastAPI lifespan shutdown.
- **Unify post-acquire execution** in one `PaymentPipeline` shared by `!pm` single-line text, `!pm` multi-line text, `!pm` Discord UI, and `session_service.submit_session` (web receipt splits).
- **Cleanly route `!pm` inputs** via a pure `classify()` function returning `"text" | "image" | "ui"`, preserving PR #6's `!pm [<=3-word title]` + image trigger while fixing `!pm\n<payment>` handling.
- **Fix the payback-edit party swap bug** by separating `PaymentDraft` (as entered) from `AppliedPayment` (post-FX, post-surcharge, post-swap) and reopening Edit from `AppliedPayment.draft`.
- **Persist `source_message_id` (`int`)** on every Firestore payment log (text, UI, and web receipt splits) without adding a `batches` collection or persisting expiring Discord CDN URLs.
- **Improve code hygiene and testability:** remove `handle_multi_line_payment`, fix `payment_logic.py` importing `amt_parser`/`is_valid_amount` from `payment_ui` instead of `utils`, remove dead `show_payment_logs`, simplify `tests/test_discord_image_trigger.py` by removing its `sys.modules` reload hack, and add focused unit tests for `PaymentLedger`, `classify`, `TextSource`, `PaymentPipeline`, and lazy `FirebaseManager`.

### Non-Goals
- Converting stateless modules (`utils.py`, `split_math.py`, `bookkeeping.py`, `encryption.py`, `src/llm/`, `ping_worker.py`) into classes.
- Refactoring `src/main.py` commands into `discord.ext.commands.Cog` classes.
- Adding new user-facing features: no `!history` image gallery, no new `!pm-img` or audio commands, no per-line attachments, no snapshotting files out of Discord, no `batches` Firestore collection.
- Modifying `frontend/` or `src/constants.py` environment-variable loading semantics.
- Rewriting `eval(amt_parser(...))` arithmetic parsing or altering ledger math formulas.

### Anti-Goals
- Never break PR #6: `!pm [optional <=3-word title]` + image trigger, SSE streaming, atomic `POST /api/submit` claim/revert/idempotency, `sessionId` log field, receipt image on confirmation embed, or non-blocking HTTP submission response.
- Never block Discord's `asyncio` event loop on synchronous Firestore I/O (`write_log`, `update_log`) or Open Exchange Rates HTTP calls inside `PaymentPipeline`.
- Never insert an `await` between individual `PaymentLedger.apply_transfer(...)` mutations within a single batch (apply and undo mutations must stay contiguous in memory so concurrent submits cannot interleave partial batches).
- Never break existing eager-import isolation guarantees verified by `tests/test_split_math.py`, `tests/test_session_store.py`, and `tests/test_backend_sessions.py`.

---

## 3. Constraints

- **Runtime & tooling:** Python `>=3.11.11`, managed by `uv`, deployed on Koyeb (`Procfile: web: python src/main.py`) with `discord.py` and FastAPI/Uvicorn sharing one `asyncio` event loop.
- **Firestore compatibility (`docs/database_structure.txt`, moved from `documentation/`):**
  - `users/{username}` (`balance`, `lastUpdated`) — unchanged.
  - `logs/{logId}` — preserve all existing fields (`type`, `timestamp`, `channel`, `enteredBy`, `command`, `payers`, `operation`, `payees`, `amount`, `reason`, `cancelled`, optional `sessionId`) and add `source_message_id: int` (omitted only if unavailable/non-integer).
  - No new collections or composite indexes.
- **Discord UI contract (`src/payment/payment_ui.py`):**
  - `InputView` and `AmountModal` expect `amount` as a `str` (`TextInput.default` requires `str | None`; `correct_input()` checks `"0"` / `"0.0"`). When reopening `InputView` from a `PaymentDraft`, convert `str(prev_draft.amount)`.
  - `UndoView(owner_id, show_edit_btn, response_content)` signature and attributes (`undo`, `edit`, `undo_user`, `cancelled_at`, `embed_text`, `message`, `wait()`) stay unchanged.
- **Existing test suite:** All 95 existing tests under `tests/` (including `tests/test_backend_sessions.py` passing `payment_ops` into `backend.configure_app` / `submit_session`) must continue to pass cleanly.

---

## 4. Approaches Considered

| Approach | Summary | Trade-offs |
|---|---|---|
| 1. Unify Payment Pipeline Only *(Updated #5)* | Extract models, `!pm` router, and shared post-acquire `PaymentPipeline` used by `!pm` and `session_service.py`; leave `firebase_manager.py` and `payment_logic.py` global/import-time init untouched. | **Pros:** Smallest diff, lowest risk. **Cons:** Keeps import-time Firebase init & `payment_thread`, leaving `_resolve_payment_ops` and `sys.modules` test hacks in place. |
| **2. Unified Payment Pipeline + Stateful Boundary Encapsulation *(Chosen)*** | Everything in Approach 1, plus lazy `FirebaseManager` initialization and a `PaymentLedger` class owning balances, user CRUD, and explicit `start_worker()`/`stop_worker()` lifecycle — leaving stateless modules untouched. | **Pros:** Fixes both real structural messes (3-way pipeline duplication + import-time side effects/globals) without OOP ceremony on stateless files; eliminates `sys.modules` test hacks and resolves both #4 and #5 cleanly. **Cons:** Medium diff touching startup/shutdown in `main.py` and `backend.py` plus test fixtures. |
| 3. Approach 2 + Discord `commands.Cog` Split in `main.py` | Everything in Approach 2, plus splitting `start_bot()` closures in `main.py` into `Cog` classes and a `commands.Bot` subclass. | **Pros:** Most idiomatic `discord.py` command layout. **Cons:** Largest diff and higher regression risk across command wrapper / help formatting for a 246-line `main.py`. |

**Decision:** The user selected **Approach 2**.

---

## 5. Glossary

Use these terms consistently across code and tests:

- **`PaymentDraft`**: One unapplied payment **as the user entered it** (before FX conversion, `+10%` surcharge, and `payback` party swap).
- **`PreparedPayment`**: A payment ready for ledger mutation — already converted to unified currency (`HKD`) with final `actual_amount`, pre-swap display `log_content`, post-swap ledger parties (`payers`, `payees`), and optional reference to the original `PaymentDraft` (present for `!pm` text/UI, `None` for web receipt splits).
- **`AppliedPayment`**: A `PreparedPayment` after balance mutation, carrying the formatted balance diff (`update`) and Firestore log reference (`log_ref`).
- **`AcquireResult`**: Output of a Discord `!pm` input source (`drafts`, formatted line `errors`, `allows_edit`, `cancelled`, `timed_out`).
- **`SourceMessage`**: The Discord message (`ctx.message`) that initiated a payment batch; attachments live on this message.
- **`RecordAttachment`**: A supporting document hydrated at read time from `SourceMessage` via `source_message_id` → `fetch_message` → fresh Discord CDN URLs (never stored as a persisted URL blob).
- **`PaymentLedger`**: Stateful class owning the in-memory balance map, user list, balance math, user CRUD, and background Firestore sync worker thread.
- **`PaymentPipeline`**: Coordinator executing `prepare_drafts` and `execute_batch` (apply → Firestore logs → Discord confirmation + `UndoView` → log channel → reverse-order undo / edit).

---

## 6. Target File Map

| Path | Action | Role |
|---|---|---|
| `src/firebase_manager.py` | Refactor | `FirebaseManager` class with lazy, thread-safe Firestore init + thin backward-compatible module facades. |
| `src/payment/__init__.py` | Add | Minimal package marker (zero eager side effects). |
| `src/payment/models.py` | Add | Dataclasses: `PaymentDraft`, `PreparedPayment`, `AppliedPayment`, `AcquireResult`, `BatchMetadata`, `ExecutionResult`. |
| `src/payment/formatting.py` | Add | Pure formatters: `build_reason_text`, `build_currency_text`, `record_to_text`, `format_balance_summary`, `format_confirmation`. |
| `src/payment/currency.py` | Add | `exchange_currency` (with `timeout=15`) and `process_amount`. |
| `src/payment/parsing.py` | Add | Pure parsers: `IMAGE_EXTENSIONS`, `find_first_image_attachment`, `parse_optional_args`, `parse_payment_cmd(tokens, valid_users)`. |
| `src/payment/router.py` | Add | `SourceKind` (`"text" \| "image" \| "ui"`), pure `classify()`, `extract_title_hint()`. |
| `src/payment/sources/__init__.py` | Add | Export `TextSource`, `UISource`. |
| `src/payment/sources/text.py` | Add | `TextSource` (single-line & multi-line `!pm` text parsing → `AcquireResult`). |
| `src/payment/sources/ui.py` | Add | `UISource` (`InputView` acquisition & `prev_draft` re-entry → `AcquireResult`). |
| `src/payment/ledger.py` | Add | `PaymentLedger` class (balances, users, transfer math, user CRUD, sync queue/worker). |
| `src/payment/pipeline.py` | Add | `PaymentPipeline` (shared `prepare_drafts`, `execute_batch`, `run_pm_command`, plus `from_payment_ops` adapter). |
| `src/payment/payment_ui.py` | Keep | Discord `InputView`, `UndoView`, modals/buttons unchanged. |
| `src/payment/payment_logic.py` | Shrink | Runtime lifecycle helpers (`init_payment_runtime`, `get_default_ledger`, `get_default_pipeline`, `set_default_runtime`), `start_receipt_image_flow`, and thin Discord command entrypoints (`payment_system`, `show_payment_record`, `refetch_payment_record`, `show_logs`, `create_user`, `delete_user`). Delete `handle_multi_line_payment`, unused `show_payment_logs`, module-level `fetch_payment_list()`, module-level `payment_thread.start()`, and the bogus `amt_parser`/`is_valid_amount` import from `payment_ui`. |
| `src/session_service.py` | Shrink | Remove `_post_discord_confirmation_and_schedule_undo`, `_default_build_reason_text`, `_default_build_currency_text`, and duplicate apply/log loops; delegate execution to `PaymentPipeline`; switch `get_default_store()` to `get_firebase_manager().sessions_ref`; pass `source_message_id` from `discordInfo["messageId"]`. |
| `src/backend.py` | Minor update | Accept `ledger` and `payment_pipeline` in `configure_app` / `start_fastapi`; stop `app.state.ledger` in `lifespan` instead of probing `sys.modules`; forward `payment_pipeline` to `submit_session`. |
| `src/main.py` | Minor update | Initialize runtime (`ledger.load()`, `ledger.start_worker()`) inside `start_bot()` before `bot.run(BOT_KEY)`, pass `ledger`/`pipeline` into `start_background_tasks` → `start_fastapi`, and `ledger.stop_worker()` in `finally`. |
| `documentation/database_structure.txt` → `docs/database_structure.txt` | Move & update | Relocate to `docs/` and document additive `source_message_id (payment, optional): <integer>` field on `logs`. |
| `documentation/naming_conventions.txt` → `docs/naming_conventions.txt` | Move | Relocate to `docs/` (contents unchanged); remove now-empty `documentation/` directory. |
| `tests/` | Update & add | Remove `sys.modules` reload hack in `tests/test_discord_image_trigger.py`; add `source_message_id` assertion in `tests/test_backend_sessions.py`; add unit tests for lazy `FirebaseManager`, `PaymentLedger`, `classify`, `TextSource`, `UISource`, and `PaymentPipeline`. |

Unchanged modules: `src/utils.py`, `src/split_math.py`, `src/session_store.py`, `src/bookkeeping.py`, `src/encryption.py`, `src/ping_worker.py`, `src/config_logger.py`, `src/constants.py`, `src/llm/*`, `frontend/*`.

---

## 7. Detailed Component Design

### 7.1 Lazy `FirebaseManager` (`src/firebase_manager.py`)

- **No work at import time:** Remove top-level file write (`FIREBASE_KEY_PATH`), `credentials.Certificate`, `firebase_admin.initialize_app`, `firestore.client()`, and collection globals (`users_ref`, `logs_ref`, `bot_ref`, `bookkeeping_ref`, `sessions_ref`).
- **`FirebaseManager` class:**
  - `__init__(self, *, db=None)`: stores `self._db = db` and `self._init_lock = threading.Lock()`. Zero I/O on construction. Passing a fake `db` allows direct unit testing without touching `firebase_admin`.
  - `_ensure_db(self)`: fast-path returns `self._db` if set. Otherwise acquires `self._init_lock`, re-checks `self._db`, and if `None`:
    - If `not firebase_admin._apps`: writes `FIREBASE_KEY` JSON to `FIREBASE_KEY_PATH`, builds `credentials.Certificate(FIREBASE_KEY_PATH)`, and calls `firebase_admin.initialize_app(cred)`.
    - Sets `self._db = firestore.client()`.
  - Lazy collection properties: `db`, `users_ref`, `logs_ref`, `bot_ref`, `bookkeeping_ref`, `sessions_ref`.
  - Methods preserving exact existing signatures and Firestore schemas: `fetch_payment_list`, `update_user_balance`, `get_payment_logs`, `get_logs`, `write_bot_log`, `write_log`, `update_log`, `create_user`, `delete_user`, `add_bookkeeping_record`, `get_bookkeeping_records`.
- **Module-level facade:**
  - `_default_manager = FirebaseManager()` (cheap, zero I/O).
  - `get_firebase_manager() -> FirebaseManager` returns `_default_manager`.
  - Thin module-level wrapper functions (`fetch_payment_list`, `update_user_balance`, `get_payment_logs`, `get_logs`, `write_bot_log`, `write_log`, `update_log`, `create_user`, `delete_user`, `add_bookkeeping_record`, `get_bookkeeping_records`) delegate to `get_firebase_manager()`, keeping `src/main.py` and `src/bookkeeping.py` working cleanly without churn.
  - `src/session_service.py:get_default_store()` resolves `get_firebase_manager().sessions_ref` lazily inside the function (never at top-level import).

### 7.2 `PaymentLedger` (`src/payment/ledger.py`)

- **Constructor:** `PaymentLedger(repo=None, *, initial_records: Mapping[str, float] | None = None)`
  - `self._repo = repo` (if `None`, resolves `get_firebase_manager()` lazily when needed).
  - `self._payment_records: dict[str, float] = dict(initial_records) if initial_records is not None else {}`
  - `self._queue: queue.Queue = queue.Queue()`
  - `self._worker_thread: threading.Thread | None = None`
  - `self._lifecycle_lock = threading.Lock()`
  - **Zero Firestore calls and zero threads created in `__init__`.**
- **Lifecycle:**
  - `load() -> dict[str, float]` (aliased/reused by `refetch()`): replaces `self._payment_records` with `dict(self._get_repo().fetch_payment_list())`.
  - `start_worker() -> None`: under `_lifecycle_lock`, if `_worker_thread` is `None` or not alive, spawns `threading.Thread(target=self._firebase_worker, daemon=False)` and starts it. Idempotent.
  - `stop_worker(timeout: float | None = None) -> None`: under `_lifecycle_lock`, if `_worker_thread` is alive, puts `None` sentinel into `_queue`, calls `_queue.join()`, joins `_worker_thread.join(timeout=timeout)`, and clears `_worker_thread = None`. Safe no-op if never started or already stopped.
  - `_firebase_worker()` drains `"create"`, `"delete"`, and `"payment"` tasks via `self._get_repo()`, identical to today's `firebase_worker`.
- **Read accessors:**
  - `records -> dict[str, float]`: returns the in-memory balance mapping (or read copy for callers; internal mutations go through methods).
  - `users -> list[str]`: returns `list(self._payment_records.keys())` dynamically (never a stale list snapshot).
  - `format_records(author_id: int | None = None) -> str`: delegates to `formatting.format_balance_summary(self._payment_records, author_id=author_id)`.
- **Mutations (all synchronous & non-blocking):**
  - `apply_transfer(ppl_to_pay: str, ppl_get_paid: str, amount: float, timestamp: datetime) -> str`: exact math, rounding (`ROUND_OFF_DP`), diff prose, `KeyError` handling, and `"payment"` queue sync as today's `payment_handling`.
  - `create_user(name: str, timestamp: datetime) -> tuple[bool, str]`: checks duplicate, initializes `0.0`, enqueues `"create"`, returns `(True, success_msg)` or `(False, error_msg)`.
  - `delete_user(name: str) -> tuple[bool, str]`: checks existence and `balance != 0.0`, removes user, enqueues `"delete"`, returns `(True, success_msg)` or `(False, error_msg)`.

### 7.3 Models (`src/payment/models.py`)

All dataclasses:

1. **`PaymentDraft`**:
   - `ppl_to_pay: str` (comma-separated left names, no spaces, as entered)
   - `operation_owe: bool` (`True` = owe, `False` = payback, as entered)
   - `ppl_get_paid: str` (single right name, as entered)
   - `amount: float` (as entered, before FX/surcharge; `UISource` coerces `float(menu.amount_text)`)
   - `service_charge: bool`
   - `currency: str` (e.g. `"HKD"`)
   - `reason: str` (raw reason string, may be `""`)

2. **`PreparedPayment`**:
   - `draft: PaymentDraft | None` (original draft for `!pm`; `None` for receipt splits)
   - `payers: str` (post-swap left side for ledger)
   - `payees: str` (post-swap right side for ledger)
   - `operation_text: str` (`"owe"` or `"pay back"`, pre-swap display sense)
   - `actual_amount: float` (final `HKD` amount after FX, surcharge, and `ROUND_OFF_DP` rounding)
   - `reason_text: str` (output of `build_reason_text`)
   - `log_content: str` (pre-swap display line: `"{author}: {orig_payers} {operation_text} {orig_payees} ${actual_amount}{reason_text}{currency_text}"`)

3. **`AppliedPayment`**:
   - `draft: PaymentDraft | None`
   - `payers: str` (post-swap)
   - `payees: str` (post-swap)
   - `operation_text: str`
   - `actual_amount: float`
   - `reason_text: str`
   - `log_content: str`
   - `update: str` (balance diff prose from `apply_transfer`)
   - `log_ref: Any = None` (Firestore document reference returned by `write_log`)

4. **`AcquireResult`**:
   - `drafts: list[PaymentDraft]`
   - `errors: list[str]` (formatted as `"-# Line N: ..."` for Discord)
   - `allows_edit: bool` (`True` only for `UISource`)
   - `cancelled: bool = False`
   - `timed_out: bool = False`

5. **`BatchMetadata`**:
   - `author_id: int`
   - `author_name: str`
   - `channel_label: str` (`"payment"`, `"private"`, `"others"`, etc.)
   - `command_text: str` (`ctx.message.content` for all Discord `!pm`; `f"!pm (image) {clean_title}".strip()` for receipt splits)
   - `timestamp: datetime` (timezone-aware `TIMEZONE`)
   - `source_message_id: int | None = None` (`ctx.message.id` for `!pm`; `int(discordInfo["messageId"])` for receipt splits when valid)
   - `allows_edit: bool = False`
   - `embed_image_url: str | None = None` (set for receipt splits; `None` for `!pm` text/UI)
   - `extra_log_fields: dict[str, Any] = field(default_factory=dict)` (e.g. `{"sessionId": session_id}` for receipt splits)

6. **`ExecutionResult`**:
   - `applied: list[AppliedPayment]`
   - `warnings: list[str]`
   - `undo_task: asyncio.Task | None = None`

### 7.4 `!pm` Router & Input Sources (`src/payment/router.py`, `src/payment/parsing.py`, `src/payment/sources/`)

#### Pure `classify(content: str, *, has_image: bool = False, prev_draft: PaymentDraft | None = None) -> SourceKind`
`SourceKind = Literal["text", "image", "ui"]`

Rules (preserve newlines; never flatten with `content.split()` before splitting lines):
1. If `prev_draft is not None` → return `"ui"` (edit re-entry ignores message text and attachments).
2. Split `content` on `"\n"`.
3. For each `(idx, raw_line)`:
   - `tokens = raw_line.strip().lower().split()`
   - If `idx == 0` and `tokens` and `tokens[0] == "!pm"`: `tokens = tokens[1:]`
   - Line is a **payment line** iff `len(tokens) >= 4`.
4. If there is **≥ 1 payment line** → return `"text"` (even when `has_image=True`; attachments are supporting docs, not OCR triggers).
5. Else if `has_image` is `True` → return `"image"` (enters PR #6 receipt-image web session flow with `extract_title_hint(content)`).
6. Else → return `"ui"`.

Worked examples:

| Message | `has_image` | `prev_draft` | `SourceKind` | Result |
|---|---:|---:|---|---|
| `!pm` | No | `None` | `ui` | Open empty `InputView`. |
| `!pm foo` | No | `None` | `ui` | <4 tokens after `!pm`; open empty `InputView`. |
| `!pm` | Yes | `None` | `image` | Receipt session with `title_hint=""`. |
| `!pm dinner ichiran` | Yes | `None` | `image` | Receipt session with `title_hint="dinner ichiran"`. |
| `!pm dinner at ichiran` | Yes | `None` | `image` | Receipt session (3 words < 4 tokens). |
| `!pm larry owe jaga 50 dinner` | Yes | `None` | `text` | 1 text draft; image is supporting doc (`source_message_id` stored). |
| `!pm` + `.pdf` attachment | No | `None` | `ui` | Non-image attachment ignored by `find_first_image_attachment`; `source_message_id` stored. |
| `!pm\njaga owe larry 80` | No | `None` | `text` | 1 text draft, **no Line 1 error** (bug fixed). |
| `!pm\njaga owe larry 80` | Yes | `None` | `text` | 1 text draft, no Line 1 error, supporting doc. |
| `!pm\njaga owe larry 80\nlarry owe tom 20` | No | `None` | `text` | 2 text drafts, no Line 1 error. |
| `!pm foo\njaga owe larry 80` | No | `None` | `text` | Line 1 short → error reply; Line 2 → applied (partial failure). |
| `!pm bad tokens here now` | No | `None` | `text` | ≥4 tokens → `parse_payment_cmd` fails → error reply, 0 applied. |
| Any message on UI Edit | Any | `PaymentDraft` | `ui` | Reopen `InputView` with as-entered `prev_draft`. |

#### `TextSource` (`src/payment/sources/text.py`)
- Reads `valid_users = self.ledger.users` dynamically on each `acquire(ctx)` call.
- Iterates `enumerate(ctx.message.content.split("\n"), start=1)`:
  - `tokens = raw_line.strip().lower().split()`
  - On line 1 (`line_no == 1`), if `tokens` and `tokens[0] == "!pm"`: `tokens = tokens[1:]`
  - **If `not tokens`: `continue`** (skips blank lines **and** skips bare `!pm` on line 1 when payments begin on line 2 — fixing the line-1 spurious error bug).
  - If `len(tokens) < 4`: append `f"-# Line {line_no}: Invalid format (expected: <payers> owe/payback <payee> <amount>)"`; `continue`.
  - Call `parse_payment_cmd(tokens, valid_users)`:
    - On `str`: append `f"-# Line {line_no}: {result}"`.
    - On `PaymentDraft`: append to `drafts`.
- Returns `AcquireResult(drafts=drafts, errors=errors, allows_edit=False)`.
- *(Our call)* Single-line invalid text inputs (e.g., `!pm baduser owe larry 50`) now share the uniform `-# Line 1: <error>` format from `TextSource`.

#### `UISource` (`src/payment/sources/ui.py`)
- Reads `users = self.ledger.users` dynamically on each `acquire(ctx, prev_draft=...)` call.
- If `prev_draft is None`: creates `InputView(ctx.author.id, users)`.
- Else: creates `InputView(ctx.author.id, users, prev_draft.ppl_to_pay, prev_draft.operation_owe, prev_draft.ppl_get_paid, str(prev_draft.amount), prev_draft.service_charge, prev_draft.currency, prev_draft.reason)`. *(Note `str(prev_draft.amount)` is required by `AmountModal`'s `TextInput.default` and `InputView.correct_input()`.)*
- Calls `menu.update_description()`, replies `menu.message = await ctx.reply(view=menu, embed=menu.embed_text)`, awaits `menu.wait()`.
- If `menu.cancelled`: returns `AcquireResult(drafts=[], errors=[], allows_edit=True, cancelled=True)`.
- If `not menu.finished`: sends `await menu.message.reply(B(f"> Input closed. <@{ctx.author.id}> bro gone where?"))` (preserving exact threading on `menu.message`) and returns `AcquireResult(drafts=[], errors=[], allows_edit=True, timed_out=True)`.
- Otherwise returns `AcquireResult(drafts=[PaymentDraft(ppl_to_pay=menu.pay_text, operation_owe=menu.owe, ppl_get_paid=menu.paid_text, amount=float(menu.amount_text), service_charge=menu.service_charge, currency=menu.currency, reason=menu.reason)], errors=[], allows_edit=True)`.

### 7.5 Unified `PaymentPipeline` (`src/payment/pipeline.py`)

`PaymentPipeline` is constructed with explicit dependencies:
- `ledger`: `PaymentLedger` (or duck-typed adapter exposing `.users` and `.apply_transfer(payers, payees, amount, timestamp) -> str`)
- `log_store`: `FirebaseManager` (or adapter exposing `.write_log(...)` and `.update_log(...)`)
- `exchange_fn`: callable `(from_cur: str, amount: float) -> tuple[float, float]` (default `currency.exchange_currency`)
- `undo_view_cls`: class (default `UndoView`)
- `task_tracker`: callable `(coro) -> asyncio.Task` (default `session_service.track_background_task` resolved lazily)

Also provide `PaymentPipeline.from_payment_ops(payment_ops, *, task_tracker=None)` so `session_service.submit_session(..., payment_ops=ops)` can adapt existing test doubles cleanly into the exact same pipeline with zero duplicated confirmation/undo code.

#### Stage 1: `async def prepare_drafts(self, drafts: Sequence[PaymentDraft], *, author_name: str) -> list[PreparedPayment]`
Used by `!pm` (`TextSource` and `UISource`):
- For each `draft`:
  - Convert amount via `await asyncio.to_thread(process_amount, draft.amount, draft.currency, draft.service_charge, exchange_fn=self.exchange_fn)` (non-blocking FX; skips HTTP when `currency == UNIFIED_CURRENCY`).
  - Build `reason_text = build_reason_text(draft.reason)`, `operation_text = "owe" if draft.operation_owe else "pay back"`, `currency_text = build_currency_text(draft.currency, exchange_rate)`.
  - Build `log_content = f"{author_name}: {draft.ppl_to_pay} {operation_text} {draft.ppl_get_paid} ${actual_amount}{reason_text}{currency_text}"` **before** any swap.
  - Determine ledger parties: if `draft.operation_owe`, `(payers, payees) = (draft.ppl_to_pay, draft.ppl_get_paid)`; else swap `(payers, payees) = (draft.ppl_get_paid, draft.ppl_to_pay)`.
  - Append `PreparedPayment(draft=draft, payers=payers, payees=payees, operation_text=operation_text, actual_amount=actual_amount, reason_text=reason_text, log_content=log_content)`.

*(Note: `session_service.submit_session` continues to run `compute_split` with a single FX lookup per receipt and constructs `list[PreparedPayment]` directly from `SplitResult` so its server-authoritative validation, negative-debtor rejection, and `400`/`502` error semantics remain identical.)*

#### Stage 2: `async def execute_batch(...) -> ExecutionResult`
Shared by **all** payment flows (`!pm` single-line, `!pm` multi-line, `!pm` UI, and `session_service.submit_session`):

Parameters: `prepared: Sequence[PreparedPayment]`, `meta: BatchMetadata`, `*, bot`, `edit_message=None`, `reply_to: tuple[int, int | None] | None = None`, `wait_for_undo: bool = True`, `on_edit=None`, `on_applied=None`, `on_warnings: Callable[[list[str]], Awaitable[None]] | None = None`.

Steps:
1. **Apply balances contiguously (no `await` between calls):**
   - For each `item` in `prepared`: call `update = self.ledger.apply_transfer(item.payers, item.payees, item.actual_amount, meta.timestamp)` and collect `AppliedPayment(..., update=update, log_ref=None)`.
   - Invoke `on_applied()` immediately if provided (lets `submit_session` latch `payment_applied = True` before any async I/O can fail).
2. **Write Firestore payment logs (non-blocking & fault-isolated):**
   - Build common kwargs per `AppliedPayment`: `payers`, `operation=item.operation_text`, `payees`, `amount=item.actual_amount`, `reason=item.reason_text`, `cancelled=False`, plus `**meta.extra_log_fields`, plus `source_message_id=meta.source_message_id` when `meta.source_message_id is not None`.
   - Call `item.log_ref = await asyncio.to_thread(self.log_store.write_log, "payment", meta.channel_label, meta.author_name, meta.command_text, meta.timestamp, **log_kwargs)`.
   - Catch exceptions per write, log with `logger.exception`, and append `"Failed to write one or more Firestore payment logs."` to `warnings`. *(Writing logs before posting `UndoView` eliminates the pre-existing race where an immediate Undo click could fire before `log_ref` existed.)*
3. **Build Confirmation + `UndoView`:**
   - `confirmation_text = format_confirmation(applied)`:
     - **`N == 1`:** `` `{log_content}`{mentions}\n-# Updated records:\n{update} ``
     - **`N > 1`:** `` `{log_content}`\n-# Updated:\n{update} `` joined by `"\n\n"`, followed by `{mentions}`
     - Mentions use **order-preserving deduplicated** `USER_MAPPING` IDs across `item.payers.split(",") + [item.payees]` for all applied items.
   - `undo_view = self.undo_view_cls(meta.author_id, meta.allows_edit, confirmation_text)`
   - If `meta.embed_image_url` and `getattr(undo_view, "embed_text", None) is not None`: `undo_view.embed_text.set_image(url=meta.embed_image_url)`.
4. **Deliver Confirmation message:**
   - If `edit_message is not None` (`!pm` flow): `undo_view.message = await edit_message.edit(content=None, view=undo_view, embed=undo_view.embed_text)`. *(Always sets `content=None` so `"Processing payment..."` disappears for multi-line too.)*
   - Else (`reply_to=(channel_id, message_id)` — web receipt flow): wrapped in `try/except Exception` (because balances are already applied; on error, log and append `"Balances were recorded, but posting the Discord confirmation failed."` to `warnings` and skip steps 5–6). Resolves channel via `_get_or_fetch_channel(bot, channel_id)`, attempts `fetch_message(message_id)` + `reply(view=undo_view, embed=undo_view.embed_text)`, and falls back to `channel.send(...)` on `discord.NotFound` / `discord.HTTPException`. Also resolves `channel_label = channel_to_text(channel)` for subsequent undo manage logs.
5. **Post audit lines to `LOG_CHANNEL_ID` (fault-isolated):**
   - Resolve `log_channel = await _get_or_fetch_channel(bot, LOG_CHANNEL_ID)` and send `item.log_content` for each applied payment.
   - Catch any error, log with `logger.exception`, and append `"Balances were recorded, but sending audit logs to the Discord log channel failed."` to `warnings` (preserving exact `"log channel"` wording tested in `tests/test_backend_sessions.py`).
   - If `warnings` is non-empty and `on_warnings` is provided, invoke `await on_warnings(list(dict.fromkeys(warnings)))` **before** Step 6 (`undo_view.wait()`), wrapped in `try/except Exception` (logged with `logger.exception`) so a warning-reply failure never prevents `UndoView` from working.
6. **Watch `UndoView` (inline or background task):**
   - Define `_watch_undo_view()`:
     - `await undo_view.wait()`
     - If not `getattr(undo_view, "undo", False)`: return.
     - Resolve `cancelled_at` (converted to `TIMEZONE`, defaulting to `datetime.now(TIMEZONE)`) and `undo_user` (defaulting to `meta.author_name`).
     - **Edit path** (`undo_view.edit and meta.allows_edit and on_edit is not None and len(applied) == 1`):
       - Reverse `applied[0]` synchronously (`self.ledger.apply_transfer(applied[0].payees, applied[0].payers, applied[0].actual_amount, cancelled_at)`).
       - Reply `B("Undo has been executed for editing!\n-# Loading new UI panel for editing...")` on `undo_view.message`.
       - Mark log cancelled (`asyncio.to_thread`), post `__UNDO__` line to `LOG_CHANNEL_ID` (fault-isolated), write `"manage"` undo log (`asyncio.to_thread`).
       - `await on_edit(applied[0].draft)` — **uses the original pre-swap `PaymentDraft`**, fixing the payback-edit bug!
     - **Undo path** (single or multi-record):
       - Reverse ALL `applied` **in reverse order, contiguously in memory before yielding to async I/O**:
         `for item in reversed(applied): self.ledger.apply_transfer(item.payees, item.payers, item.actual_amount, cancelled_at)`
       - Then for each `item` in `reversed(applied)`:
         - If `item.log_ref is not None`: `await asyncio.to_thread(self.log_store.update_log, item.log_ref, cancelled=True)`.
         - Send `f"{undo_user}: __UNDO__ **[**{item.log_content}**]**"` to `LOG_CHANNEL_ID` (fault-isolated; retries channel lookup if `log_channel` was `None`).
         - Write `"manage"` log (`cmd="undo"`, `cancelledRecord=item.log_content`) via `asyncio.to_thread`.
       - Reply `B("Undo has been executed!")` if `len(applied) == 1` else `B("All records have been undone!")` on `undo_view.message`.
   - If `wait_for_undo` is `True`: `await _watch_undo_view()` inline and return `ExecutionResult(applied, warnings, undo_task=None)`.
   - If `wait_for_undo` is `False`: `task = task_tracker(_watch_undo_view())` and return `ExecutionResult(applied, warnings, undo_task=task)`.

#### Orchestrator: `async def run_pm_command(self, bot, ctx, *, prev_draft: PaymentDraft | None = None, receipt_starter=None) -> None`
1. `image_att = None if prev_draft is not None else find_first_image_attachment(ctx.message.attachments)`
2. `kind = classify(ctx.message.content, has_image=(image_att is not None), prev_draft=prev_draft)`
3. If `kind == "image"`:
   - `title_hint = extract_title_hint(ctx.message.content)`
   - `await receipt_starter(ctx, image_att, title_hint)` (defaults to `payment_logic.start_receipt_image_flow`)
   - return.
4. Acquire from `TextSource(self.ledger)` (`kind == "text"`) or `UISource(self.ledger)` (`kind == "ui"`):
   - If `result.cancelled`: `await ctx.reply(B("Process cancelled!"))`; return.
   - If `result.timed_out`: return (timeout reply already sent on `menu.message` by `UISource`).
   - If `not result.drafts`: reply `B("\n".join(result.errors) if result.errors else "No valid payment records found.")`; return.
   - If `result.errors`: reply `B("Some lines could not be parsed:\n" + "\n".join(result.errors))` and continue.
5. `response_msg = await ctx.reply(B("Processing payment... Please wait."))`
6. `msg_time = ctx.message.created_at.astimezone(TIMEZONE)`
7. `prepared = await self.prepare_drafts(result.drafts, author_name=str(ctx.author))`
8. Build `BatchMetadata(author_id=ctx.author.id, author_name=ctx.author.name, channel_label=channel_to_text(ctx.channel), command_text=ctx.message.content, timestamp=msg_time, source_message_id=ctx.message.id, allows_edit=result.allows_edit)`.
9. Call `await self.execute_batch(prepared, meta, bot=bot, edit_message=response_msg, wait_for_undo=True, on_edit=lambda draft: self.run_pm_command(bot, ctx, prev_draft=draft, receipt_starter=receipt_starter), on_warnings=lambda warnings: ctx.reply(B(f"⚠️ {' '.join(warnings)}")))`. *(This surfaces deduplicated `write_log` / `LOG_CHANNEL_ID` warnings immediately in the payment channel before blocking on `undo_view.wait()`, while keeping `UndoView` live. `session_service.submit_session` leaves `on_warnings=None` and continues returning/persisting `ExecutionResult.warnings` via HTTP & Firestore as before.)*

*(Note on `author_name` in `log_content`: today `parse_payment` uses `f"{message.author}: ..."` which invokes `str(ctx.author)` / username, while `write_log` uses `ctx.author.name` — preserve both exact conventions.)*

### 7.6 Runtime Lifecycle & Wiring (`payment_logic.py`, `main.py`, `backend.py`, `session_service.py`)

- **`src/payment/payment_logic.py`:**
  - Holds default runtime references (`_default_ledger`, `_default_pipeline`), starting as `None`, plus `set_default_runtime(ledger, pipeline)` for tests. Calling `get_default_ledger()` or `get_default_pipeline()` before `init_payment_runtime()` or `set_default_runtime(ledger, pipeline)` raises a `RuntimeError` (fail-fast so tests, scripts, or misconfigured entrypoints never silently run with empty balances or secretly spawn a non-daemon thread).
  - `init_payment_runtime()` creates `PaymentLedger(get_firebase_manager())`, calls `ledger.load()` and `ledger.start_worker()`, creates `PaymentPipeline(ledger, get_firebase_manager())`, stores them as defaults, and returns `(ledger, pipeline)`.
  - `payment_system(bot, message, prev_input=None)`: converts legacy `dict` `prev_input` to `PaymentDraft` if passed, then delegates to `get_default_pipeline().run_pm_command(bot, message, prev_draft=..., receipt_starter=start_receipt_image_flow)`.
  - Keeps `start_receipt_image_flow`, `show_payment_record`, `refetch_payment_record`, `show_logs`, `create_user`, `delete_user` delegating cleanly to `get_default_ledger()` / `get_firebase_manager()`.
  - Re-exports `IMAGE_EXTENSIONS`, `find_first_image_attachment`, `exchange_currency` from `payment.parsing` / `payment.currency` if helpful for backward compatibility, with zero import-time side effects.
- **`src/main.py`:**
  - Inside `start_bot()`: calls `ledger, pipeline = init_payment_runtime()` before `bot.run(BOT_KEY)`, wraps `bot.run(BOT_KEY)` in `try ... finally: ledger.stop_worker()`.
  - `start_background_tasks(bot, *, ledger=None, payment_pipeline=None)` passes `ledger` and `payment_pipeline` into `start_fastapi(bot, ledger=ledger, payment_pipeline=payment_pipeline)` (keeping defaults `None` so existing `test_start_background_tasks_idempotent_on_reconnect` continues passing).
- **`src/backend.py`:**
  - `configure_app` and `start_fastapi` accept optional `ledger=None` and `payment_pipeline=None` and store them on `app.state`.
  - `lifespan` shutdown stops `getattr(target_app.state, "ledger", None)` via `ledger.stop_worker()` — removing the `sys.modules["payment.payment_logic"]` probe.
  - `submit_session_endpoint` passes both `payment_pipeline=getattr(request.app.state, "payment_pipeline", None)` and `payment_ops=getattr(request.app.state, "payment_ops", None)` to `submit_session(...)`.
- **`src/session_service.py`:**
  - Keeps `backend.py` / `session_service.py` free of top-level `firebase_manager` and `payment.payment_logic` imports (resolving `get_default_pipeline()` lazily only when neither `payment_pipeline` nor `payment_ops` is passed).
  - Builds `PreparedPayment` list from `SplitResult`, parses `source_message_id` (`int(discord_info["messageId"])` if valid), and calls `pipeline.execute_batch(..., reply_to=(channel_id, source_message_id), wait_for_undo=False, on_applied=mark_applied)`.
  - Deletes `_post_discord_confirmation_and_schedule_undo`, `_default_build_reason_text`, and `_default_build_currency_text` (~200 lines removed).

---

## 8. Engineering Calls Made in This Spec

These details were settled cleanly without needing extra user back-and-forth (please flag any you want changed):

1. **`source_message_id` stored as `int` everywhere:** Discord `!pm` passes `ctx.message.id` (`int`); `session_service.py` converts `discordInfo["messageId"]` via `int(...)` (omitting `source_message_id` only if absent/non-numeric) so every payment log uses one consistent type.
2. **Unified `command` field in Firestore logs:** All Discord `!pm` flows (single-line, multi-line, UI) write `ctx.message.content` (replacing multi-line's old `log_content` exception); web receipt splits keep `f"!pm (image) {clean_title}".strip()`.
3. **Uniform `-# Line N: <error>` format in `TextSource`:** Single-line and multi-line invalid text inputs use the same error format.
4. **Confirmation embed formatting:** `N == 1` uses `-# Updated records:` and `N > 1` uses `-# Updated:` with order-preserving deduplicated mentions across all flows (including receipt splits).
5. **Docs placement:** Move both `.txt` files from `documentation/` to `docs/`, update `docs/database_structure.txt` for `source_message_id`, and keep glossary/rationale in this spec instead of adding standalone `CONTEXT.md` or `docs/adr/` files.
6. **Dead code cleanup:** Delete unused `show_payment_logs` from `payment_logic.py` (while keeping `firebase_manager.get_payment_logs` for facade compatibility).
7. **Test double compatibility:** Keep `payment_ops` support in `session_service.submit_session` via a small `PaymentPipeline.from_payment_ops` adapter so the 1,247-line `tests/test_backend_sessions.py` suite stays intact while exercising the unified pipeline.
8. **Fail-fast default runtime getters:** `get_default_ledger()` and `get_default_pipeline()` raise `RuntimeError` if called before `init_payment_runtime()` or `set_default_runtime(...)`, avoiding silent empty state or accidental Firestore/thread startup in tests or scripts.

---

## 9. Verification & Acceptance Criteria

Automated verification (`uv run pytest -q` + `node --test tests/test_frontend_math.mjs`):
- All existing tests pass (including `test_split_math_does_not_import_firebase_manager`, `test_session_store_does_not_import_firebase_manager`, `test_no_eager_firebase_or_payment_logic_imports`, and all receipt-split SSE/submit/undo/fault-isolation tests).
- Importing `firebase_manager`, `payment.ledger`, `payment.pipeline`, `payment.payment_logic`, and `main` performs zero disk writes, zero `firebase_admin` initialization, zero Firestore calls, and spawns zero threads.
- `classify()` unit tests cover all 13 cases in §7.4 (bare `!pm`, `!pm` + image, `!pm <=3 words` + image, `!pm >=4 tokens` + image, `!pm` + `.pdf`, `!pm\n<payment>`, `!pm foo\n<payment>`, multi-line, Edit re-entry).
- `TextSource` unit tests verify `!pm\njaga owe larry 80` produces 1 draft and 0 errors, and partial-failure multi-line applies valid lines while reporting invalid lines with original 1-based line numbers.
- `UISource` / `PaymentPipeline` unit tests verify:
  - Edit after `A payback B 10` reopens `InputView` with as-entered `ppl_to_pay="A"`, `operation_owe=False`, `ppl_get_paid="B"`, `amount="10.0"` (string), NOT swapped `B pay back A`.
  - Multi-line Undo reverses all applied transfers in reverse order contiguously, marks all logs `cancelled=True`, posts `__UNDO__`, and replies `"All records have been undone!"`.
  - Single-record Undo replies `"Undo has been executed!"`.
  - Every payment log (single-line text, multi-line text, UI, and receipt-split `submit_session`) writes `source_message_id` equal to the Discord message ID (`int`).
  - On `!pm`, if `write_log` or `LOG_CHANNEL_ID` fails after balances are updated, `run_pm_command` replies with the warning in the payment channel immediately before waiting on `UndoView` and `UndoView` remains functional.
  - `payment_logic` does not import `amt_parser` or `is_valid_amount` from `payment_ui`.
- `PaymentLedger` unit tests verify `apply_transfer`, `create_user`, `delete_user`, `format_records` (including non-zero sum breakdown), and idempotent `start_worker()` / `stop_worker()`.

---

## 10. What's Left to the Builder

- Exact helper decomposition inside `src/payment/pipeline.py` and `src/payment/ledger.py` (e.g., private helper names, protocol typing vs. ABCs).
- Exact test file organization under `tests/` (e.g., `tests/test_payment_ledger.py`, `tests/test_payment_router_and_sources.py`, `tests/test_payment_pipeline.py`, `tests/test_firebase_manager.py`).
- Exact commit breakdown during implementation (handled in the subsequent implementation plan after this spec is approved).
- GitHub issue closure/commenting on #4 and #5 is out of scope for implementation unless explicitly requested by the user.
