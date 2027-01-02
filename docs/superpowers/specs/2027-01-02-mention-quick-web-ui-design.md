# Instant Web Payment UI via Bare `@bot` Mention — Design Specification

**Date:** 2027-01-02
**Status:** Approved
**Size:** Project

---

## 1. Intent & Why

Recording payments with the existing Discord `!pm` panel (`InputView`) requires a Discord interaction round-trip and message edit on every button click, dropdown selection, or modal submission. On mobile or when recording multiple expenses, that per-click loading delay makes manual entry slow and frustrating.

Meanwhile, the project already runs a FastAPI web server inside the same Python process as the Discord bot, serving a fast mobile-friendly receipt splitter.

This feature adds a **bare `@bot` mention** (no extra text, audio, or reply) as an instant shortcut to a web payment UI modeled on the existing receipt splitter, with:

1. **Minimum link-reply delay** — the bot replies with the link without waiting on Firestore.
2. **Zero loading screen on open** — opening the link renders an immediately interactable form on first paint, with no receipt photo pane initially.
3. **Full `!pm` + receipt parity in one place** — supports both itemized `Owe` splits and `Pay back` entries, arithmetic expressions in amount/price fields, **multiple payment entries in a single batch submission**, and optional **in-page receipt photo upload** with AI extraction.
4. **Zero impact on existing flows** — `!pm` (Discord panel, text, audio, image) and `@bot <text>` / audio / reply flows continue working unchanged.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- Bare `@bot` mention in an allowed payment channel replies immediately with a `/pay/{session_id}` link, pre-selecting the channel's linked group (or server ledger).
- `@bot` with an attached image and no text/audio/reply routes directly to the existing receipt-image flow (`start_receipt_image_flow`) instead of replying with a usage hint.
- Opening `/pay/{session_id}` renders the interactive form immediately with no "Loading session…" screen and no initial client-side session fetch.
- Users can create **one or more payment entries** in the same page and submit them together in one atomic batch:
  - **`Owe` entry:** single `Paid by` payer, optional title/reason, currency, `+10%` service charge toggle, one or more line items (with `+`/`-` discount toggle, arithmetic price expressions, per-item owner pills + `All`), and optional in-page receipt photo upload.
  - **`Pay back` entry:** multi-select `Who paid back`, single-select `Paid to`, single amount (with arithmetic expression support), currency, `+10%` service charge toggle, and optional reason — matching `!pm` `pay back` semantics (each selected payer pays back the full amount to the payee).
- In-page receipt upload displays the zoomable pinned receipt photo pane immediately using a local object URL, runs the existing Vision LLM parser (`extract_receipt`) via a backend endpoint, populates items/title/currency/`+10%`, and allows manual editing if parsing fails.
- Submitting posts **one consolidated Discord confirmation embed** with an `Undo` button replying to the original `@bot` message (attaching any uploaded receipt photo(s) when present), updates balances atomically, and writes audit logs through `PaymentPipeline.execute_batch`.

### Non-Goals
- Removing or modifying the `!pm` Discord UI panel (`InputView`), `!pm` text commands, or `!pm` + audio.
- Modifying the existing `!pm` + image web UI (`/session/{session_id}`, `frontend/index.html`, `frontend/app.js`, `POST /api/submit`).
- Modifying `@bot <text>`, `@bot` + audio, `@bot` replying to a text/audio message, or native Discord voice messages.
- Multi-submit / reusable sessions — each `@bot` link is single-use with the existing 2-hour TTL (`SESSION_TTL_SECONDS`).
- `Edit` button on web-submitted Discord confirmations (`allows_edit=False`, `Undo` only, matching receipt sessions).
- Adding a frontend bundler/build step or new Python package dependencies (such as `python-multipart`).

### Anti-Goals
- Showing a "Loading session…" spinner or making a client-side `/api/sessions/...` round-trip before the form is usable on a warm server.
- Waiting on a Firestore write before sending the `@bot` Discord reply.
- Breaking, cluttering, or altering the behavior of the existing `!pm` + image web UI.
- Partial ledger updates or duplicate submissions on double-click/retry.
- Evaluating user-entered math expressions with `eval()` or JavaScript `Function()`.

---

## 3. Constraints

- **Single-process runtime:** `Procfile` runs `web: python src/main.py`. Discord bot and FastAPI/Uvicorn share one asyncio event loop and in-memory `GuildRuntimeManager`.
- **Frontend stack:** Plain HTML, CSS, and native ES modules served from `frontend/`. Frontend math tests run with Node (`tests/test_frontend_math.mjs`); backend tests run with `pytest`.
- **No `python-multipart`:** `pyproject.toml` does not include `python-multipart`, so in-page image uploads use a raw binary HTTP body (`Content-Type: image/*`, max 10 MiB server-side cap) read via `await request.body()`.
- **Public URL requirement:** Requires `APP_PUBLIC_URL` to build `/pay/{session_id}`. If unset, the bot replies with a clear configuration message (matching `start_receipt_image_flow`).
- **Guild & channel gating:** Bare `@bot` uses the exact existing `@bot` gating in `src/main.py` (guild setup complete, bot active, channel in `guild_state.get_allowed_payment_channels()`).
- **Safe arithmetic parsing:** Client and server share identical safe expression parsing rules (no `eval()` / `new Function()`), supporting `+`, `-`, `*`, `/`, parentheses `()` and full-width `（）`, decimals, and unary `+`/`-`, rejecting division by zero, invalid characters, and non-finite outputs.
- **Discord limits:**
  - Confirmation embed descriptions must never exceed Discord's 4096-character limit. Neither `format_confirmation` nor `UndoView` currently enforces this limit, so this work must add safe truncation (preserving `@mentions` and appending a `... and K more` summary) without changing behavior for messages under 4096 characters.
  - Non-boosted Discord servers enforce a 10 MiB total attachment payload limit per message. Receipt attachments must stay within an 8 MiB total budget and fall back cleanly to posting the confirmation embed without files (plus a warning) if Discord rejects the attachments.
  - Discord's per-channel rate limit (~5 messages / 5 seconds) can stall multi-record audit logging to `log_channel` if awaited synchronously during HTTP submit.

---

## 4. Approaches Considered

### Approach 1: Dedicated `/pay/{session_id}` page + write-through cache & HTML-inlined bootstrap *(Selected)*
- Keep `/session/{session_id}`, `frontend/index.html`, `frontend/app.js`, and `POST /api/submit` completely untouched for `!pm` + image.
- Add `frontend/pay.html` + `frontend/pay.js`, sharing `frontend/styles.css` and shared math/expression helpers in `frontend/math.js`.
- Add an in-memory write-through cache to `SessionStore` so bare `@bot` registers a `READY` session (`mode="quick_web"`) in memory immediately, replies in Discord without awaiting Firestore, and persists to Firestore asynchronously in the background.
- Serve `GET /pay/{session_id}` directly from the in-memory cache (falling back to Firestore on restart/miss) with the serialized session JSON inlined into `<script id="initial-session" type="application/json">` so the interactive form renders on first paint with zero loading screen and zero initial fetch.
- Add `POST /api/sessions/{session_id}/parse-receipt` and `POST /api/submit-batch`.
- **Trade-offs:** Zero regression risk to `!pm` + image, fastest reply and first paint, short clean URLs, durable in Firestore. Minor DOM glue duplication between `app.js` and `pay.js` (mitigated by shared `styles.css` and `math.js`).

### Approach 2: Unified `/session/{session_id}` page gated by session `mode`
- Keep one HTML/JS app (`index.html` + `app.js`) and `/session/{session_id}` route, switching UI behavior on `session.mode`, and extending `/api/submit` for batch payloads.
- **Trade-offs:** Maximum UI reuse and single URL scheme, but modifies the 1,559-line `app.js` and existing submit path, introducing regression risk to the `!pm` + image UI that should remain unchanged.

### Approach 3: Stateless HMAC-signed URL (`/pay?t=<token>`) with lazy Firestore writes
- Encode guild/channel/message/user/expiry/nonce into a signed URL token with zero session creation on `@bot`, looking up live scopes from `GuildRuntimeManager` on page load and writing a nonce to Firestore only on submit.
- **Trade-offs:** Zero Firestore writes for ignored links and no background write coordination, but produces long/noisy URLs in Discord and introduces a parallel session/nonce mechanism alongside `SessionStore`.

**Why Approach 1 was selected:** It satisfies both latency requirements (instant Discord reply + instant zero-loading page), keeps the existing `!pm` + image UI completely untouched, and builds cleanly on `SessionStore` and short URLs.

---

## 5. Detailed Design

### 5.1 Discord Mention Trigger & Routing (`src/main.py`, `src/payment/payment_logic.py`, `src/constants.py`)

In `on_nl_payment_message` (`src/main.py`), after existing guild/active/channel gating and resolving `cleaned_text`, `audio_att`, and `referenced_text`:

1. Keep all existing text/audio/reply routing intact: if `cleaned_text` or `referenced_text` or `audio_att is not None`, continue calling `natural_language_payment(...)` unchanged.
2. When `not cleaned_text and not referenced_text and audio_att is None`:
   - Check `msg_image = find_first_image_attachment(getattr(message, "attachments", None))` (direct attachments on the mention message only — builder/author call: do not hijack reply-to-image semantics in this change).
   - Resolve target ledger using `guild_state.resolve_target_ledger(message.channel.id, message.author.id)`. If an error is returned or ledger is `None`, reply with `B(err)`.
   - **If `msg_image is not None`:** call `start_receipt_image_flow(ctx, msg_image, "", guild_state=guild_state, default_ledger=default_ledger)` (reusing the exact existing `!pm` + image flow).
   - **Else (bare `@bot`):** call `start_quick_web_flow(ctx, guild_state=guild_state, default_ledger=default_ledger)`.
3. **`start_quick_web_flow` (`src/payment/payment_logic.py`):**
   - Check `APP_PUBLIC_URL`. If empty, reply with `B("Web payment UI is not configured: APP_PUBLIC_URL is not set.")` and return.
   - Build `scopes = guild_state.build_scopes_for_discord_user(ctx.author.id)` and check that at least one scope has registered users (specifically `default_ledger.users`, or if empty, reply with the standard "No registered users in this ledger yet. Run `!create <name> [@user]` in the main payment channel first." message — matching `UISource`).
   - Compute `default_payer` via `get_mapped_name(ctx.author.id, guild_state.users)` (only if in `default_ledger.users`).
   - Call `create_quick_web_session(...)` (synchronous in-memory registration + background Firestore persistence — see §5.2).
   - Reply immediately to `ctx`:
     ```text
     💳 Payment form ready{group_note}! Open this link to enter:
     {public_url}/pay/{session_id}
     -# This link expires in 2 hours.
     ```
     where `group_note` matches `start_receipt_image_flow` (`" (Group: **{name}** · {base_currency})"` when `not default_ledger.is_main`, else `""`).
4. Update `BOT_INFO_SECTIONS` in `src/constants.py` (`Payment` section) to document bare `@bot` (instant web payment UI) and `@bot` + image (receipt splitter).

---

### 5.2 Zero-Wait Session Creation & Write-Through Cache (`src/session_store.py`, `src/session_service.py`)

Extend `SessionStore` with an internal thread-safe in-memory cache (`_cache: dict[str, dict]`) and optional mode/status parameters while preserving 100% backward compatibility with all existing callers and tests:

1. **Session document schema additions:**
   - `"mode"`: `"receipt"` (default for existing `create_session`) or `"quick_web"`.
   - Existing documents without `"mode"` are treated as `"receipt"`.
   - For `"quick_web"`, initial `"status"` is `"READY"`, `"imageUrl"` is `None`, `"payload"` is `None`, `"llmMeta"` is `None`.
2. **Fast registration + background persistence:**
   - `SessionStore.create_session(...)` accepts optional `status: str = "PROCESSING"`, `mode: str = "receipt"`, and `defer_persist: bool = False`.
   - When `defer_persist=False` (existing receipt flow): writes to Firestore synchronously and stores a deep copy in `_cache`.
   - When `defer_persist=True` (bare `@bot` quick web flow): validates `session_id`, builds the `READY` doc, stores it in `_cache` and records it in `_pending_persist: dict[str, dict]`, and returns immediately with **zero** Firestore I/O.
   - `create_quick_web_session(...)` in `session_service.py` calls `store.create_session(..., status="READY", mode="quick_web", defer_persist=True)` directly (no `asyncio.to_thread` needed since it is pure in-memory), then schedules `track_background_task(asyncio.to_thread(store.flush_deferred_session, session_id))` to persist the document to Firestore asynchronously.
   - `store.flush_deferred_session(session_id)`: writes the cached doc to Firestore using `document(session_id).create(doc)` or guarded `set` if not already flushed, removing it from `_pending_persist`. Uses a per-session lock (or `_cache_lock` around state transitions) so it never overwrites a newer `SUBMITTING`/`SUBMITTED` state if the user submits before the background flush runs.
3. **Cache-first reads (`get_session`):**
   - Check `_cache` first. If found:
     - Check `_is_expired(now, doc.get("expiresAt"))`. If expired, remove from `_cache` and raise `SessionExpiredError`.
     - If `status == "PROCESSING"` and `_is_stale_processing(...)`, fall through to `_recover_stale_processing_txn` and update `_cache`.
     - Otherwise return `copy.deepcopy(doc)` immediately (zero Firestore read).
   - On cache miss, read from Firestore as before and store non-expired result in `_cache`.
   - **Cache freshness note (author call):** Since sessions are single-process (`Procfile`) and single-use, `_cache` is updated on every local transition (`create_session`, `mark_ready`, `mark_error`, `claim_for_submit`, `revert_submit_claim`, `mark_submitted`) and evicted in `cleanup_expired_and_stale()`.
4. **Atomic submit coordination (`claim_for_submit`):**
   - Before running `_claim_in_txn`, if `session_id` is still in `_pending_persist`, flush it synchronously inside `claim_for_submit` (or create it in the transaction if `!snapshot.exists` and present in `_pending_persist`) so fast submissions immediately after `@bot` never fail with 404.
   - Update `_cache` on claim (`SUBMITTING`), revert (`prev_status`), and finalize (`SUBMITTED`).
5. **In-memory upload buffer (`UploadBuffer` in `session_service.py`):**
   - Holds raw uploaded receipt images for `"quick_web"` sessions until submit or session expiration.
   - Structure: keyed by `session_id -> { upload_id: UploadedReceipt(filename, mime_type, data, created_at) }`.
   - Bounds & cleanup (author call): max 10 MiB per uploaded image, max 5 uploads retained per session (oldest evicted if exceeded), cleared on `mark_submitted` and pruned during `session_cleanup_loop` when older than `SESSION_TTL_SECONDS`. Also checks session status after `extract_receipt` completes and refuses to retain bytes if the session became `SUBMITTING`/`SUBMITTED` in the meantime.

---

### 5.3 Instant HTML Bootstrap & Routing (`src/backend.py`, `frontend/pay.html`)

1. **`GET /pay/{session_id}` (`src/backend.py`):**
   - Loads `frontend/pay.html` (cached or read from `frontend_dir / "pay.html"`).
   - Calls `store.get_session(session_id)` (in-memory hit in `<1ms`; `asyncio.to_thread` only needed if cache miss, or safe to call via fast-path helper `store.get_cached_session(session_id)` with `asyncio.to_thread(store.get_session, session_id)` fallback so warm hits avoid even thread-pool dispatch!).
   - If the session has `mode == "receipt"` (e.g., user manually changed `/session/` to `/pay/`), return `RedirectResponse(f"/session/{session_id}", status_code=302)`.
   - Build bootstrap payload:
     - On valid session: `{"ok": True, "session": serialize_session(doc)}` with HTTP `200`.
     - On `SessionNotFoundError`: `{"ok": False, "status": 404, "title": "Session not found", "message": "This payment link is invalid or has already been removed."}` with HTTP `404`.
     - On `SessionExpiredError`: `{"ok": False, "status": 410, "title": "This session has expired", "message": "This payment link has expired. Mention the bot in Discord again to open a new form."}` with HTTP `410`.
   - Safely serialize JSON for HTML `<script>` embedding (escape `<` as `\u003c`, `>` as `\u003e`, `&` as `\u0026`, `\u2028`, `\u2029`) and replace a dedicated placeholder token in `pay.html` (e.g., `<!--INITIAL_SESSION_JSON-->`).
   - Return `HTMLResponse` with `Cache-Control: no-store`.
   - Existing `GET /session/{session_id}`, `GET /api/sessions/{session_id}`, `GET /api/sessions/{session_id}/events`, and `POST /api/submit` remain **unchanged**.
2. **Zero-loading first paint (`frontend/pay.html` + `frontend/pay.js`):**
   - `pay.html` does **not** render a visible "Loading session…" screen by default.
   - `pay.js` reads `#initial-session` synchronously on startup and hydrates `#workspace` (or `#submitted-panel` / `#status-screen` for error/expired/submitted states) immediately — zero `fetch()` and zero `EventSource` on page load.

---

### 5.4 Safe Arithmetic Expression Evaluator (`src/split_math.py`, `frontend/math.js`)

Both backend (`evaluate_amount_expression` in `src/split_math.py`) and frontend (`evaluateAmountExpression` in `frontend/math.js`) implement the exact same safe recursive-descent arithmetic parser:

- **Allowed characters:** `0-9`, `.`, `+`, `-`, `*`, `/`, `(`, `)`, full-width `（`, `）`, and ASCII whitespace.
- **Grammar:**
  - `expr := term (('+' | '-') term)*`
  - `term := unary (('*' | '/') unary)*`
  - `unary := ('+' | '-') unary | primary`
  - `primary := NUMBER | '(' expr ')'`
  - `NUMBER := \d+(?:\.\d+)? | \.\d+`
- **Limits & error cases:**
  - Max expression length: 100 chars; max nesting depth: 16; max tokens: 64.
  - Rejects empty input, invalid characters, malformed numbers (e.g. `1.2.3`, `.`), division by zero (`abs(divisor) < 1e-12`), overflow/non-finite results.
- **Sign toggle interaction on `Owe` item rows:**
  - Same contract as existing `parsePriceInput(raw, sign)`: if the raw expression starts with `-` (after trimming), the expression's own evaluated sign is honored; otherwise if the row's `-` discount toggle is active (`sign < 0`), the evaluated magnitude is negated (`-Math.abs(val)` when positive, preserving negative if expression evaluated negative).
  - Plain numbers like `12.50` continue working identically.
- **On `Pay back` amount input:**
  - Evaluates the expression and requires a finite strictly positive result (`> 0`).
  - Client shows a subtle evaluated preview chip next to the input whenever the user enters an operator (e.g. `= 155.00`) so they can verify their math before submitting.
- **Server-side handling:** `POST /api/submit-batch` accepts either a finite JSON number or a string expression for item `price` and payback `amount`, evaluating strings through `evaluate_amount_expression` so direct API calls and frontend submissions share one authoritative math implementation.

---

### 5.5 Batch Submission Contract & Execution (`src/split_math.py`, `src/session_service.py`, `src/backend.py`, `src/payment/pipeline.py`)

#### Endpoint: `POST /api/submit-batch`

**Request body:**
```json
{
  "sessionId": "<uuid>",
  "ledgerId": "main",
  "entries": [
    {
      "type": "owe",
      "payer": "alice",
      "title": "Dinner",
      "currency": "JPY",
      "serviceCharge": true,
      "items": [
        { "name": "Ramen", "price": 1200, "owners": ["alice", "bob"] },
        { "name": "Coupon", "price": -200, "owners": ["alice", "bob"] }
      ],
      "uploadId": "optional-upload-id"
    },
    {
      "type": "payback",
      "payers": ["bob", "charlie"],
      "payee": "alice",
      "amount": 50,
      "currency": "HKD",
      "serviceCharge": false,
      "reason": "Cash settled"
    }
  ]
}
```

**Validation & computation rules:**
1. Validate `sessionId`, claim session atomically via `store.claim_for_submit(session_id)`, and verify `session_doc.get("mode") == "quick_web"` (rejecting receipt sessions with HTTP 400).
2. Validate `ledgerId` against `session_doc["scopes"]`, guild setup/active state, ledger existence, and group membership (identical authorization checks to `submit_session`).
3. Validate `entries`:
   - Must be a non-empty list, max 15 entries (`MAX_BATCH_ENTRIES = 15`, author call to keep confirmation embeds compact and Firestore writes fast).
   - Every entry must have `type` in `("owe", "payback")`.
   - **`owe` entry:**
     - Clean `title` (collapse whitespace, max 120 chars). Unlike `!pm` + image, an empty `title` stays `""` (no forced `"receipt split"` reason — author call).
     - Validate `serviceCharge` (bool), `currency` (in `SUPPORTED_CURRENCY`), `items` (each price parsed if string via `evaluate_amount_expression`), and run preliminary `compute_split(..., exchange_rate=1.0)` against `valid_users`.
   - **`payback` entry:**
     - Clean `reason` (collapse whitespace, max 120 chars).
     - `payers`: non-empty list of valid user strings (deduplicated preserving order).
     - `payee`: valid user string, must NOT appear in `payers`.
     - `amount`: finite positive number (or expression evaluating to `> 0`).
     - `currency`: in `SUPPORTED_CURRENCY`; `serviceCharge`: bool.
4. **Deduplicated FX conversion (before any ledger mutation):**
   - Collect all unique currencies across `entries` where `currency != base_currency`.
   - Fetch each exchange rate once via `exchange_currency(cur, 1.0, to_cur=base_currency)`. If any lookup fails or returns an invalid rate, revert `SUBMITTING` claim and return HTTP `502` (`ExchangeRateError`).
5. **Build `list[PreparedPayment]`:**
   - For each **`owe`** entry:
     - Recompute `compute_split` with resolved `exchange_rate` (or reuse preliminary if `currency == base_currency`).
     - For each `record` in `split_result.records`: create `PreparedPayment` with `payers=record.debtor`, `payees=split_result.payer`, `operation_text="owe"`, `actual_amount=record.amount`, `reason_text=build_reason_text(clean_title)`, and standard `log_content`.
   - For each **`payback`** entry:
     - Compute `actual_amount = round(amount * (1.1 if service_charge else 1.0) * rate, ROUND_OFF_DP)` (must be `> 0`).
     - `payers_csv = ",".join(payers)` (who paid back).
     - Following `PaymentPipeline.prepare_drafts` pay-back direction swap: create `PreparedPayment` with `payers=payee`, `payees=payers_csv`, `operation_text="pay back"`, `actual_amount=actual_amount`, `reason_text=build_reason_text(clean_reason)`, and `log_content = f"{scope_prefix}{submitted_by}: {payers_csv} pay back {payee} ${actual_amount}{base_cur_suffix}{reason_text}{currency_text}"`.
6. **Confirmation embed 4096-character guard (author call):**
   - Update `format_confirmation` (`src/payment/formatting.py`) so that whenever the assembled confirmation description would exceed Discord's 4096-character embed description limit, it includes as many complete record blocks as fit, appends `-# ... and {remaining} more record(s) (see !history for full details)`, and preserves the trailing `@mentions` line.
   - This guard is a strict no-op for any message `<= 4096` characters (so all existing `!pm` and receipt tests stay unchanged) while guaranteeing large batches never fail with Discord HTTP 400 and never lose their `Undo` button.
7. **Receipt photo attachment & Discord 10 MiB fallback (author call):**
   - Collect unique valid `uploadId`s referenced by submitted `owe` entries from `UploadBuffer` for this `session_id`, keeping files in order while cumulative size stays within an **8 MiB total attachment budget** (safely under Discord's 10 MiB non-boosted server limit). If any referenced images are omitted due to the 8 MiB budget, append a warning note (`"Some receipt photos exceeded Discord's attachment size limit and were omitted."`).
   - Extend `BatchMetadata` (`src/payment/models.py`) with `embed_files: tuple[tuple[str, bytes], ...] = ()` (optional, defaults to empty so all existing callers stay unchanged).
   - In `PaymentPipeline.execute_batch` (`src/payment/pipeline.py`), when `meta.embed_files` is non-empty:
     - Construct fresh `discord.File(io.BytesIO(data), filename=fname)` objects for the send call (re-creating `BytesIO` if `orig_msg.reply` falls back to `channel.send`).
     - Set `undo_view.embed_text.set_image(url=f"attachment://{first_filename}")` when `meta.embed_image_url` is not already set, so the first uploaded receipt renders inline in the embed and any additional uploaded receipts appear as attachments on the same confirmation message.
     - **Attachment failure fallback:** If sending with `files` raises `discord.HTTPException` (e.g., HTTP 413 Payload Too Large), clear `undo_view.embed_text.set_image(url=None)` and retry sending the confirmation embed + `Undo` view **without** `files` (trying `orig_msg.reply` then `channel.send`), appending a warning (`"Balances were recorded, but attaching receipt photo(s) to Discord failed."`) so the confirmation message and `Undo` button are never lost.
8. **Execute, non-blocking audit log delivery, & finalize (author call):**
   - Add optional `background_audit_log: bool = False` parameter to `PaymentPipeline.execute_batch` (default `False` so all existing `!pm`, `/api/submit`, and pipeline tests behave identically).
   - When `background_audit_log=True` (used by `submit_batch_session`): Step 5 (`log_channel.send` for each applied item) is scheduled via `self._get_task_tracker()` after the confirmation embed is sent, logging any failures with `logger.exception` instead of stalling the HTTP response behind Discord's 5-messages/5-seconds channel rate limit.
   - Call `await pipeline.execute_batch(prepared, meta, bot=bot, reply_to=(reply_channel_id, source_message_id), wait_for_undo=False, background_audit_log=True, on_applied=mark_applied, undo_validator=undo_validator)`.
   - Clear `UploadBuffer` entries for `session_id`.
   - Persist `submittedResult` (containing `mode: "quick_web"`, `ledgerId`, `ledgerName`, `baseCurrency`, and `entries` summary with per-entry records & FX rates) via `store.mark_submitted(...)`.
   - Return HTTP `200` with `{"status": "SUBMITTED", "submittedResult": ..., "warning": ...?}`.
   - HTTP error codes match `/api/submit`: `400` validation, `404` not found, `409` conflict/already submitted/bot paused, `410` expired, `502` exchange rate failure.

---

### 5.6 In-Page Receipt Image Upload & Parsing (`POST /api/sessions/{session_id}/parse-receipt`)

- **Client-side optimization (author call):** Before uploading, `pay.js` downscales/re-encodes oversized images (> 2048px on longest edge or > 3 MiB) to JPEG (quality ~0.85) via an offscreen `<canvas>` (falling back to the original file if canvas decode fails, e.g., unsupported HEIC on desktop browsers). This speeds up mobile uploads and keeps attachments well within Discord's 8 MiB budget without adding server-side Pillow dependencies.
- **Request:** `POST /api/sessions/{session_id}/parse-receipt`
  - Headers: `Content-Type: image/jpeg` (or `image/png`, `image/webp`, `image/gif`, `image/heic`, etc.; must start with `image/`), optional `X-Filename` header (sanitized to safe basename).
  - Body: raw binary image bytes (`> 0` bytes, `<= 10 * 1024 * 1024` bytes; HTTP `413` if larger, `400` if empty or non-image MIME).
- **Authorization & state check:**
  - Verify session exists (`404`), not expired (`410`), `mode == "quick_web"` (`400`), and status not in `("SUBMITTING", "SUBMITTED")` (`409`).
- **Processing:**
  - Generate `upload_id = uuid.uuid4().hex[:12]` and run `extract_receipt(image_bytes, mime_type, timeout_seconds=LLM_TIMEOUT_SECONDS)` via `asyncio.wait_for`.
  - After extraction finishes (success or failure), re-check session status: only store `(safe_filename, mime_type, image_bytes)` in `UploadBuffer` under `(session_id, upload_id)` if the session is still active and not `SUBMITTING`/`SUBMITTED` (preventing memory leaks from late responses).
  - **On success:** return HTTP `200`:
    ```json
    {
      "uploadId": "<id>",
      "parsed": true,
      "title": "Ichiran Ramen",
      "currency": "JPY",
      "serviceChargeDetected": false,
      "items": [
        { "id": "item_1", "name": "Tonkotsu Ramen", "price": 980 }
      ]
    }
    ```
    (Currency falls back to the session's default scope base currency if not in `SUPPORTED_CURRENCY`, matching `process_receipt_session`.)
  - **On Vision LLM error/timeout:** log sanitized error (reusing `_sanitize_secret_text` and `_format_processing_error`), still store the image under `upload_id` (if session not submitted) so the user can inspect the photo and attach it on submit, and return HTTP `200`:
    ```json
    {
      "uploadId": "<id>",
      "parsed": false,
      "error": "Could not parse receipt automatically — you can enter items manually."
    }
    ```

---

### 5.7 Frontend UX (`frontend/pay.html`, `frontend/pay.js`, `frontend/styles.css`, `frontend/math.js`)

#### Layout & Visual Structure
- Reuses `frontend/styles.css` visual language (cards, pill buttons, sticky mobile footer + expandable breakdown drawer, desktop inline live summary, submitted confirmation card).
- **Photo pane visibility:**
  - Initially `data-has-photo="false"`: `#receipt-pane` is hidden and `#editor-pane` renders as a clean centered single-column workspace (max-width ~680px on desktop).
  - Once a user uploads a receipt image on any `Owe` entry, `data-has-photo="true"` switches smoothly into the existing responsive layout (pinned top viewer with `Hide / Split / Half / Full` presets on mobile; 2-column split view on desktop `>= 900px`).
  - Uses local `URL.createObjectURL(file)` immediately upon file selection so the zoom/pan photo viewer appears with zero upload wait.
  - Supports pinch-zoom, drag-pan, wheel-zoom, double-tap zoom, and `− / + / Reset` controls (same interaction feel as `app.js`).

#### Multi-Entry Form Flow
- **Top scope card** (shown only when `scopes.length > 1`): Group/Server dropdown showing `Server (HKD)` / `<group> (<CUR>)`. Switching scope updates `users` and `baseCurrency` across all entries, keeping valid payers/owners and pruning non-members (same rules as `applyScopeChange`).
- **Entry cards (`#entries-list`):**
  - Starts with **1 `Owe` entry**, `payer` pre-selected to `defaultPayer` (if linked), `currency` defaulted to active scope's `baseCurrency`, `serviceCharge: false`, and **1 blank item row**.
  - Each card header contains:
    - Entry label (`Payment #1`, `#2`, ...)
    - Segmented toggle: **`Owe`** | **`Pay back`**
    - **`📷 Receipt`** upload button (shown in `Owe` mode; triggers `<input type="file" accept="image/*">`; when a photo is already attached to this entry, shows a clickable thumbnail/pill to focus/replace/remove it)
    - Remove `×` button (shown when `entries.length > 1`)
  - **`Owe` entry body:**
    - `Paid by` single-select user pills
    - `Title`, `Currency` dropdown, `+10% Service` toggle (+ FX conversion hint when currency differs from scope base currency)
    - Inline receipt-parsing banner: shows spinner + `"Reading receipt…"` + a **`Cancel scan`** button (uses `AbortController` to cancel the in-flight `parse-receipt` request while keeping the local photo preview visible for manual entry), or a dismissible warning if `parsed === false`.
    - Items list: item name, `+`/`−` discount sign toggle, price input (supports math expressions like `120+35`, showing `= 155.00` badge when expression contains operators), remove `×`, owner pills + `All`
    - `+ Add item` button
  - **`Pay back` entry body:**
    - `Who paid back` multi-select user pills (author call: tapping someone who is currently selected as `Paid to` deselects them from `Paid to`, and vice versa, preventing self-payback cleanly)
    - `Paid to` single-select user pills
    - `Amount` input (supports math expressions with evaluated `= ...` preview), `Currency` dropdown, `+10% Service` toggle (+ FX hint)
    - `Reason` text input
  - **In-page receipt merge rule (author call):**
    - When `parse-receipt` returns items for an `Owe` entry:
      - If the entry only has untouched blank item row(s), replace them with the parsed items; otherwise append parsed items so manual work is never lost.
      - Fill `title` only if currently empty; set `currency` and `serviceCharge` from parsed values if the user hasn't manually changed them on that entry.
- **Adding entries:**
  - `+ Add payment` button below the entry list appends a new `Owe` entry (defaulting to the current scope's `baseCurrency` and `defaultPayer`, 1 blank item row) and scrolls smoothly to it (capped at `MAX_BATCH_ENTRIES = 15`).
- **Live combined summary & submit:**
  - Client validates every entry in real time using `computeClientSplit` (for `Owe`) and a new `computeClientPayback` (for `Pay back`) in `frontend/math.js`.
  - Desktop inline summary and mobile sticky footer/drawer list every resulting transfer across all entries (e.g. `bob owes alice · HKD 120.00`, `charlie pays back alice · HKD 50.00`), labeling foreign-currency entries clearly with `"Converts CUR → BASE on submit"`.
  - **In-flight receipt scan guard (author call):** While any entry has an active `parse-receipt` request in flight, the `Submit` button is disabled with a clear status hint (`"Waiting for receipt scan… (or tap Cancel scan)"`) so users don't submit half-parsed items or drop the receipt attachment; tapping `Cancel scan` aborts the request and immediately re-enables `Submit`.
  - `Submit` button (labeled `Submit` for 1 entry, `Submit (N)` for `N > 1` entries) is enabled only when **all** entries are valid, no receipt scan is in flight, and the batch produces at least one transfer.
  - On HTTP `200`, transitions to the read-only `Submitted` summary screen showing every recorded entry, FX rates applied, and any warning banner.

---

## 6. What's Left to the Builder

- Exact CSS class names, responsive spacing, and visual styling adjustments inside `frontend/styles.css` (using existing CSS variables and design tokens).
- Whether to extract the receipt zoom/pan viewer logic into a small shared `frontend/viewer.js` module (used by `pay.js`, and optionally untouched in `app.js` to keep `app.js` zero-diff) or implement it directly in `pay.js`.
- Exact Discord audit log `command_text` formatting for quick-web batches (e.g., `@bot (web)` or `@bot (web) <first title>`).
- Exact test file organization and test fixtures across `tests/` (pytest) and `tests/test_frontend_math.mjs` (Node).
- Helper decomposition inside `src/session_service.py` and `src/split_math.py` to keep `submit_session` and `submit_batch_session` sharing scope/guild validation cleanly without altering `/api/submit` behavior.

---

## 7. Post-Review UX Refinement (`!pm`-Style Default Card)

Based on hands-on user testing of `/pay`:

- **Default card mode (`type: "direct"`):** Each new payment card opens directly in a `!pm`-style form (rather than an itemized receipt splitter with `+`/`−` discount toggles):
  - Live sentence preview bar at the top of the card (e.g. `1 owe 2 $1 (gg)` or `1, 3 pay back 2 $50 (cash) [JPY] [+10%]`).
  - Dynamic row labels aligned with the sentence order (`<Row 1> owe/pay back <Row 2>`):
    - `Owe`: **`Who needs to pay?`** (multi-select) and **`Who will get paid?`** (single-select).
    - `Pay back`: **`Who paid back?`** (multi-select) and **`Who received it?`** (single-select).
  - Exact `!pm` multi-select semantics: selecting multiple users in Row 1 with amount `X` records each selected user owing or paying back `X` (label updates to `Amount (each)` when `> 1` user is selected).
  - Inline `Amount` (supporting arithmetic expressions like `100/2`, `100*0.85`), `Currency`, `+10%`, and optional `Reason` without a modal.
  - Caller-first pill ordering (matching `!pm`'s `list_to_options`), starting unselected (`??? owe ??? $0`).
- **Receipt-split mode (`type: "owe"`):** Clicking `📷 Receipt` on any card uploads a receipt photo, reveals the pinned zoomable receipt viewer, and switches that card into the itemized receipt-splitter view (with `Owe`/`Pay back` buttons in the header cleanly switching back to direct mode if desired).
- **Single-location validation:** Per-entry validation messages appear only inside their own card's `.entry-validation-note` (not duplicated into `#validation-banner`).

