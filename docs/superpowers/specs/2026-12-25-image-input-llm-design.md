# Image Input with LLM — Design Spec

**Issue:** [#3 — Image Input with LLM](https://github.com/Jaga7419487/DiscordPaymentBot/issues/3)
**Date:** 2026-12-25
**Status:** Approved

---

## 1. Intent & Why

Today, entering a receipt or group bill into DiscordPaymentBot requires manually calculating each person's share and typing `!pm` commands (or stepping through the Discord button/modal UI). That is slow and error-prone on mobile.

This feature lets group members attach a receipt photo to `!pm` in Discord, receive a clickable session link immediately without waiting 5–8 seconds for a Vision LLM, verify and edit extracted line items side-by-side with the photo on their phone, assign item owners with quick tap chips, and submit once to record the split through the existing payment and Firestore pipeline.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- **Instant Discord handshake:** `!pm` with an image attachment creates a Firestore session and replies immediately with `{APP_PUBLIC_URL}/session/{session_id}` while Vision LLM parsing runs in the background.
- **Real-time web hydration:** The web page displays a loading state while `status == "PROCESSING"` and transitions automatically to `READY` (or `ERROR`) via Server-Sent Events (`GET /api/sessions/{session_id}/events`) with a `GET` polling fallback.
- **Configurable, testable multi-provider Vision LLM:** Support `gemini`, `openai`, and `deepseek` behind a single async provider interface, selectable by environment variables, plus a standalone CLI script (`scripts/test_llm.py`) to test and compare providers against local receipt images without Discord or Firebase credentials.
- **Mobile-first quick-input UI:** Pinned split-pane layout keeping the zoomable/pannable receipt image visible while editing title/currency/`+10%`, selecting the payer via flat pill buttons, editing item names/prices, and toggling item owners via pill chips (`All` included).
- **Safe, idempotent submission:** `POST /api/submit` validates server-side, performs authoritative split math, prevents double-submits atomically via a Firestore transaction, applies aggregated per-debtor `owe` records through the existing payment/Firestore pipeline, posts the confirmation embed with mentions and `UndoView` back to Discord, and locks the session as `SUBMITTED`.
- **Automatic cleanup:** Sessions expire after 2 hours; a background loop deletes expired Firestore `sessions` documents automatically.

### Non-Goals
- Migrating from `!` prefix commands to `/pm` slash commands.
- Supporting multiple image attachments in a single `!pm` message (only the first image attachment is used).
- Implementing issue #4 (class-based codebase refactor) or issue #5 (payment input refactor). New code stays cleanly decoupled so it can be integrated with issue #5 later.
- Building a full multi-page web dashboard (balances, history, bookkeeping).
- Weighted, percentage, or custom non-equal splits on a single item (users can edit/add items if they need custom amounts).

### Anti-Goals
- Never block Discord's `asyncio` event loop on Vision LLM HTTP calls or synchronous Firestore I/O.
- Never expose Firebase service-account credentials, Firebase web config, or direct browser access to Firestore (keeping `users`, `logs`, `bot`, and `bookkeeping` private with zero new security-rule maintenance).
- Never break existing `!pm` single-line text, multi-line text, or Discord button/modal UI flows.
- Never modify `KOYEB_PUBLIC_LINK` usage in `src/ping_worker.py` (it may point to a different instance).
- Never allow duplicate HTTP submissions (double-taps, retries, or two users clicking Submit) to double-charge balances.

---

## 3. Constraints

- **Runtime & tooling:** Python `>=3.11.11`, managed by `uv` (`pyproject.toml`, `uv.lock`). Note: `pyproject.toml` currently pins `httpx~=0.24.1`; adding `google-genai` and `openai` via `uv` may require relaxing/bumping `httpx`.
- **Deployment:** Koyeb via `Procfile` (`web: python src/main.py`). No Node.js build step is required at deploy time.
- **Process model:** `discord.py` (`src/main.py`) and FastAPI/Uvicorn (`src/backend.py`) run concurrently in the same `asyncio` event loop. Note: `on_ready()` in `src/main.py` can fire multiple times on reconnect, so `start_background_tasks` must guard against spawning duplicate FastAPI servers or session-cleanup loops.
- **Database:** Existing Cloud Firestore client initialized in `src/firebase_manager.py` (`db = firestore.client()`). Note: `firebase-admin` Firestore calls are synchronous and must be wrapped with `asyncio.to_thread` when invoked from async code.
- **Gitignore rules:** `.gitignore` ignores `test/` and `*.json`. Unit/integration tests MUST live under `tests/`, and `frontend/` MUST NOT rely on committed `.json` files.
- **Existing constants (`src/constants.py`):**
  - `PAYMENT_CHANNEL_ID`, `LOG_CHANNEL_ID`
  - `SUPPORTED_CURRENCY`, `UNIFIED_CURRENCY` (`"HKD"`)
  - `USER_MAPPING`
  - `ROUND_OFF_DP` (`3`), `EXCHANGE_RATE_ROUND_OFF_DP` (`6`)
  - `TIMEZONE` (`Asia/Hong_Kong`)
  - `UNDO_TIMEOUT` (`3600.0`)
- **Existing payment conventions (`src/payment/payment_logic.py`):**
  - `payment_records` and `user_list` hold the in-memory balance cache and valid user names.
  - `payment_handling(ppl_to_pay, ppl_get_paid, amount, timestamp)` updates `payment_records`, queues Firestore balance updates on `firebase_queue`, and returns formatted Discord diff text.
  - `firebase_manager.write_log(...)` writes payment/manage logs; `log_channel.send(...)` posts audit lines.
  - `UndoView` (`src/payment/payment_ui.py`) provides the Discord Undo button.

---

## 4. Approaches Considered

| Approach | Summary | Trade-offs |
|---|---|---|
| **1. Same repo (`frontend/`) served by FastAPI + Firestore & SSE *(Chosen)*** | Vanilla HTML/CSS/ES modules in `frontend/` served directly by `src/backend.py`. Backend owns Firestore `sessions` and pushes `PROCESSING` → `READY`/`ERROR` via SSE (`GET /api/sessions/{id}/events`) with `GET` polling fallback. | **Pros:** Single repo, single Koyeb deploy, zero Node build step, zero CORS config, clean `/session/{id}` URLs, no exposed Firebase web config or Firestore security rules, trivial local testing. **Cons:** Page load depends on Koyeb being awake (already required for the bot and `POST /api/submit`). |
| 2. Same repo (`frontend/`) deployed to GitHub Pages + FastAPI API | GitHub Actions publishes `frontend/` to `github.io`; frontend calls Koyeb API over CORS and uses query/hash routing (`?session={id}`). | **Pros:** CDN-hosted shell and option for a Node build tool (Vite/React/Tailwind). **Cons:** Requires CORS, two deploy pipelines, two URL env vars, and query/hash routing workarounds on GitHub Pages. |
| 3. Separate GitHub repo for GitHub Pages frontend + API-only backend | Brand-new repo hosts the frontend; this repo only runs the bot, LLM calls, Firestore sessions, and API endpoints. | **Pros:** Clean separation if building a large multi-page web dashboard later. **Cons:** Cross-repo schema coordination, CORS, harder end-to-end testing; unnecessary overhead for this flow. |

**Decision:** The user selected **Approach 1** (same repo `frontend/`, served by FastAPI, Firestore `sessions` collection + SSE).

---

## 5. System Architecture

```mermaid
sequenceDiagram
    autonumber
    participant User as Discord User
    participant Bot as Discord Bot (main.py / payment_logic.py)
    participant FS as Firestore (sessions)
    participant LLM as Vision LLM (gemini / openai / deepseek)
    participant API as FastAPI + EventBus (backend.py)
    participant Web as Mobile Web UI (frontend/)

    User->>Bot: !pm [optional title] + image attachment
    Bot->>FS: Create sessions/{id} (status: PROCESSING)
    Bot-->>User: Instant reply with {APP_PUBLIC_URL}/session/{id}

    par Background extraction
        Bot->>Bot: Download image bytes from Discord CDN (httpx)
        Bot->>LLM: Parse receipt image (structured JSON)
        LLM-->>Bot: ReceiptExtraction
        Bot->>FS: Update sessions/{id} (READY + payload / ERROR)
        Bot->>API: EventBus.publish(session_id, snapshot)
    and User opens link
        User->>Web: Open /session/{id}
        Web->>API: GET /api/sessions/{id}/events (SSE)
        API->>FS: Read current snapshot
        API-->>Web: SSE event: PROCESSING
        API-->>Web: SSE event: READY (imageUrl + payload) [closes]
    end

    Note over Web: User verifies photo, picks payer,<br/>edits items & taps owners
    Web->>API: POST /api/submit
    API->>FS: Transaction: READY/ERROR -> SUBMITTING
    API->>API: Validate & compute per-debtor owe totals (server-authoritative)
    API->>FS: Apply balances (firebase_queue) + write_log
    API->>Bot: Post confirmation embed + UndoView to Discord channel
    API->>FS: Update sessions/{id} (status: SUBMITTED + submittedResult)
    API-->>Web: 200 OK (recorded summary)
```

---

## 6. Detailed Design

### 6.1 Environment Variables (`src/constants.py`)

Keep `KOYEB_PUBLIC_LINK` unchanged for `src/ping_worker.py`. Add:

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `APP_PUBLIC_URL` | For image flow | `""` | Base URL of **this** bot instance used to build `/session/{session_id}` links (trailing slash stripped). |
| `LLM_PROVIDER` | No | `"gemini"` | Active provider: `"gemini"`, `"openai"`, or `"deepseek"`. |
| `LLM_MODEL` | No | Provider default | Optional model ID override for the active provider. |
| `LLM_REASONING_EFFORT` | No | `""` | Optional reasoning effort (`"none"` / `"off"`, `"minimal"`, `"low"`, `"medium"`, `"high"`, `"xhigh"`, `"max"`). When unset, omitted so each model uses its default. |
| `LLM_TIMEOUT_SECONDS` | No | `45` | Timeout (seconds) for downloading the image / calling the Vision LLM. |
| `GEMINI_API_KEY` | If `gemini` | `""` | API key for Google Gemini (`google-genai`). |
| `OPENAI_API_KEY` | If `openai` | `""` | API key for OpenAI (`openai`). |
| `DEEPSEEK_API_KEY` | If `deepseek` | `""` | API key for DeepSeek (`openai` SDK with DeepSeek base URL). |
| `DEEPSEEK_BASE_URL` | No | `"https://api.deepseek.com"` | *(Our call)* Optional override for DeepSeek/OpenAI-compatible routing. |

### 6.2 Discord `!pm` Trigger (`src/main.py`, `src/payment/payment_logic.py`)

- When `!pm` runs inside `PAYMENT_CHANNEL_ID`, `payment_system` inspects `message.message.attachments` for the **first image attachment**, matched by:
  - `attachment.content_type` starting with `"image/"`, **or**
  - lowercase filename extension in `{".png", ".jpg", ".jpeg", ".webp", ".gif"}`.
- **When to enter the image flow:** an image attachment is present **and** the command is neither an inline payment command (`cmd_input`: `len(msg) >= 5`) nor a multi-line payment command (`is_multi_line`).
  - Bare `!pm` + image -> enters image flow with `titleHint = ""`.
  - `!pm dinner @ ichiran` + image (`len(msg) < 5`, i.e., up to 3 words after `!pm`) -> enters image flow with `titleHint = "dinner @ ichiran"`.
  - Full inline `!pm pplA owe pplB 100 ...` + image -> preserves existing text payment flow unchanged.
  - Multi-line `!pm\n...` + image -> preserves existing multi-line text flow unchanged.
- **Validation:** If `APP_PUBLIC_URL` is empty/unset, reply with a clear configuration error and return without creating a session.
- **Instant handshake:**
  1. Generate `session_id = str(uuid.uuid4())`.
  2. Resolve `default_payer = get_mapped_name(message.author.id)` only if that name exists in `user_list` (else `None`).
  3. Snapshot `users = list(user_list)`.
  4. Write `sessions/{session_id}` to Firestore via `asyncio.to_thread` with `status="PROCESSING"`.
  5. Reply in Discord with a clickable link embed or message: e.g., `Processing receipt... [Open Splitter]({APP_PUBLIC_URL}/session/{session_id})` (mentioning it expires in 2 hours).
  6. Spawn `asyncio.create_task(process_receipt_session(...))` (keep a reference in a module-level `set` discarded on completion so the task is never garbage-collected mid-flight, and log any unexpected exception cleanly).
- **Background task (`process_receipt_session`):**
  1. Download raw image bytes using `httpx.AsyncClient(timeout=LLM_TIMEOUT_SECONDS)` from `attachment.url` (downloading server-side guarantees third-party LLM servers never fail trying to fetch signed Discord CDN URLs). Determine MIME type from response header or `attachment.content_type` (fallback `"image/jpeg"`).
  2. Call `extract_receipt(image_bytes, mime_type)` with configured provider/model.
  3. Validate/normalize output: currency uppercased and checked against `SUPPORTED_CURRENCY` (fallback `UNIFIED_CURRENCY` / `"HKD"`); if `title` is empty and `titleHint` is set, use `titleHint`; assign deterministic item IDs (`item_1`, `item_2`, ...).
  4. On success: update Firestore `sessions/{session_id}` with `status="READY"`, `payload=...`, `llmMeta={provider, model, latencyMs}`, `error=None`.
  5. On failure (timeout, download error, missing API key, malformed LLM output, SDK error): log full exception, update Firestore with `status="ERROR"` and a concise user-facing `error` string (never leaking API keys).
  6. Publish the updated snapshot to `SessionEventBus` so any waiting SSE client updates immediately.

### 6.3 Firestore `sessions/{session_id}` Schema & Cleanup

**Collection:** `sessions` (auto-created on first write; no manual Firestore setup or composite index needed).

```json
{
  "sessionId": "3a7f82b1-9c8e-4f11-a391-729b4e101a91",
  "status": "PROCESSING | READY | ERROR | SUBMITTING | SUBMITTED",
  "createdAt": "2026-12-25T14:50:00+08:00",
  "expiresAt": "2026-12-25T16:50:00+08:00",
  "discordInfo": {
    "userId": "635760265975169044",
    "userName": "jaga",
    "channelId": "878318098896281650",
    "messageId": "1455212140129685574"
  },
  "imageUrl": "https://cdn.discordapp.com/attachments/...",
  "users": ["jaga", "larry", "741", "sdr"],
  "defaultPayer": "jaga",
  "titleHint": "Ichiran Ramen",
  "payload": {
    "title": "Ichiran Ramen",
    "currency": "HKD",
    "serviceChargeDetected": true,
    "items": [
      { "id": "item_1", "name": "Tonkotsu Ramen", "price": 98.0 },
      { "id": "item_2", "name": "Gyoza", "price": 42.0 }
    ]
  },
  "llmMeta": {
    "provider": "gemini",
    "model": "gemini-3.5-flash-lite",
    "reasoningEffort": null,
    "latencyMs": 3120
  },
  "error": null,
  "submittedAt": null,
  "submittedResult": null
}
```

- **Timestamps:** Stored as timezone-aware UTC/HKT Firestore timestamp values (converted to ISO-8601 strings in API JSON responses).
- **Expiration:** Sessions expire **2 hours** after `createdAt`. Read and submit endpoints check `now >= expiresAt` and return `410 Gone` even if the periodic cleanup job has not run yet.
- **Stale `PROCESSING` recovery *(our call)*:** Because LLM extraction runs in-process, a restart mid-extraction can leave a session stuck in `PROCESSING`. On bot startup cleanup and when serving `GET /api/sessions/{session_id}` (or SSE), if `status == "PROCESSING"` and `now - createdAt > LLM_TIMEOUT_SECONDS + 30s`, transition the session to `status="ERROR"` with `"Receipt parsing timed out or was interrupted — you can enter items manually."` so users are not blocked from manual entry.
- **Cleanup task:** Started in `start_background_tasks(bot)` (`src/main.py`, guarded so reconnects do not spawn duplicates). Runs once on startup and every **60 minutes**, querying `sessions` where `createdAt < now - 2 hours` (single-field filter, no composite index needed) and deleting matching documents in `asyncio.to_thread`.

### 6.4 Multi-Provider Vision LLM Layer (`src/llm/`) & CLI Tester (`scripts/test_llm.py`)

New package `src/llm/`:
- `models.py`: Pydantic schemas:
  - `ExtractedItem(id: str, name: str, price: float)` — finite non-zero (`price != 0`; negative values represent discounts, coupons, or rebates such as `-20.0`).
  - `ReceiptExtraction(title: str, currency: str, service_charge_detected: bool, items: list[ExtractedItem])`
  - `ExtractionResult(extraction: ReceiptExtraction, provider: str, model: str, reasoning_effort: str | None, latency_ms: int)`
- `prompt.py`: Shared system/user prompt instructions enforcing:
  - Explicitly include the word `"JSON"` in the prompt (required by DeepSeek's `json_object` mode).
  - Extract short merchant/receipt title (empty string if unreadable).
  - Detect 3-letter ISO currency code (e.g. `HKD`, `JPY`, `CNY`, `GBP`, `USD`, `TWD`, `EUR`; default `HKD` if ambiguous).
  - Set `service_charge_detected = true` when the receipt explicitly includes a ~10% service charge line (e.g. `10% SC`, `Service Charge`, `加一`, `服務費`).
  - Extract purchasable line items and **discounts/coupons/rebates as negative-price items** (e.g., `{"name": "Member Discount", "price": -20.0}`). Still **exclude** subtotal, service charge (handled by `service_charge_detected` / `+10%` toggle), payment method, change, and grand total lines.
  - When a line has a small integer quantity `2–5` and the unit price is unambiguous (either printed or `line_total / qty` cleanly divides), expand it into separate rows at the unit price so individuals can claim their own items easily; otherwise keep the line total as a single row (e.g., `"Sushi Platter x6"` or weight-based items).
- `providers.py`: Unified async interface `extract_receipt(image_bytes: bytes, mime_type: str, provider: str | None = None, model: str | None = None, reasoning_effort: str | None = None, timeout_seconds: float | None = None) -> ExtractionResult`.
  - Normalized `reasoning_effort` values (case-insensitive; `"off"` is normalized to `"none"`; empty/unset stays `None`): `"none"`, `"minimal"`, `"low"`, `"medium"`, `"high"`, `"xhigh"`, `"max"`. Invalid values raise `LLMConfigError`.
  - **`gemini`:** `google-genai` SDK (`google.genai.Client(api_key=...)`, async via `client.aio.models.generate_content`), default model **`gemini-3.5-flash-lite`** (GA fast multimodal extraction model replacing retired `gemini-2.5-flash`), structured JSON output using `response_mime_type="application/json"` and `response_schema`. Omit `temperature`. When `reasoning_effort` is set:
    - Gemini 3+ / 4+ models (not starting with `gemini-2.`): pass `types.ThinkingConfig(thinking_level=...)` mapping `none`/`minimal` → `"MINIMAL"`, `low` → `"LOW"`, `medium` → `"MEDIUM"`, `high` → `"HIGH"`, `xhigh` → `"XHIGH"`, `max` → `"HIGH"`.
    - Legacy Gemini 2.5 models (`gemini-2.5-*`): pass `types.ThinkingConfig(thinking_budget=...)` mapping `none` → `0`, `minimal` → `512`, `low` → `1024`, `medium` → `4096`, `high`/`xhigh`/`max` → `8192` (never pass both `thinking_level` and `thinking_budget`).
  - **`openai`:** `openai` `AsyncOpenAI(api_key=...)`, default model **`gpt-5-mini`** (natively supports vision + `reasoning_effort`), base64 data URL image input, `response_format={"type": "json_object"}`, validated through Pydantic. Omit `temperature`. When `reasoning_effort` is set, pass `reasoning_effort=<normalized>` directly on `chat.completions.create(...)`; when unset, omit it completely (so non-reasoning overrides like `gpt-4o-mini` also work).
  - **`deepseek`:** `openai` `AsyncOpenAI(api_key=..., base_url=DEEPSEEK_BASE_URL)` (default `"https://api.deepseek.com"`), default model **`deepseek-flash`** (DeepSeek-V4.1-Flash, native multimodal), base64 data URL image input, `response_format={"type": "json_object"}`, validated through Pydantic (strip markdown code fences defensively if present before JSON parsing). When `reasoning_effort` is unset, omit both `thinking` and `reasoning_effort` (uses model default). When `"none"`/`"off"`, pass `extra_body={"thinking": {"type": "disabled"}}` without `reasoning_effort`. When `"minimal"`/`"low"`/`"medium"`/`"high"`/`"xhigh"`/`"max"`, map `"minimal"` → `"low"` and pass `extra_body={"thinking": {"type": "enabled"}}` + `reasoning_effort=<mapped>`. *(Our call: if a compatible endpoint rejects `response_format`, fail with a clear message or verify in `scripts/test_llm.py`.)*
  - All providers validate the active API key before making a request and raise a clear `LLMConfigError` if missing.
- **Dependencies to add to `pyproject.toml` (via `uv`):** `google-genai` and `openai` (note: `pydantic` is already pulled in transitively by `fastapi`, add explicitly if imported directly; bump `httpx` if required by `uv` resolution).

**CLI test script (`scripts/test_llm.py`):**
- Usage: `uv run python scripts/test_llm.py path/to/receipt.jpg [--provider gemini --provider deepseek] [--model <override>] [--reasoning-effort low]`
- Reads `.env` automatically (via `python-dotenv`) without importing `src/firebase_manager.py` or `src/constants.py` (which eagerly raises if Discord/Firebase env vars are unset — `scripts/test_llm.py` only needs the LLM API key(s)).
- Note for builder: keep `src/llm/` free of imports from `src/constants.py` or `src/firebase_manager.py` so `scripts/test_llm.py` runs standalone with only LLM env vars.
- Prints for each requested provider: provider name, model ID, `reasoning_effort`, latency in ms, extracted JSON (pretty-printed), item sum check, or error message.

### 6.5 FastAPI Endpoints & Submission Pipeline (`src/backend.py`, `src/session_manager.py`)

`start_fastapi(bot)` receives the `discord.py` `Bot` instance from `start_background_tasks(bot)` in `src/main.py` and attaches it to `app.state.bot`.

| Method & Path | Behavior |
|---|---|
| `GET /session/{session_id}` | Serves `frontend/index.html` (HTML shell; actual session data/status is fetched via API/SSE so invalid/expired IDs render clean in-app error screens). |
| `GET /static/...` | `StaticFiles(directory="frontend")` serving `styles.css`, `app.js`, etc. |
| `GET /api/sessions/{session_id}` | Returns sanitized session JSON (`404` if missing, `410` if expired). |
| `GET /api/sessions/{session_id}/events` | SSE (`text/event-stream`). Sends current session JSON immediately as `event: session`. If `status == "PROCESSING"`, waits on `SessionEventBus` (with a 2s Firestore safety-poll fallback and 15s `: keepalive` comment) and emits updates until `status != "PROCESSING"`, then closes cleanly. Returns `404`/`410` JSON before starting stream if missing/expired. |
| `POST /api/submit` | Validates and records the split (contract below). |

**`POST /api/submit` request body:**
```json
{
  "sessionId": "3a7f82b1-9c8e-4f11-a391-729b4e101a91",
  "payer": "jaga",
  "title": "Ichiran Ramen",
  "currency": "HKD",
  "serviceCharge": true,
  "items": [
    { "name": "Tonkotsu Ramen", "price": 98.0, "owners": ["jaga", "larry"] },
    { "name": "Gyoza", "price": 42.0, "owners": ["larry", "741"] }
  ]
}
```

**`POST /api/submit` server flow:**
1. **Atomic state transition (`READY` | `ERROR` → `SUBMITTING`):**
   - Run a Firestore transaction on `sessions/{session_id}`:
     - Missing doc → `404 Not Found`.
     - Expired (`now >= expiresAt`) → `410 Gone`.
     - `status in ("SUBMITTING", "SUBMITTED")` → `409 Conflict`.
     - `status == "PROCESSING"` → `409 Conflict` ("Still parsing receipt; wait or retry shortly").
     - `status in ("READY", "ERROR")` → update `status = "SUBMITTING"` and commit.
     *(Allowing `ERROR` → `SUBMITTING` lets users complete the split manually using the receipt image even if the LLM failed.)*
2. **Server-side validation & math (inside `try`; on validation error, revert status back to previous `READY`/`ERROR` and return `400`):**
   - `payer` must exist in `payment_logic.user_list`.
   - `currency` uppercased must exist in `SUPPORTED_CURRENCY`.
   - `items` must be non-empty; each item must have finite non-zero `price` (`price != 0`; negative allowed for discounts/coupons/rebates) and at least one valid owner in `user_list` (deduplicate owners per item).
   - Split each item equally across its deduplicated owners: `share = item.price / len(owners)`.
   - Accumulate per-owner net subtotals; exclude `payer` (you cannot owe yourself).
   - If **any non-payer debtor's net subtotal is `< 0`**, revert session status (`SUBMITTING` → previous `READY`/`ERROR`) and return `400 Bad Request` naming the debtor so accidental misassigned discounts never silently drop money or invert debts.
   - Apply service charge (`* 1.1` if `serviceCharge` is `True`) and convert currency using `exchange_currency(currency, 1.0)` **called once for the whole submission** when `currency != UNIFIED_CURRENCY` (avoiding N duplicate API calls to Open Exchange Rates).
   - Round each debtor's final HKD amount to `ROUND_OFF_DP` (3 d.p.). Skip debtors whose rounded net amount is `0` (settled by discounts).
   - Require at least 1 debtor with final HKD amount `> 0` (otherwise revert status and return `400`).
3. **Apply payment records & logs:**
   - Reason string: `title.strip()` (truncated reasonably, e.g. 120 chars) or `"receipt split"` if blank, formatted via existing `build_reason_text(...)`.
   - Currency text via existing `build_currency_text(currency, exchange_rate)`.
   - For each `(debtor, actual_amount)` (in deterministic order):
     - Call `payment_logic.payment_handling(debtor, payer, actual_amount, msg_time)` (reusing the existing balance cache and `firebase_queue`).
     - Format `log_content = f"{submitted_by_label}: {debtor} owe {payer} ${actual_amount}{reason_text}{currency_text}"` (using `discordInfo.userName`).
     - Write payment log via `asyncio.to_thread(firebase_manager.write_log, "payment", "payment", discordInfo["userName"], f"!pm (image) {title}".strip(), msg_time, payers=debtor, operation="owe", payees=payer, amount=actual_amount, reason=reason_text, cancelled=False, sessionId=session_id)`.
     - Post `log_content` to `LOG_CHANNEL_ID`.
   - Note: `payment_handling` modifies `payment_records` synchronously in the single event loop with no `await` inside, preventing races between concurrent submits.
4. **Discord confirmation + non-blocking `UndoView`:**
   - Build combined summary embed (matching existing multi-line style: `` `{log_content}`\n-# Updated:\n{update} `` blocks joined by `\n\n`, plus deduplicated mentions for all debtors and `payer`). Attach the receipt thumbnail/image (`embed.set_image(url=session["imageUrl"])`) on the confirmation embed if the URL is present. *(Our call: reuse the signed Discord CDN URL rather than re-uploading bytes — the embed preview naturally expires after ~24h, matching issue #3 and the existing `!image` POC, while the confirmation replies directly to the user's original `!pm` message which permanently holds the attachment.)*
   - Fetch the original `channel` (`bot.get_channel` / `bot.fetch_channel`) and try to `reply()` to the original `messageId`; fall back to `channel.send()` if the original message was deleted or unfetchable.
   - Attach `UndoView(owner_id=int(discordInfo["userId"]), show_edit_btn=False, response_content=combined_response)`.
   - Spawn an `asyncio.create_task` to await `undo_view.wait()` and, if undone, reverse every applied transaction in reverse order, call `firebase_manager.update_log(log_ref, cancelled=True)`, send `__UNDO__` lines to `LOG_CHANNEL_ID`, write `"manage"` undo logs, and reply `"All records have been undone!"` (or `"Undo has been executed!"` for a single record).
   - *(Note: Discord `UndoView` is in-memory and behaves identically to existing `!pm` — it works until timeout or bot restart.)*
5. **Finalize session:**
   - Update Firestore `sessions/{session_id}` with `status="SUBMITTED"`, `submittedAt`, and `submittedResult` (payer, title, currency, serviceCharge, exchangeRate, records list).
   - Publish updated state to `SessionEventBus`.
   - Return `200 OK` with `{ "status": "SUBMITTED", "submittedResult": ... }`.

*Failure safety after step 1:* If an unexpected exception occurs **before** any `payment_handling` call runs, revert `status` back to `prev_status` (`READY` or `ERROR`) so the user can retry. If an error occurs while posting the Discord confirmation **after** balances were already updated, still mark the session `SUBMITTED` (recording a warning field) and log the exception so the user cannot accidentally double-charge by retrying.

### 6.6 Mobile-First Web Frontend (`frontend/`)

Files:
- `frontend/index.html` — page shell with mobile viewport (`width=device-width, initial-scale=1, viewport-fit=cover`).
- `frontend/styles.css` — responsive CSS (mobile `< 900px` pinned split-pane, desktop `>= 900px` two-column).
- `frontend/app.js` — vanilla ES module handling SSE/polling, zoom/pan gesture state, item/owner editing, live split math preview, breakdown drawer, and `POST /api/submit`.

#### Mobile layout (`< 900px`, `100dvh` height)
```text
+-----------------------------------+
| [Receipt Photo — pan/pinch zoom]  |  <- Pinned top pane (~35dvh default)
|   Tonkotsu Ramen       98.00      |     + subtle -, +, Reset zoom overlay
|   Gyoza                42.00      |
+--- [ Hide | Split | Half | Full ]-+  <- 1-tap height presets
| Paid by: (jaga) [larry] [741] ... |  <- Independently scrollable area
| [Ichiran Ramen]  [HKD v] [+10% ✓] |
| --------------------------------- |
| [ Tonkotsu Ramen  ] [+] [98.0] x  |
| (jaga) (larry) [741] [sdr] [All]  |
| --------------------------------- |
| [ Member Discount ] [−] [20.0] x  |  <- Subtle discount tint when negative
| [jaga] (larry) (741) [sdr] [All]  |
| [ + Add item ]                    |
+-----------------------------------+
| 2 owe jaga · HKD 100.10 ^ [Submit]|  <- Sticky footer (tap ^ for breakdown)
+-----------------------------------+
```

- **Receipt height presets:** `Hide` (`0%`), `Split` (`35dvh`, default), `Half` (`50dvh`), `Full` (`82dvh`).
- **Image gestures:** Native pointer-event pan & pinch-zoom (plus `-` / `+` / `Reset` buttons) with `touch-action: none` on the image canvas so zooming the photo never scrolls the form pane.
- **Payer selection:** Flat wrapped pill buttons showing `users` from the session, pre-selecting `defaultPayer` (if present).
- **Currency dropdown:** Common currencies pinned at top (`HKD`, `JPY`, `CNY`, `TWD`, `USD`, `GBP`, `EUR`, `SGD`, `KRW`, `THB`, `AUD`, `CAD`) followed by the remaining currencies returned from the backend (`supportedCurrencies` field on session GET/SSE response — avoids committing a `.json` file or duplicating `constants.py` in JS).
- **Item cards:** Editable name input, compact 1-tap `+` / `−` sign toggle button (so negative discounts work reliably on iOS Safari where `inputmode="decimal"` omits a minus key), numeric price input (`inputmode="decimal"`, parsing a typed leading `-` seamlessly as well), remove `×` button, and flat member owner pill chips plus an `All` toggle chip. Negative/discount items carry a subtle distinct visual tint.
- **Validation hints:** Highlight items with missing/`0` price or zero owners, and show an inline error naming any non-payer debtor whose net total is `< 0`. Disable **Submit** until payer is chosen, at least 1 valid non-zero item exists, every item has at least 1 owner, no non-payer debtor has a negative net total, and at least 1 non-payer owes `> 0`. Debtors whose net total rounds to `0` are omitted from the "owes" count without error.
- **Sticky footer & breakdown sheet:** Shows `N owe <payer> · <CUR> <total_owed>` (client preview; for non-HKD displays original currency and notes conversion to HKD happens on submit). Tapping the summary toggles an expandable breakdown drawer showing each debtor's calculated share.
- **Desktop layout (`>= 900px`):** Two-column grid: left sticky zoomable receipt viewer (`~45%`), right scrollable form + inline live breakdown + Submit bar (`~55%`).

#### UI States
- **`PROCESSING`:** Shows the receipt image preview immediately alongside a clean spinner / "Reading receipt items..." indicator. Connects to `EventSource("/api/sessions/{id}/events")`; falls back to polling `GET /api/sessions/{id}` every 2.5s if SSE errors out.
- **`READY`:** Full interactive splitter pre-populated with `payload` (`title`, `currency`, `serviceChargeDetected` → `+10%` toggle, `items`) and `defaultPayer`.
- **`ERROR`:** Prominent dismissible error banner explaining LLM extraction failed, while keeping the receipt image and full manual editor active (`+ Add item` ready with one blank row) so users can still finish splitting.
- **`SUBMITTING`:** Disables Submit button and shows progress spinner to prevent double taps.
- **`SUBMITTED`:** Read-only confirmation card showing recorded debtor amounts (in HKD, plus original currency/rate when converted) and a note that the summary was posted to Discord.
- **`410 Gone` / `404 Not Found`:** Clean centered message ("This session has expired" / "Session not found").

---

## 7. What's Left to the Builder

- Exact CSS color palette, typography, spacing, and visual polish (maintain high contrast, mobile-friendly `>= 44px` tap targets where practical, and readable dark/light styling).
- Exact wording of the Vision LLM prompt within the rules defined in §6.4.
- Test organization under `tests/` (mocking Firestore, `httpx`, LLM SDKs, and Discord objects).
- Whether `supportedCurrencies` is served on the session JSON payload or a lightweight `GET /api/config` endpoint (either avoids duplicating `SUPPORTED_CURRENCY` in JS and avoids `.json` files).
- Minor implementation details of `SessionEventBus` (e.g., `dict[str, set[asyncio.Queue]]` with cleanup in `finally`).

---

## 8. User Setup After Implementation

- **Firestore:** **No manual setup required.** The `sessions` collection is created automatically on the first `!pm` + image command, and the cleanup query filters on a single field (`createdAt`), so no composite index is needed.
- **Environment variables to set** (in `.env` locally and on Koyeb):
  - `APP_PUBLIC_URL` — this bot instance's public base URL (separate from `KOYEB_PUBLIC_LINK`).
  - `LLM_PROVIDER` — `gemini` (default), `openai`, or `deepseek`.
  - `LLM_MODEL` — optional override if you want a model other than the default (`gemini-3.5-flash-lite` / `gpt-5-mini` / `deepseek-flash`).
  - `LLM_REASONING_EFFORT` — optional reasoning effort (`none` / `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`). Omit to use the model default.
  - API key for the provider(s) you want to use/test: `GEMINI_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY` (and optional `DEEPSEEK_BASE_URL` if not using `https://api.deepseek.com`).
- **Testing providers locally:** Run `uv run python scripts/test_llm.py <receipt-image> --provider gemini --provider openai --provider deepseek --reasoning-effort low` to compare outputs and latency.
