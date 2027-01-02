# Instant Web Payment UI via Bare `@bot` Mention — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Enable bare `@bot` mentions in allowed payment channels to reply immediately with a `/pay/{session_id}` link that opens a zero-loading, multi-entry (`Owe` + `Pay back`) web payment UI with arithmetic expressions and optional in-page receipt upload, leaving `!pm` and the existing `!pm` + image web UI unchanged.

**Architecture:** `SessionStore` gains an in-memory write-through cache for `mode="quick_web"` sessions so bare `@bot` replies immediately and flushes to Firestore in the background. `GET /pay/{session_id}` reads from the cache and inlines the session JSON into `frontend/pay.html` so `frontend/pay.js` hydrates on first paint with zero loading screen. Mixed `Owe` and `Pay back` batches submit atomically via `POST /api/submit-batch` through `PaymentPipeline.execute_batch` (with 4096-char embed truncation, 8 MiB attachment fallback, and background audit log delivery), while optional in-page receipt photos parse via raw binary `POST /api/sessions/{session_id}/parse-receipt`.

**Tech Stack:** Python 3.11+, FastAPI, discord.py, Firestore (`firebase-admin`), vanilla HTML/CSS/ES Modules (`frontend/`), `pytest` (`uv run pytest`), Node built-in test runner (`node --test`).

**Spec:** [docs/superpowers/specs/2027-01-02-mention-quick-web-ui-design.md](../specs/2027-01-02-mention-quick-web-ui-design.md)

## Global Constraints

- Do not modify `frontend/index.html`, `frontend/app.js`, `GET /session/{session_id}`, `GET /api/sessions/{session_id}`, `GET /api/sessions/{session_id}/events`, `POST /api/submit`, `!pm` (`InputView`), or `@bot <text>` / audio / reply flows.
- Do not add new Python dependencies (no `python-multipart`, no `Pillow`) or any frontend bundler/build tool.
- Never use `eval()` or JavaScript `new Function()` for arithmetic expression parsing.
- Keep all existing `pytest` and `node --test tests/test_frontend_math.mjs` suites green.
- Max 15 entries per batch (`MAX_BATCH_ENTRIES = 15`), max 10 MiB per uploaded image (`MAX_UPLOAD_IMAGE_BYTES = 10 * 1024 * 1024`), max 5 uploads retained per session (`MAX_UPLOADS_PER_SESSION = 5`), max 8 MiB total Discord attachment budget (`MAX_DISCORD_ATTACHMENT_BYTES = 8 * 1024 * 1024`), session TTL 2 hours (`SESSION_TTL_SECONDS`).
- Confirmation embed description must stay `<= 4096` characters (`format_confirmation` no-op when already `<= 4096`).

## Review Focus

1. **HTML `<script>` JSON breakout (XSS):** Group names, usernames, or titles containing `</script>`, `&`, `>`, or Unicode line separators (`\u2028`/`\u2029`) embedded in `GET /pay/{session_id}` must be escaped (`\u003c`, `\u003e`, `\u0026`, `\u2028`, `\u2029`) so valid JSON parses cleanly without breaking out of the `<script>` tag. *(Pinned in Task 4.)*
2. **Submit racing against deferred Firestore flush & double-submit:** Submitting a `quick_web` session before `flush_deferred_session` finishes must succeed atomically, a concurrent/second submit must return `409`, and a late `flush_deferred_session` must never overwrite `SUBMITTING`/`SUBMITTED` back to `READY`. *(Pinned in Task 3.)*
3. **Adversarial & full-width arithmetic expressions:** Inputs like `10/(5-5)`, `((1+2)`, `（100+20）/2`, `100 chars+`, deep nesting `((((...))))`, `1e309`, or non-numeric strings must reject cleanly without throwing uncaught errors and agree between Python and JS. *(Pinned in Task 1.)*
4. **Mid-edit scope switch across mixed `Owe` + `Pay back` entries:** Switching group/server must prune non-members from `Owe` payer/item owners and `Pay back` payers/payee across every entry and update currencies that tracked the old base currency without clobbering explicitly chosen foreign currencies. *(Pinned in Task 1.)*
5. **Late `parse-receipt` leak & Discord attachment HTTP 413 fallback:** A `parse-receipt` call finishing after submit must not store bytes in `UploadBuffer`, and `execute_batch` encountering `discord.HTTPException` when attaching receipt files must retry without `files` and emit a warning so the confirmation embed and `Undo` button are never lost. *(Pinned in Tasks 2 & 3.)*

---

## File Map

| File | Action | Responsibility |
|---|---|---|
| `src/split_math.py` | Modify | `evaluate_amount_expression`, `PaybackResult`, `compute_payback`, string-expression support helper for batch `owe` items |
| `frontend/math.js` | Modify | `evaluateAmountExpression`, expression-aware `parsePriceInput`, `computeClientPayback`, `applyScopeChangeToEntries`, `computeBatchSummary` |
| `src/payment/formatting.py` | Modify | 4096-char safe truncation in `format_confirmation` preserving `@mentions` |
| `src/payment/models.py` | Modify | Add `embed_files: tuple[tuple[str, bytes], ...] = ()` to `BatchMetadata` |
| `src/payment/pipeline.py` | Modify | Support `meta.embed_files` with HTTP fallback and `background_audit_log: bool = False` in `execute_batch` |
| `src/session_store.py` | Modify | Write-through `_cache` & `_pending_persist` for `quick_web` sessions (`create_session`, `get_cached_session`, `flush_deferred_session`, cache sync on transitions & cleanup) |
| `src/session_service.py` | Modify | `UploadBuffer`, `create_quick_web_session`, `parse_session_receipt`, `submit_batch_session`, cleanup hook |
| `src/backend.py` | Modify | `GET /pay/{session_id}` (HTML-inlined bootstrap + redirect for receipt sessions), `POST /api/sessions/{session_id}/parse-receipt`, `POST /api/submit-batch` |
| `src/payment/payment_logic.py` | Modify | `start_quick_web_flow` |
| `src/main.py` | Modify | Bare `@bot` -> `start_quick_web_flow`, `@bot` + direct image -> `start_receipt_image_flow` |
| `src/constants.py` | Modify | Update `!info` `Payment` section with `@bot` web UI & `@bot` + image |
| `frontend/pay.html` | Create | Zero-loading `/pay` HTML shell with `<!--INITIAL_SESSION_JSON-->` bootstrap placeholder |
| `frontend/pay.js` | Create | Synchronous bootstrap, multi-entry `Owe` + `Pay back` UI, canvas image compression, `parse-receipt` + `Cancel scan`, zoom/pan photo viewer, batch submit |
| `frontend/styles.css` | Modify | Add styles for centered no-photo layout, multi-entry cards, `Owe`/`Pay back` toggle, math preview chip, receipt upload badge/banner |
| `tests/test_split_math.py` | Modify | Tests for `evaluate_amount_expression` and `compute_payback` |
| `tests/test_frontend_math.mjs` | Modify | Tests for `evaluateAmountExpression`, expression `parsePriceInput`, `computeClientPayback`, `applyScopeChangeToEntries`, `computeBatchSummary` |
| `tests/test_payment_pipeline.py` | Modify | Tests for 4096-char `format_confirmation` truncation, `embed_files` + fallback, `background_audit_log` |
| `tests/test_session_store.py` | Modify | Tests for `quick_web` deferred persistence, cache hits, submit-before-flush race, late-flush guard |
| `tests/test_quick_web_sessions.py` | Create | Tests for `UploadBuffer`, `create_quick_web_session`, `parse_session_receipt` (including post-submit leak guard), `submit_batch_session` |
| `tests/test_quick_web_backend.py` | Create | Tests for `GET /pay/{session_id}` (200/404/410/302/XSS escaping), `POST /api/sessions/{id}/parse-receipt`, `POST /api/submit-batch`, static asset smoke |
| `tests/test_nl_triggers_and_pipeline.py` | Modify | Update bare `@bot` assertion; add bare `@bot`, `@bot` + image, empty-users, and missing-`APP_PUBLIC_URL` trigger tests |

---

### Task 1: Safe Arithmetic Expression Evaluator & Batch/Payback Math (Python + JS)

**Files:**
- Modify: `src/split_math.py`
- Modify: `frontend/math.js`
- Test: `tests/test_split_math.py`
- Test: `tests/test_frontend_math.mjs`

**Interfaces:**
- Consumes: Existing `compute_split`, `SplitValidationError`, `computeClientSplit`, `parsePriceInput`, `roundAmount`.
- Produces (Python `src/split_math.py`):
  - `evaluate_amount_expression(raw: str | int | float) -> float` (raises `SplitValidationError` on invalid syntax, disallowed chars, length `> 100`, nesting `> 16`, tokens `> 64`, division by zero `abs(divisor) < 1e-12`, or non-finite result).
  - `PaybackResult(payers: list[str], payee: str, currency: str, service_charge: bool, exchange_rate: float, amount: float)` (frozen dataclass).
  - `compute_payback(payers: Sequence[str], payee: str, amount: str | int | float, currency: str, service_charge: bool, valid_users: Sequence[str], supported_currencies: Mapping[str, str], unified_currency: str = "HKD", exchange_rate: float = 1.0, round_dp: int = 3) -> PaybackResult`.
  - `normalize_split_items(items: Sequence[Mapping]) -> list[dict]` (evaluates string item `price` via `evaluate_amount_expression`, leaves numeric prices as-is, raises `SplitValidationError` on invalid price/item).
- Produces (JS `frontend/math.js`):
  - `evaluateAmountExpression(raw) -> number | null` (exact same grammar/limits as Python; returns `null` on invalid).
  - `parsePriceInput(raw, sign = 1) -> number | null` (upgraded to accept expressions while keeping all existing plain-number behavior).
  - `computeClientPayback({ payers, payee, amount, serviceCharge, validUsers, roundDp }) -> { ok, payers, payee, amount, errors }`.
  - `applyScopeChangeToEntries({ scope, prevBaseCurrency, entries }) -> { ledgerId, users, unifiedCurrency, entries }`.
  - `computeBatchSummary({ entries, validUsers, roundDp }) -> { ok, entryResults, transfers, errors }`.

- [ ] **Step 1: Write failing Python tests in `tests/test_split_math.py`**

Add tests covering:
```python
def test_evaluate_amount_expression_valid_and_fullwidth():
    assert evaluate_amount_expression("120+35") == 155.0
    assert evaluate_amount_expression("300/2 - 10*3") == 120.0
    assert evaluate_amount_expression("（100+20）/2") == 60.0
    assert evaluate_amount_expression("  -12.5 + 2.5 ") == -10.0
    assert evaluate_amount_expression(42.5) == 42.5

@pytest.mark.parametrize("bad", [
    "", "   ", "10/(5-5)", "((1+2)", "1+2)", "1.2.3", ".", "abc",
    "1e3", "1**2", "1+" * 35 + "1", "(" * 20 + "1" + ")" * 20,
    "1" + "+1" * 60, True, float("inf"), float("nan"),
])
def test_evaluate_amount_expression_rejects_invalid(bad):
    with pytest.raises(SplitValidationError):
        evaluate_amount_expression(bad)

def test_compute_payback_valid_sc_fx_and_dedup():
    res = compute_payback(
        payers=["larry", "741", "larry"],
        payee="jaga",
        amount="100+50",
        currency="JPY",
        service_charge=True,
        valid_users=USERS,
        supported_currencies=CURRENCIES,
        unified_currency="HKD",
        exchange_rate=0.05,
        round_dp=3,
    )
    assert res.payers == ["larry", "741"]
    assert res.payee == "jaga"
    assert res.amount == 8.25  # 150 * 1.1 * 0.05

def test_compute_payback_rejects_self_payback_and_non_positive():
    with pytest.raises(SplitValidationError):
        compute_payback(["jaga"], "jaga", 50, "HKD", False, USERS, CURRENCIES)
    with pytest.raises(SplitValidationError):
        compute_payback(["larry"], "jaga", "-10", "HKD", False, USERS, CURRENCIES)
    with pytest.raises(SplitValidationError):
        compute_payback(["larry"], "jaga", "50-50", "HKD", False, USERS, CURRENCIES)
```

- [ ] **Step 2: Write failing JS tests in `tests/test_frontend_math.mjs`**

Add tests for `evaluateAmountExpression` (same valid & adversarial inputs as Python including full-width parens, div-by-zero, length `> 100`, nesting `> 16`, `12e2` rejected), `parsePriceInput("100+20", -1) === -120`, `parsePriceInput("-100+20", 1) === -80`, `computeClientPayback` (valid, self-payback error, non-positive error, SC `+10%`), `applyScopeChangeToEntries` (prunes non-members across mixed `owe` + `payback` entries; updates currency matching `prevBaseCurrency` while preserving explicit foreign currency `JPY`), and `computeBatchSummary` (combines `owe` + `payback` transfers; fails if any entry has errors).

- [ ] **Step 3: Run both test suites to verify failure**

Run: `uv run pytest tests/test_split_math.py -v && node --test tests/test_frontend_math.mjs`
Expected: FAIL with `ImportError` / `SyntaxError` for missing exports.

- [ ] **Step 4: Implement `evaluate_amount_expression`, `normalize_split_items`, `PaybackResult`, and `compute_payback` in `src/split_math.py`**

Implement recursive-descent parser (`expr -> term -> unary -> primary`) with constants `MAX_EXPR_LEN = 100`, `MAX_EXPR_DEPTH = 16`, `MAX_EXPR_TOKENS = 64`, mapping `（ -> (` and `） -> )`, rejecting `**`, scientific notation, division by `abs(rhs) < 1e-12`, and non-finite results. Keep `compute_split` signature and behavior intact (it still validates numeric prices; callers handling expression strings call `normalize_split_items` first).

- [ ] **Step 5: Implement `evaluateAmountExpression`, updated `parsePriceInput`, `computeClientPayback`, `applyScopeChangeToEntries`, and `computeBatchSummary` in `frontend/math.js`**

Mirror the exact recursive-descent grammar and limits from `src/split_math.py`. Keep `parsePriceInput(raw, sign)` honoring leading `-` and negative sign toggle for expressions, while returning `null` for empty/invalid inputs and `0` (positive zero, never `-0`) for zero results.

- [ ] **Step 6: Run tests to verify pass**

Run: `uv run pytest tests/test_split_math.py -v && node --test tests/test_frontend_math.mjs`
Expected: All PASS.

- [ ] **Step 7: Commit**

```bash
git add src/split_math.py frontend/math.js tests/test_split_math.py tests/test_frontend_math.mjs
git commit -m "feat(math): add safe arithmetic expression evaluator and payback/batch validation"
```

---

### Task 2: Confirmation 4096-Char Guard, File Attachments with Fallback, and Background Audit Logs

**Files:**
- Modify: `src/payment/formatting.py:130-146`
- Modify: `src/payment/models.py:67-90`
- Modify: `src/payment/pipeline.py:326-525`
- Test: `tests/test_payment_pipeline.py`

**Interfaces:**
- Consumes: Existing `AppliedPayment`, `BatchMetadata`, `PaymentPipeline.execute_batch`.
- Produces:
  - `format_confirmation(applied: Sequence[AppliedPayment], *, user_discord_map: Mapping[str, str | None] | None = None, max_chars: int = 4096) -> str`.
  - `BatchMetadata.embed_files: tuple[tuple[str, bytes], ...] = ()`.
  - `PaymentPipeline.execute_batch(..., background_audit_log: bool = False) -> ExecutionResult`.

- [ ] **Step 1: Write failing tests in `tests/test_payment_pipeline.py`**

Add tests covering:
1. `test_format_confirmation_truncates_over_4096_preserving_mentions`: 40 long `AppliedPayment` blocks -> `len(text) <= 4096`, ends with `-@mentions` (`<@uid>`), contains `more record(s) (see !history for full details)`, while short batches remain byte-for-byte identical.
2. `test_execute_batch_attaches_embed_files_and_sets_attachment_image`: `BatchMetadata(embed_files=(("r1.jpg", b"img1"), ("r2.jpg", b"img2")))` -> `orig_msg.reply` receives `files` of length 2 (`r1.jpg`, `r2.jpg`) and `embed.image.url == "attachment://r1.jpg"`.
3. `test_execute_batch_embed_files_fallback_without_files_on_http_exception`: `orig_msg.reply` and `channel.send` raise `discord.HTTPException` when `files` are passed, succeed when `files` omitted -> confirmation embed + `Undo` view still delivered, `embed.image.url` cleared, warning `"Balances were recorded, but attaching receipt photo(s) to Discord failed."` recorded, balances remain applied.
4. `test_execute_batch_background_audit_log_schedules_task`: with `background_audit_log=True`, `execute_batch` returns before awaiting `log_channel.send`, schedules a task via `task_tracker`, and awaiting that task sends all audit lines to `log_channel`.

- [ ] **Step 2: Run new tests to verify failure**

Run: `uv run pytest tests/test_payment_pipeline.py -k "truncates_over_4096 or embed_files or background_audit_log" -v`
Expected: FAIL.

- [ ] **Step 3: Implement truncation in `format_confirmation` (`src/payment/formatting.py`)**

When `len(full_text) <= max_chars`, return `full_text` unchanged. Otherwise reserve space for `mentions` and the suffix `f"\n\n-# ... and {remaining} more record(s) (see !history for full details)"`, accumulate as many complete blocks as fit (falling back to hard-truncating block 1 if even 1 block exceeds budget), and append suffix + `mentions`. Guarantee `len(result) <= max_chars`.

- [ ] **Step 4: Add `embed_files` to `BatchMetadata` (`src/payment/models.py`) and implement file attachment + fallback + `background_audit_log` in `PaymentPipeline.execute_batch` (`src/payment/pipeline.py`)**

- Helper `_build_discord_files(embed_files)` builds fresh `discord.File(io.BytesIO(data), filename=name)` instances on every send attempt (never reuses exhausted `BytesIO` buffers).
- If `meta.embed_files` is non-empty and `not meta.embed_image_url`, set `undo_view.embed_text.set_image(url=f"attachment://{meta.embed_files[0][0]}")`.
- Send with `files=...`; if both `orig_msg.reply` and `channel.send` fail with `discord.HTTPException` while `files` were attached, clear `undo_view.embed_text.set_image(url=None)` and retry `orig_msg.reply` -> `channel.send` without `files`, appending `"Balances were recorded, but attaching receipt photo(s) to Discord failed."`.
- When `background_audit_log=True` and `meta.log_channel_id is not None`, wrap Step 5's `log_channel.send` loop into an async coroutine dispatched via `self._get_task_tracker()(...)` with `logger.exception` fault isolation.

- [ ] **Step 5: Run full pipeline & formatting tests**

Run: `uv run pytest tests/test_payment_pipeline.py tests/test_payment_foundation.py -v`
Expected: All PASS.

- [ ] **Step 6: Commit**

```bash
git add src/payment/formatting.py src/payment/models.py src/payment/pipeline.py tests/test_payment_pipeline.py
git commit -m "feat(pipeline): add embed truncation guard, file attachment fallback, and background audit logs"
```

---

### Task 3: `SessionStore` Write-Through Cache, `UploadBuffer`, & Quick-Web Session Services

**Files:**
- Modify: `src/session_store.py`
- Modify: `src/session_service.py`
- Test: `tests/test_session_store.py`
- Create: `tests/test_quick_web_sessions.py`

**Interfaces:**
- Consumes: `evaluate_amount_expression`, `normalize_split_items`, `compute_split`, `compute_payback`, `PaymentPipeline.execute_batch` (with `embed_files`, `background_audit_log`), `extract_receipt`.
- Produces (`src/session_store.py`):
  - `SessionStore.create_session(..., image_url: str | None = None, ..., status: str = "PROCESSING", mode: str = "receipt", defer_persist: bool = False) -> dict`.
  - `SessionStore.get_cached_session(session_id: str) -> dict | None` (fast non-blocking cache hit; raises `SessionExpiredError` if cached doc expired; returns `None` on miss).
  - `SessionStore.flush_deferred_session(session_id: str) -> bool` (persists pending deferred doc to Firestore under lock without overwriting claimed/submitted state).
- Produces (`src/session_service.py`):
  - Constants: `MAX_BATCH_ENTRIES = 15`, `MAX_UPLOAD_IMAGE_BYTES = 10 * 1024 * 1024`, `MAX_UPLOADS_PER_SESSION = 5`, `MAX_DISCORD_ATTACHMENT_BYTES = 8 * 1024 * 1024`.
  - `UploadBuffer` class (`put`, `get_many`, `clear_session`, `prune_expired`) + `default_upload_buffer: UploadBuffer`.
  - `def create_quick_web_session(store, *, discord_info, users, default_payer, guild_id, default_ledger_id, scopes) -> dict` (synchronous in-memory creation + schedules `track_background_task(asyncio.to_thread(store.flush_deferred_session, session_id))` when an event loop is running; returns immediately without awaiting Firestore).
  - `parse_session_receipt(session_id, image_bytes, mime_type, filename, store, upload_buffer, *, extractor=extract_receipt) -> dict`.
  - `submit_batch_session(body, bot, store, event_bus, *, upload_buffer=None, runtime_manager=None, payment_pipeline=None, payment_ops=None) -> dict`.

- [ ] **Step 1: Write failing `SessionStore` tests in `tests/test_session_store.py`**

Add tests covering:
1. `test_create_quick_web_session_deferred_persist_zero_firestore_write_until_flush`: `create_session(..., status="READY", mode="quick_web", defer_persist=True)` -> `collection._docs` is empty immediately, `get_cached_session(sid)` and `get_session(sid)` return `READY` doc with `mode == "quick_web"`, then `flush_deferred_session(sid)` writes to `collection._docs`.
2. `test_claim_for_submit_before_flush_succeeds_and_blocks_late_flush`: create with `defer_persist=True`, call `claim_for_submit(sid)` BEFORE `flush_deferred_session(sid)` -> succeeds and transitions to `SUBMITTING`; calling `flush_deferred_session(sid)` afterward returns `False` and does NOT overwrite `SUBMITTING` or `SUBMITTED`; a second `claim_for_submit(sid)` raises `SessionConflictError`.
3. `test_quick_web_cache_expiry_and_cleanup_eviction`: advancing clock past TTL causes `get_cached_session(sid)` and `get_session(sid)` to raise `SessionExpiredError` and evict cache entry; `cleanup_expired_and_stale()` also evicts expired cache entries.

- [ ] **Step 2: Write failing service tests in `tests/test_quick_web_sessions.py`**

Add tests covering:
1. `test_upload_buffer_bounds_eviction_and_pruning`: enforces max 5 uploads per session (oldest evicted), `clear_session`, and `prune_expired`.
2. `test_parse_session_receipt_success_error_and_post_submit_no_leak`:
   - Success stores image in `UploadBuffer` and returns `{"uploadId": ..., "parsed": True, "title": ..., "currency": ..., "serviceChargeDetected": ..., "items": [...]}`.
   - Vision LLM error returns `{"uploadId": ..., "parsed": False, "error": ...}` while still retaining image for manual attach.
   - If session transitions to `SUBMITTED` while `extractor` is awaited, `parse_session_receipt` does NOT retain bytes in `UploadBuffer` (Review Focus #5).
3. `test_submit_batch_session_mixed_owe_and_payback_dedup_fx_and_attachments`:
   - Batch with 2 `owe` entries (both `JPY`, one referencing `uploadId`) + 1 `payback` entry (`HKD`, 2 payers) -> FX fetched only **once** for `JPY`, `payback` direction swapped properly (`payers=payee, payees="bob,charlie"`), empty `owe` title produces `reason_text == ""` (NOT `"receipt split"`), uploaded image passed via `meta.embed_files`, `background_audit_log=True` passed, `UploadBuffer` cleared for session, session marked `SUBMITTED` with `submittedResult["mode"] == "quick_web"`.
4. `test_submit_batch_session_validation_errors_and_8mib_attachment_budget`:
   - Rejects `mode == "receipt"` sessions (`400` / `SplitValidationError`), `> 15` entries, empty entries, self-payback, and reverts `SUBMITTING` claim on `ExchangeRateError`.
   - When 2 uploaded images total `> 8 MiB`, attaches only the images within the 8 MiB budget and returns warning `"Some receipt photos exceeded Discord's attachment size limit and were omitted."`.

- [ ] **Step 3: Run tests to verify failure**

Run: `uv run pytest tests/test_session_store.py tests/test_quick_web_sessions.py -v`
Expected: FAIL.

- [ ] **Step 4: Implement write-through cache & deferred persist in `src/session_store.py`**

Add `self._cache_lock = threading.RLock()`, `self._cache: dict[str, dict] = {}`, `self._pending_persist: dict[str, dict] = {}`.
- Only cache `mode == "quick_web"` (or `defer_persist=True`) sessions so existing receipt sessions (`mode == "receipt"`, `defer_persist=False`) keep reading Firestore directly with zero impact on existing tests.
- In `create_session`: add `"mode": mode` field; when `defer_persist=True`, store deep copy in `_cache` and `_pending_persist` without calling `collection_ref.document(session_id).set(doc)`.
- In `flush_deferred_session(session_id)`: under `_cache_lock`, pop from `_pending_persist` only if still pending and cached status is not `SUBMITTING`/`SUBMITTED`, then persist via `doc_ref.set(doc)`.
- In `get_cached_session(session_id)` and `get_session(session_id)`: check `_cache` under lock; check expiration (evict + raise `SessionExpiredError`); on miss in `get_session`, read Firestore and cache if `doc.get("mode") == "quick_web"`.
- In `claim_for_submit`: flush any pending deferred doc for `session_id` to Firestore before `_run_transaction(_claim_in_txn)`, then update `_cache` on claim, `revert_submit_claim`, and `mark_submitted`.
- In `cleanup_expired_and_stale`: evict expired entries from `_cache` and `_pending_persist`.

- [ ] **Step 5: Implement `UploadBuffer`, `create_quick_web_session`, `parse_session_receipt`, and `submit_batch_session` in `src/session_service.py`**

Reuse guild/scope/membership authorization helpers shared cleanly with `submit_session` without modifying `submit_session`'s behavior. Wire `default_upload_buffer.prune_expired(SESSION_TTL_SECONDS)` into `session_cleanup_loop`.

- [ ] **Step 6: Run tests to verify pass**

Run: `uv run pytest tests/test_session_store.py tests/test_quick_web_sessions.py tests/test_backend_sessions.py -v`
Expected: All PASS.

- [ ] **Step 7: Commit**

```bash
git add src/session_store.py src/session_service.py tests/test_session_store.py tests/test_quick_web_sessions.py
git commit -m "feat(sessions): add write-through cache, upload buffer, and quick-web batch services"
```

---

### Task 4: FastAPI Routes (`/pay/{session_id}`, `parse-receipt`, `submit-batch`)

**Files:**
- Modify: `src/backend.py`
- Create: `tests/test_quick_web_backend.py`

**Interfaces:**
- Consumes: `SessionStore.get_cached_session`, `SessionStore.get_session`, `serialize_session`, `default_upload_buffer`, `parse_session_receipt`, `submit_batch_session`, `MAX_UPLOAD_IMAGE_BYTES`.
- Produces (HTTP endpoints in `src/backend.py`):
  - `GET /pay/{session_id}` -> `HTMLResponse` (200 / 404 / 410 with `Cache-Control: no-store` and safe JSON injected at `<!--INITIAL_SESSION_JSON-->`) or `RedirectResponse(f"/session/{session_id}", status_code=302)` when `doc.get("mode", "receipt") != "quick_web"`.
  - `POST /api/sessions/{session_id}/parse-receipt` -> raw `image/*` binary body (`<= 10 MiB`), optional `X-Filename` header -> JSON (`200`, `400`, `404`, `409`, `410`, `413`).
  - `POST /api/submit-batch` -> JSON body -> `submit_batch_session` (`200`, `400`, `404`, `409`, `410`, `502`).
  - `configure_app(..., upload_buffer=None, receipt_extractor=None)` optional kwargs for clean test injection (defaults preserve all existing `configure_app` callers).

- [ ] **Step 1: Write failing API & HTML bootstrap tests in `tests/test_quick_web_backend.py`**

Create a minimal fixture `pay.html` in `tmp_path` containing `<script id="initial-session" type="application/json"><!--INITIAL_SESSION_JSON--></script>` and test:
1. `test_pay_page_inlines_cached_session_and_sets_no_store`: `GET /pay/{id}` returns `200`, `Cache-Control: no-store`, valid JSON inside `#initial-session` with `ok: True` and `session.status == "READY"`.
2. `test_pay_page_escapes_xss_and_line_separators_in_bootstrap_json` *(Review Focus #1)*: session with scope/user/title containing `</script><img src=x>&\u2028\u2029` -> raw HTML contains no literal `</script><img` inside the JSON block, and parsing the `<script>` text yields the original strings intact.
3. `test_pay_page_404_410_and_receipt_mode_redirect`: missing ID -> HTML `404` with `ok: False`; expired ID -> HTML `410` with `ok: False`; receipt-mode session ID -> `302` redirect to `/session/{id}`.
4. `test_parse_receipt_endpoint_validates_mime_size_and_status`: non-image MIME -> `400`; empty body -> `400`; `> 10 MiB` body -> `413`; receipt-mode session -> `400`; submitted session -> `409`; valid `image/jpeg` -> `200` with `uploadId` and parsed items.
5. `test_submit_batch_endpoint_maps_status_codes_and_succeeds`: `200` on valid mixed batch, `400` on validation error, `409` on second submit, `410` on expired, `502` on FX failure.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest tests/test_quick_web_backend.py -v`
Expected: FAIL (`404` on new routes).

- [ ] **Step 3: Implement routes and safe JSON HTML serializer in `src/backend.py`**

- Helper `_json_for_html_script(payload: dict) -> str`: `json.dumps(payload)` replacing `<` -> `\u003c`, `>` -> `\u003e`, `&` -> `\u0026`, `\u2028` -> `\\u2028`, `\u2029` -> `\\u2029`.
- `GET /pay/{session_id}`: call `store.get_cached_session(session_id)` first (if available on store) to avoid even `asyncio.to_thread` overhead on warm hits, falling back to `await asyncio.to_thread(store.get_session, session_id)` on miss.
- `POST /api/sessions/{session_id}/parse-receipt`: check `Content-Length` header early if numeric and `> MAX_UPLOAD_IMAGE_BYTES` (return `413` before buffering), read `await request.body()`, enforce `0 < len(body) <= MAX_UPLOAD_IMAGE_BYTES`, verify `content-type` starts with `image/`, sanitize `X-Filename` to safe ASCII basename (`receipt.jpg` fallback), delegate to `parse_session_receipt`.
- `POST /api/submit-batch`: delegate to `submit_batch_session` with identical exception-to-HTTPException mapping as `/api/submit`.

- [ ] **Step 4: Run backend tests to verify pass**

Run: `uv run pytest tests/test_quick_web_backend.py tests/test_backend_sessions.py -v`
Expected: All PASS.

- [ ] **Step 5: Commit**

```bash
git add src/backend.py tests/test_quick_web_backend.py
git commit -m "feat(backend): add /pay bootstrap page, parse-receipt upload, and submit-batch endpoints"
```

---

### Task 5: Discord Bare `@bot` & `@bot` + Image Trigger Routing

**Files:**
- Modify: `src/payment/payment_logic.py`
- Modify: `src/main.py:390-555`
- Modify: `src/constants.py:390-405`
- Test: `tests/test_nl_triggers_and_pipeline.py`

**Interfaces:**
- Consumes: `create_quick_web_session`, `start_receipt_image_flow`, `find_first_image_attachment`, `guild_state.resolve_target_ledger`, `guild_state.build_scopes_for_discord_user`, `get_mapped_name`, `APP_PUBLIC_URL`.
- Produces:
  - `start_quick_web_flow(ctx: Any, *, guild_state: GuildState, default_ledger: PaymentLedger, users: list[str] | None = None) -> None` in `src/payment/payment_logic.py` (exported in `__all__`).

- [ ] **Step 1: Write/update failing tests in `tests/test_nl_triggers_and_pipeline.py`**

1. Update existing bare `@bot` case in `test_on_message_bot_mention_text_and_linked_user_mention_substitution` (lines 885-896) so it asserts the new bare `@bot` behavior (e.g., when `APP_PUBLIC_URL` is configured, replies with `/pay/<session_id>` and 0 LLM calls; or when unset, replies with `APP_PUBLIC_URL` notice).
2. Add `test_on_message_bare_mention_returns_instant_pay_link`:
   - Bare `@bot` in main payment channel -> replies immediately with `{APP_PUBLIC_URL}/pay/{sid}`, session exists in store cache with `status == "READY"`, `mode == "quick_web"`, `defaultLedgerId == "main"`, `defaultPayer == "alice"`, 0 LLM calls.
   - Bare `@bot` in linked group channel (`japan`) -> `defaultLedgerId == "grp_japan"`, reply includes `(Group: **japan** · JPY)`.
   - Bare `@bot` when `APP_PUBLIC_URL` is empty -> replies with `"APP_PUBLIC_URL is not set."`, creates no session.
   - Bare `@bot` when ledger has no registered users -> replies with `"No registered users"`, creates no session.
3. Add `test_on_message_mention_with_image_routes_to_receipt_flow`:
   - `@bot` + image attachment (no text/audio/reply) -> invokes `start_receipt_image_flow` (returns `/session/{sid}` link) with 0 NL LLM parser calls.
   - `@bot <text>` + reply-to-message still routes to `natural_language_payment` unchanged.

- [ ] **Step 2: Run mention tests to verify failure**

Run: `uv run pytest tests/test_nl_triggers_and_pipeline.py -k "mention" -v`
Expected: FAIL.

- [ ] **Step 3: Implement `start_quick_web_flow` in `src/payment/payment_logic.py`, wire routing in `src/main.py`, and update `BOT_INFO_SECTIONS` in `src/constants.py`**

- Read `APP_PUBLIC_URL` dynamically via `constants.APP_PUBLIC_URL` (or module attribute matching `start_receipt_image_flow` so monkeypatching works consistently).
- Exact Discord reply copy from Spec §5.1:
  ```python
  f"💳 Payment form ready{group_note}! Open this link to enter:\n{session_url}\n-# This link expires in 2 hours."
  ```
- In `src/main.py::on_nl_payment_message`: when `not cleaned_text and not referenced_text and audio_att is None`, call `guild_state.resolve_target_ledger(message.channel.id, message.author.id)`; if `err` or `ledger is None`, reply `B(err or "Target ledger could not be resolved.")`; else check `msg_image = find_first_image_attachment(getattr(message, "attachments", None))` -> call `start_receipt_image_flow(...)` if present, otherwise `start_quick_web_flow(...)`.
- Update `BOT_INFO_SECTIONS` `Payment` entry in `src/constants.py` to document `@bot` (instant web UI) and `@bot` + image.

- [ ] **Step 4: Run tests to verify pass**

Run: `uv run pytest tests/test_nl_triggers_and_pipeline.py tests/test_main_commands.py -v`
Expected: All PASS.

- [ ] **Step 5: Commit**

```bash
git add src/payment/payment_logic.py src/main.py src/constants.py tests/test_nl_triggers_and_pipeline.py
git commit -m "feat(bot): route bare @bot to instant /pay web UI and @bot+image to receipt flow"
```

---

### Task 6: Instant `/pay` Frontend (`frontend/pay.html`, `frontend/pay.js`, `frontend/styles.css`)

**Files:**
- Create: `frontend/pay.html`
- Create: `frontend/pay.js`
- Modify: `frontend/styles.css`
- Modify: `tests/test_quick_web_backend.py` (add real `frontend/pay.html` integration & JS syntax check tests)

**Interfaces:**
- Consumes:
  - HTML bootstrap `<script id="initial-session" type="application/json"><!--INITIAL_SESSION_JSON--></script>` from `GET /pay/{session_id}` (Task 4).
  - Exports from `frontend/math.js`: `evaluateAmountExpression`, `parsePriceInput`, `roundAmount`, `computeClientSplit`, `computeClientPayback`, `applyScopeChangeToEntries`, `computeBatchSummary` (Task 1).
  - Backend APIs: `POST /api/sessions/{session_id}/parse-receipt` and `POST /api/submit-batch` (Task 4).
- Produces:
  - Complete interactive zero-loading `/pay` web UI matching Spec §5.7, leaving `frontend/index.html` and `frontend/app.js` completely untouched.

- [ ] **Step 1: Write failing real-frontend integration tests in `tests/test_quick_web_backend.py`**

Add tests that configure `backend.app` with the real `DEFAULT_FRONTEND_DIR`:
1. `test_real_pay_html_boots_without_loading_screen`: `GET /pay/{quick_web_id}` returns `200`, contains `<script id="initial-session"`, `<script type="module" src="/static/pay.js">`, does NOT render a visible `"Loading session"` status screen on `READY` sessions, and `/static/pay.js` + `/static/styles.css` + `/static/math.js` return `200`.
2. `test_pay_js_and_math_js_pass_node_syntax_check`: `subprocess.run(["node", "--check", "frontend/pay.js"])` and `frontend/math.js` exit `0`.

- [ ] **Step 2: Run new tests to verify failure**

Run: `uv run pytest tests/test_quick_web_backend.py -k "real_pay_html or node_syntax" -v`
Expected: FAIL (`frontend/pay.html` not found).

- [ ] **Step 3: Create `frontend/pay.html`**

Build the zero-loading shell with:
- `<script id="initial-session" type="application/json"><!--INITIAL_SESSION_JSON--></script>`
- `#status-screen` (`hidden` by default, used only when bootstrap payload is `ok: false` / 404 / 410)
- `#workspace` (`data-has-photo="false"`, `data-preset="split"`) containing:
  - `#receipt-pane` (same zoom/pan stage + `Hide / Split / Half / Full` preset bar as `index.html`, hidden via CSS when `data-has-photo="false"`)
  - `#editor-pane` with `#submitted-panel`, `#editor-form` (scope card, `#submit-error-banner`, `#entries-list`, `+ Add payment` button, `#desktop-breakdown`), and sticky `#footer-region` (mobile `#breakdown-drawer`, summary toggle, `Submit` button).
- `<script type="module" src="/static/pay.js"></script>`.

- [ ] **Step 4: Create `frontend/pay.js`**

Implement synchronously on module boot (zero initial `fetch`, zero `EventSource`):
- Parse `#initial-session` JSON synchronously; render `#status-screen` (if `!boot.ok` or `status === "SUBMITTING"`, with a one-shot retry/poll to `/api/sessions/{id}` if `SUBMITTING`), `#submitted-panel` (if `status === "SUBMITTED"`), or hydrate `#editor-form` immediately (if `READY`).
- Entry state model (`entries[]`, starts with 1 `Owe` entry defaulted to active scope `baseCurrency`, `defaultPayer`, 1 blank item row; max `15` entries):
  - Entry header: `Payment #N`, `Owe` / `Pay back` segmented toggle, `📷 Receipt` button (in `Owe` mode; focuses/replaces/removes attached photo), remove `×` button (when `entries.length > 1`).
  - `Owe` body: `Paid by` pills, `Title`, `Currency`, `+10% Service`, FX hint, inline receipt-parsing banner (spinner + `Cancel scan` button using `AbortController`, or dismissible warning), item rows (`name`, `+`/`−` toggle, expression price input with `= ...` preview chip, `×`, owner pills + `All`), `+ Add item`.
  - `Pay back` body: `Who paid back` multi-select pills + `Paid to` single-select pills (mutually exclusive: selecting a user in one clears them from the other), `Amount` expression input with `= ...` preview chip, `Currency`, `+10% Service`, FX hint, `Reason`.
- Client-side `<canvas>` photo downscaler (`> 2048px` or `> 3 MiB` -> JPEG `0.85`, fallback to original `File` on decode failure), instant `URL.createObjectURL(file)` preview switching `workspace.dataset.hasPhoto = "true"`, pinch/drag/wheel/double-tap zoom viewer.
- Receipt merge rule: replace untouched blank item rows or append to non-empty rows; fill `title` only if empty; set `currency`/`serviceCharge` if not manually touched on that entry.
- Scope switch handler using `applyScopeChangeToEntries`.
- Real-time `computeBatchSummary`, in-flight scan submit gate (`"Waiting for receipt scan… (or tap Cancel scan)"`), `Submit` / `Submit (N)` button posting to `POST /api/submit-batch`, and read-only multi-entry `Submitted` confirmation view.

- [ ] **Step 5: Add `/pay`-specific layout & component styles to `frontend/styles.css`**

Append styles without modifying existing `index.html` / `app.js` selectors:
- `.workspace[data-has-photo="false"]` (hides `.receipt-pane`, switches desktop grid to single column, centers `.editor-scroll` to `max-width: 680px` with full-width sticky footer).
- `.entry-card`, `.entry-header`, `.mode-segmented` (`Owe` / `Pay back`), `.receipt-upload-btn`, `.receipt-scan-banner`, `.expr-preview`, `.add-entry-btn`, `.submitted-entry-block`.

- [ ] **Step 6: Run frontend syntax, math, and backend integration tests**

Run: `node --check frontend/pay.js && node --check frontend/math.js && node --test tests/test_frontend_math.mjs && uv run pytest tests/test_quick_web_backend.py -v`
Expected: All PASS.

- [ ] **Step 7: Commit**

```bash
git add frontend/pay.html frontend/pay.js frontend/styles.css tests/test_quick_web_backend.py
git commit -m "feat(frontend): add zero-loading /pay multi-entry web UI with in-page receipt upload"
```

---

### Task 7: Full Suite Verification & Zero-Diff Guard on Existing Image UI

**Files:**
- Verify only (no code edits unless fixing a discovered regression).

- [ ] **Step 1: Verify existing `!pm` + image frontend files are untouched**

Run: `git diff origin/main -- frontend/index.html frontend/app.js`
Expected: Empty output (zero diff).

- [ ] **Step 2: Run entire Python and Node test suites**

Run: `uv run pytest -v && node --test tests/test_frontend_math.mjs`
Expected: Every test passes with 0 failures.
