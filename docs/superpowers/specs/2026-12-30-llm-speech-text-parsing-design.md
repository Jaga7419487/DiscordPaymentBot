# LLM-Based Speech & Text Payment Parsing — Design Spec

**Issue:** [#8 — LLM-based Speech/Text To Command Parsing](https://github.com/Jaga7419487/DiscordPaymentBot/issues/8)
**Date:** 2026-12-30
**Status:** Approved
**Builds on:**
- [2026-12-25-image-input-llm-design.md](2026-12-25-image-input-llm-design.md) (multi-provider `src/llm/`, CLI testing)
- [2026-12-26-payment-refactor-design.md](2026-12-26-payment-refactor-design.md) (unified `PaymentPipeline`, `router.py`, `sources/`)
- [2026-12-26-multi-server-and-groups-design.md](2026-12-26-multi-server-and-groups-design.md) (`GuildRuntimeManager`, `GuildState`, scoped ledgers, `InputView` Row-4 group selector)

---

## 1. Intent & Why

Recording a payment in `DiscordPaymentBot` today requires either memorizing exact `!pm` command syntax (`!pm alice,bob owe jaga 100 -JPY sc dinner`), stepping through multiple Discord dropdowns and modals (`!pm`), or photographing a physical receipt (`!pm` + image). When users dictate on mobile via phone STT or send a quick Cantonese/English voice message while out with friends, memorizing syntax or tapping through empty dropdowns creates friction.

This feature adds natural-language **free-text** and **audio/voice** payment parsing powered by an LLM — scoped strictly to payments (`!pm`) — so members can speak or type casually in Cantonese/English, see what the bot understood, make any quick inline edits in the existing payment UI panel, and confirm with one tap before balances are mutated.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- **Payments-only (`!pm`) natural-language parsing:** Parse casual free-form text and audio (Cantonese, English, and mixed Cantonese/English) into structured payment drafts (`ppl_to_pay`, `owe`/`payback`, `ppl_get_paid`, per-person `amount`, `+10%` `service_charge`, `currency`, `reason`, and optional `target_group`).
- **Three intuitive Discord entry points** (all respecting server setup, paused state, and payment channel rules):
  1. **`@paymentbot <free text>`** (and replying **`@paymentbot`** to an earlier text or voice/audio message) in allowed payment channels.
  2. **Native Discord Voice Message** (`message.flags.voice`) sent directly in an allowed payment channel — auto-detected and parsed with zero extra mention/reply step.
  3. **`!pm [-g group] [optional note]` + audio file attachment** — mirrors the existing `!pm` + receipt image trigger.
- **Preview + Confirm reusing the payment UI panel:**
  - **1 parsed payment** (including multi-debtor equal splits like `alice,bob owe jaga 100` and partial parses with missing fields) opens the existing [`InputView`](../../src/payment/payment_ui.py) pre-filled with the parsed fields and a `Heard: "..."` transcript note for audio — enabling immediate 1-tap **Enter** when complete, instant inline edits (including group switching on Row 4), or **Cancel**.
  - **2+ distinct payments** in one message opens a compact `ConfirmBatchView` preview embed (with `Heard: "..."` for audio, itemized list, and any skipped-entry warnings) with **Confirm All** and **Cancel** buttons.
  - Confirmed payments execute through the existing [`PaymentPipeline`](../../src/payment/pipeline.py) (FX conversion, atomic balance updates, Firestore logs, audit channel, and `UndoView`).
- **Payment usernames only, zero hardcoded pronunciations:** Pass **only** the registered payment service usernames (`valid_users`) plus the speaker's own linked payment username (so *"I / me / 我"* resolves automatically) and the caller's authorized group names. Never send Discord nicknames/handles and never hardcode per-user pronunciation hints in the prompt.
- **Per-modality LLM configuration in `.env`:** Allow independent provider, model, and reasoning-effort overrides for **image** (`LLM_IMAGE_*`), **audio** (`LLM_AUDIO_*`), and **text** (`LLM_TEXT_*`), while staying 100% backward compatible with the existing shared `LLM_PROVIDER`, `LLM_MODEL`, and `LLM_REASONING_EFFORT` defaults.
- **Standalone local CLI testing:** Add `scripts/test_payment_llm.py` so real Cantonese voice clips and free-text inputs can be tested and benchmarked across providers without Discord or Firebase credentials.

### Non-Goals
- Natural-language parsing for non-payment commands (`!list`, `!history`, `!users`, `!groups`, `!create`, `!delete`, `!group edit`, `!setup`, etc.).
- Per-user custom pronunciation aliases or nickname tables stored in Firestore.
- Feeding Discord display names, server nicknames, or Discord usernames to the LLM.
- Supporting free-text `@paymentbot` or voice payments in Discord DMs (payments are strictly server-scoped).
- Dedicated two-step Gemini STT (`gemini-transcribe-1`) toggle mode (single-step multimodal Gemini was chosen for latency and direct acoustic-to-username matching).
- Rewriting `src/main.py` into `commands.Cog` classes or changing receipt image splitting (`frontend/` / `session_service.py`).

### Anti-Goals
- **Never mutate balances, ping other users, or write payment logs without explicit user confirmation** (Enter in `InputView` or Confirm All in `ConfirmBatchView`).
- **Never trigger on native Voice Messages outside configured payment channels** (or in unconfigured/paused servers) — casual voice notes in `#general` must be silently ignored.
- **Never fire `@paymentbot` parsing on accidental Discord reply-pings** where a user replies to a bot message without actually typing `<@bot_id>` in `message.content`.
- **Never block Discord's `asyncio` event loop** on audio downloads, LLM HTTP calls, FX lookups, or synchronous Firestore I/O.
- **Never leak API keys** (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `BOT_KEY`) in Discord messages, logs, or raised exceptions.
- **Never let cross-provider env inheritance send a mismatched model ID** (e.g., if `LLM_PROVIDER=openai`, `LLM_MODEL=gpt-5-mini`, and `LLM_AUDIO_PROVIDER=gemini` with `LLM_AUDIO_MODEL` unset, audio must resolve to `DEFAULT_MODELS["gemini"]`, not `gpt-5-mini`).
- **Never break existing `!pm` single-line text, multi-line text, Discord UI, `!pm` + receipt image, or existing `scripts/test_llm.py` CLI behavior.**

---

## 3. Constraints

- **Runtime & dependencies:** Python `>=3.11.11` managed by `uv`, `discord.py` (`2.7.1` installed, `discord~=2.3.2` in `pyproject.toml`; `MessageFlags.voice` is available), `google-genai>=3.12.0`, `openai>=2.54.0`, `httpx>=0.24.1,<1`, `pydantic>=2.13.5`. No new third-party dependencies are required.
- **Deployment:** Koyeb (`Procfile: web: python src/main.py`), running `discord.py` and FastAPI/Uvicorn in one `asyncio` event loop. Memory is constrained, so downloaded audio must be bounded (`MAX_AUDIO_BYTES = 15 MB`).
- **Inline audio limits:** Gemini inline audio (`types.Part.from_bytes`) supports up to 20 MB total request size and accepts `audio/ogg`, `audio/opus`, `audio/mp3`, `audio/mpeg`, `audio/m4a`, `audio/wav`, `audio/webm`, `audio/flac`, `audio/aac`. OpenAI Audio Transcriptions supports up to 25 MB (`ogg`, `mp3`, `m4a`, `wav`, `webm`, `flac`, `mp4`, `mpga`, `mpeg`). Capping downloads at **15 MB** safely covers both providers and all normal Discord voice notes.
- **Discord UI limits:**
  - `InputView` already uses all 5 ActionRows (`row=0..4`) when `scopes` has `> 1` ledger. Any transcript/status display must live inside the embed description/footer rather than adding a new ActionRow.
  - `discord.ui.Select` holds at most 25 options (`InputView` already slices `ordered[:25]`); pre-selected `default=True` options must only be marked for values present in those visible options.
  - Discord embed description cap is 4096 chars (and plain messages 2000 chars); displayed transcripts and batch previews must be safely truncated.
- **Module isolation:** `src/llm/` must remain free of imports from `src/constants.py` and `src/firebase_manager.py` so `scripts/test_llm.py`, `scripts/test_payment_llm.py`, and `tests/test_llm.py` run without Discord or Firebase credentials.
- **Existing ledger semantics:** In `PaymentLedger.apply_transfer(ppl_to_pay, ppl_get_paid, amount, timestamp)`, each comma-separated name in `ppl_to_pay` owes `amount` individually to `ppl_get_paid`. Therefore `PaymentDraft.amount` is **always the per-debtor amount** (before `+10%` surcharge and before FX conversion).

---

## 4. Approaches Considered

| Approach | Summary | Trade-offs |
|---|---|---|
| **1. Single-Step Multimodal LLM *(Chosen)*** | Unified `parse_payment_input(...)` in `src/llm/`. Text runs 1 structured JSON call on the active provider (`gemini`, `openai`, `deepseek`). Audio on `gemini` sends inline audio bytes + prompt (with `valid_users`, `speaker`, groups) in **1 call** returning both `transcript` and parsed payment(s). Audio on `openai` uses 2-step `audio.transcriptions.create` (with `valid_users` vocabulary prompt) → text parser. Audio on `deepseek` returns a clear unsupported-provider message. | **Pros:** Lowest audio latency (1 round-trip on Gemini), simplest architecture, and Gemini hears raw Cantonese/English audio *while* seeing the exact `valid_users` list so spoken letters/phonetics (`S-D-R`, `"je-ga"`) match directly without an intermediate STT corrupting names into unrelated characters. **Cons:** Relies on general multimodal Gemini ASR rather than a dedicated STT endpoint. |
| 2. Two-Step Dedicated STT → Text LLM | All audio runs through `gemini-transcribe-1` (`v1beta`, `custom_vocabulary=valid_users`) or OpenAI Transcribe first, then feeds the transcript into the text-to-payment LLM parser. | **Pros:** Dedicated Cantonese ASR (`yue-Hant-HK`) with explicit `custom_vocabulary` biasing; audio and text share one parsing stage and can mix STT/text providers. **Cons:** Adds a second sequential API hop (+0.5–1.5s latency); if STT mangles a spoken username into distant Chinese characters, the second LLM cannot listen to the audio to recover. |
| 3. Hybrid (Direct Default + Optional STT Toggle) | Implement Approach 1 as default plus an `LLM_AUDIO_MODE=direct\|transcribe` toggle enabling Approach 2 for local A/B comparison. | **Pros:** Enables side-by-side benchmarking of direct multimodal vs. `gemini-transcribe-1` via env var. **Cons:** Adds extra API surface (`v1beta` Interactions/transcription client path) and maintenance cost before direct multimodal has been shown insufficient. |

**Decision:** The user selected **Approach 1**, with separate per-modality model configuration in `.env` (image vs. audio vs. text, falling back to shared `LLM_*` defaults).

---

## 5. Glossary

- **`Task / Modality` (`"image" | "text" | "audio"`):** The LLM workload type used to resolve per-modality `.env` configuration (`LLM_IMAGE_*`, `LLM_TEXT_*`, `LLM_AUDIO_*`) before falling back to shared `LLM_*` defaults.
- **`ParsedPaymentEntry`:** One raw payment record emitted by the LLM (possibly partial, with `ppl_to_pay: list[str]`, `operation: "owe" | "payback"`, `ppl_get_paid: str | None`, `amount: float | None`, `service_charge: bool`, `currency: str | None`, `reason: str`).
- **`PaymentParseExtraction`:** Structured JSON response from the LLM containing `transcript`, optional `target_group`, `payments: list[ParsedPaymentEntry]`, and optional `notes`.
- **`Native Voice Message`:** A Discord message sent via Discord's built-in voice recorder, identified by `message.flags.voice == True` and an attached OGG/Opus audio file.
- **`MessageContextAdapter`:** Lightweight adapter wrapping a `discord.Message` so `on_message` triggers (`@paymentbot` mentions and native Voice Messages) share the exact same `PaymentPipeline` and `UISource` execution paths as `!pm`.
- **`ConfirmBatchView`:** Owner-gated Discord `View` displaying 2+ LLM-parsed payments with **Confirm All** and **Cancel** buttons.

---

## 6. System Architecture & Flows

```mermaid
sequenceDiagram
    autonumber
    participant User as Discord User
    participant Main as Bot (main.py)
    participant Pipe as PaymentPipeline / LLMSource
    participant LLM as LLM Layer (src/llm/)
    participant UI as InputView / ConfirmBatchView
    participant Ledger as PaymentLedger + Firestore

    alt Free text (@bot ...) or Reply @bot
        User->>Main: @paymentbot 我同alice食飯三百蚊加一
        Main->>Main: Strip <@bot>, resolve reply ref & linked <@user> IDs
    else Native Voice Message in payment channel
        User->>Main: [Voice Message .ogg] (flags.voice=True)
    else !pm + audio attachment
        User->>Main: !pm [-g group] [note] + audio file
        Main->>Pipe: classify() -> "audio"
    end

    Main->>Pipe: Guard check (guild, setup, active, payment channel)
    Pipe-->>User: Instant status reply ("Parsing..." / "Listening...")

    opt Audio input
        Pipe->>Pipe: Validate size <= 15 MB & download bytes (httpx)
    end

    Pipe->>LLM: parse_payment_input(text, audio_bytes, valid_users, speaker, groups, base_currency)
    LLM-->>Pipe: PaymentParseExtraction (transcript, target_group, payments, notes)

    alt 0 payments parsed
        Pipe-->>User: Edit status msg: Heard (if audio) + "Couldn't find a payment..."
    else 1 payment parsed (complete or partial)
        Pipe-->>User: Edit status msg -> pre-filled InputView (+ Heard/note)
        User->>UI: Optional inline edits -> click Enter (or Cancel)
        UI-->>Pipe: AcquireResult(drafts=[draft], allows_edit=True)
    else 2+ payments parsed
        Pipe-->>User: Edit status msg -> ConfirmBatchView (+ Heard/warnings)
        User->>UI: Click Confirm All (or Cancel)
        UI-->>Pipe: AcquireResult(drafts=[...], allows_edit=False)
    end

    opt Confirmed
        Pipe->>Pipe: Re-validate live guild/active/group/members
        Pipe->>Ledger: prepare_drafts() -> execute_batch() -> UndoView
    end
```

---

## 7. Detailed Design

### 7.1 Per-Modality LLM Environment Configuration

Keep all existing shared variables unchanged as defaults, and add optional per-modality overrides (`IMAGE`, `AUDIO`, `TEXT`):

| Variable | Required | Default / Fallback | Purpose |
|---|---|---|---|
| `LLM_PROVIDER` | No | `"gemini"` | Shared default provider (`gemini`, `openai`, `deepseek`). |
| `LLM_MODEL` | No | Provider default | Shared default model override (only applied when the resolved provider equals `LLM_PROVIDER`). |
| `LLM_REASONING_EFFORT` | No | `""` (model default) | Shared default reasoning effort (`none`/`off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`). |
| `LLM_TIMEOUT_SECONDS` | No | `45` | Shared timeout (seconds) for downloading media and calling the LLM. |
| `LLM_IMAGE_PROVIDER` | No | Falls back to `LLM_PROVIDER` | Provider override for receipt image parsing (`!pm` + image). |
| `LLM_IMAGE_MODEL` | No | Falls back to `LLM_MODEL` (if same provider) else provider default | Model override for receipt image parsing. |
| `LLM_IMAGE_REASONING_EFFORT` | No | Falls back to `LLM_REASONING_EFFORT` | Reasoning effort override for receipt image parsing. |
| `LLM_AUDIO_PROVIDER` | No | Falls back to `LLM_PROVIDER` | Provider override for audio/voice payment parsing (`!pm` + audio, Voice Messages, `@bot` + audio). |
| `LLM_AUDIO_MODEL` | No | Falls back to `LLM_MODEL` (if same provider) else provider default | Model override for audio/voice payment parsing. |
| `LLM_AUDIO_REASONING_EFFORT` | No | Falls back to `LLM_REASONING_EFFORT` | Reasoning effort override for audio/voice payment parsing. |
| `LLM_TEXT_PROVIDER` | No | Falls back to `LLM_PROVIDER` | Provider override for free-text payment parsing (`@bot <text>`). |
| `LLM_TEXT_MODEL` | No | Falls back to `LLM_MODEL` (if same provider) else provider default | Model override for free-text payment parsing. |
| `LLM_TEXT_REASONING_EFFORT` | No | Falls back to `LLM_REASONING_EFFORT` | Reasoning effort override for free-text payment parsing. |
| `OPENAI_TRANSCRIBE_MODEL` | No | `"gpt-4o-mini-transcribe"` | Transcription model used when `openai` handles audio input. |
| `GEMINI_API_KEY` / `OPENAI_API_KEY` / `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` | Per active provider | `""` / `"https://api.deepseek.com"` | Existing provider credentials (shared across all modalities). |

#### Resolution Rules (`resolve_llm_config` in `src/llm/providers.py`)

For `task: Literal["image", "text", "audio"]` (uppercase prefix `TASK = task.upper()`):
1. **`base_env_provider`**: `(os.getenv("LLM_PROVIDER") or "").strip().lower() or "gemini"`.
2. **`task_env_provider`**: `(os.getenv(f"LLM_{TASK}_PROVIDER") or "").strip().lower()`.
3. **`effective_env_provider`**: `task_env_provider or base_env_provider`.
4. **`resolved_provider`**:
   - If explicit `provider` argument is non-empty after strip → use it.
   - Else → `effective_env_provider`.
   - Validate `resolved_provider in DEFAULT_MODELS`, else raise `LLMConfigError`.
5. **`resolved_model`**:
   - If explicit `model` argument is non-empty after strip → use it.
   - Else if `(os.getenv(f"LLM_{TASK}_MODEL") or "").strip()` is non-empty **and** (`provider` arg is `None` or `resolved_provider == effective_env_provider`) → use `LLM_{TASK}_MODEL`.
   - Else if `(os.getenv("LLM_MODEL") or "").strip()` is non-empty **and** `resolved_provider == base_env_provider` → use `LLM_MODEL`.
   - Else → `DEFAULT_MODELS[resolved_provider]`.
   - *(Worked example: `LLM_PROVIDER=deepseek`, `LLM_MODEL=deepseek-flash`, `LLM_AUDIO_PROVIDER=gemini`, `LLM_AUDIO_MODEL=""` → `resolved_provider="gemini"`, `resolved_model="gemini-3.5-flash-lite"`, never `"deepseek-flash"`.)*
6. **`resolved_effort`**:
   - If explicit `reasoning_effort` argument is not `None` → `normalize_reasoning_effort(reasoning_effort)`.
   - Else if `(os.getenv(f"LLM_{TASK}_REASONING_EFFORT") or "").strip()` is non-empty → `normalize_reasoning_effort(task_env_effort)`. *(Note: setting `LLM_AUDIO_REASONING_EFFORT=off` explicitly overrides a global `LLM_REASONING_EFFORT=medium` because `"off"` is non-empty and normalizes to `"none"`.)*
   - Else → `normalize_reasoning_effort(os.getenv("LLM_REASONING_EFFORT"))`.
7. **`resolved_timeout`**: `_resolve_timeout(timeout_seconds)` (reads `LLM_TIMEOUT_SECONDS`, default `45.0`).
8. **`api_key`**: read `_PROVIDER_API_KEY_ENV[resolved_provider]`, raising `LLMConfigError` if missing.

`extract_receipt(...)` will call `resolve_llm_config("image", ...)` so existing receipt image extraction automatically honors `LLM_IMAGE_*` overrides while remaining 100% backward compatible when those variables are unset.

`src/constants.py` will expose matching optional constants (`LLM_IMAGE_PROVIDER`, `LLM_IMAGE_MODEL`, `LLM_IMAGE_REASONING_EFFORT`, `LLM_AUDIO_*`, `LLM_TEXT_*`, `OPENAI_TRANSCRIBE_MODEL`), while `src/llm/providers.py` continues reading `os.getenv(...)` directly so `src/llm/` stays decoupled from `src/constants.py`. Update `.env.example` with commented examples for all new variables.

---

### 7.2 LLM Payment Parsing Layer (`src/llm/`)

#### New Pydantic Models (`src/llm/models.py`)

```python
class ParsedPaymentEntry(BaseModel):
    ppl_to_pay: list[str] = Field(default_factory=list)
    operation: Literal["owe", "payback"] = "owe"
    ppl_get_paid: str | None = None
    amount: float | None = None
    service_charge: bool = False
    currency: str | None = None
    reason: str = ""

class PaymentParseExtraction(BaseModel):
    transcript: str = ""
    target_group: str | None = None
    payments: list[ParsedPaymentEntry] = Field(default_factory=list)
    notes: str = ""

class PaymentParseResult(BaseModel):
    extraction: PaymentParseExtraction
    provider: str
    model: str
    reasoning_effort: str | None = None
    latency_ms: int
```

Field validators on `ParsedPaymentEntry` / `PaymentParseExtraction`:
- `ppl_to_pay`: accepts `list[str]` (or `None` → `[]`); trims, lowercases, drops empty strings, preserves order while deduplicating.
- `operation`: case-insensitive normalization (`"pay"`, `"paid"`, `"pay back"`, `"payback"` → `"payback"`; default / `"owe"` → `"owe"`).
- `ppl_get_paid`: trims & lowercases (`""` / `None` → `None`).
- `amount`: accepts `float | int | None`; if non-finite or `<= 0` → coerce to `None` (so partial parses still open in `InputView` as `0` for the user to fix rather than crashing with a schema error).
- `currency`: trims & uppercases (`""` / `None` → `None`).
- `reason` / `transcript` / `notes`: coerce `None` → `""`, strip whitespace.
- `target_group`: trims & lowercases (`""` / `None` → `None`).

#### Prompt Design (`src/llm/payment_prompt.py`)

Build `PAYMENT_SYSTEM_PROMPT` and a pure helper `build_payment_user_prompt(...)`:

**Context injected per call (and nothing else):**
- `valid_users`: list of registered payment usernames for the active scope (or server users if caller can target groups). **Strictly payment service usernames only — no Discord nicknames, display names, or IDs.**
- `speaker`: the caller's linked payment username (e.g., `"jaga"`), or `null` if unlinked.
- `default_ledger`: `{"name": "server" | "<group>", "base_currency": "<CUR>"}`.
- `available_groups`: list of caller's authorized custom groups (each with `name`, `base_currency`, `members`) when no explicit `-g` flag locked the ledger; omitted/empty when locked by `-g`.
- `text`: optional user text (the `@bot` message or `!pm` note accompanying audio), attributed to `speaker`.
- `referenced_text` & `referenced_speaker` *(optional, used when replying `@bot` to another message)*: when User B replies `@paymentbot` to User A's text or voice message, the referenced message's text/audio is attributed to `referenced_speaker` (User A's linked payment username, or `null` if unlinked), while User B's own reply text (e.g., `@bot in japan group` or `@bot I paid`) is attributed to `speaker` (User B). When replying to one's own message or not replying, only `speaker` is used.

**Core prompt rules (explicitly including the word `"JSON"` for DeepSeek `json_object` compatibility):**
1. **Language & Cantonese/English code-switching:** Input may be Cantonese (Traditional/spoken Hong Kong Cantonese such as *"俾咗"*, *"夾錢"*, *"平分"*, *"加一"*, *"還錢"*, *"過數"*, *"蚊"*, *"羊/円"*), English, or mixed Cantonese + English, and may come from raw audio or imperfect phone STT. Keep `reason` concise in the user's original language (e.g., `"拉麵"`, `"dinner"`, `"taxi"`).
2. **Username matching (zero hardcoded pronunciations):**
   - Only emit usernames that exist verbatim in `valid_users` (never invent names or copy raw spoken spellings that aren't in the list).
   - Spoken names may be spelled out letter-by-letter, pronounced as acronyms/digits, or phonetically approximated/mis-transcribed in Cantonese/English STT. Match spoken or mis-transcribed names to the closest matching username in `valid_users` when reasonably clear; if a mentioned person does not match any username in `valid_users`, leave that slot unset (`[]` or `null`) and mention the unrecognized name in `notes`.
3. **Speaker first-person resolution:** Map first-person references (*"I"*, *"me"*, *"my"*, *"我"*, *"我自己"*) inside the main message/audio to `speaker` (or to `referenced_speaker` when they appear in the referenced message/audio of a cross-user reply). When the relevant speaker is `null` and first-person is used, leave that slot unset and note that the speaker's account isn't linked.
4. **Per-debtor amount & equal-split math (critical):**
   - `amount` is **always the amount EACH individual in `ppl_to_pay` owes (or pays back) to `ppl_get_paid`**, NOT the combined total across multiple people.
   - If the input states a total bill paid by `P` and split equally among `N` people (including `P`), compute `per_person = total / N`, set `ppl_get_paid = P`, exclude `P` from `ppl_to_pay`, and set `amount = per_person`.
   - Examples of Cantonese idioms:
     - *"我俾咗300蚊食飯，我同A同B平分"* (3 people total including speaker) → `ppl_to_pay: ["a", "b"]`, `operation: "owe"`, `ppl_get_paid: "<speaker>"`, `amount: 100`.
     - *"我幫A同B買嘢，每人50蚊"* → `ppl_to_pay: ["a", "b"]`, `amount: 50`.
     - *"我還咗200蚊俾A"* / *"I paid A back 200"* → `ppl_to_pay: ["<speaker>"]`, `operation: "payback"`, `ppl_get_paid: "a"`, `amount: 200`.
5. **Service charge (`+10%` / `加一`):**
   - Set `service_charge: true` only when a `+10%` / *"加一"* / *"服務費"* / *"service charge"* should be **added on top of** `amount`. Keep `amount` as the **pre-surcharge** number so the bot applies `* 1.1` once.
   - If the stated total already includes service charge (e.g., *"連加一總共330"*), set `service_charge: false` and use the already-inclusive figure.
6. **Currency:** Emit a 3-letter uppercase ISO currency code (`HKD`, `JPY`, `CNY`, `TWD`, `USD`, `GBP`, `EUR`, etc.) when explicitly stated (e.g., *"yen / 日圓 / 円 / 羊"* → `JPY`, *"人仔 / 人民幣"* → `CNY`, *"台幣"* → `TWD`, *"美金"* → `USD`, *"英鎊"* → `GBP`). Otherwise set `currency: null` (bot defaults to the resolved ledger's `base_currency`).
7. **Group selection:** If the user explicitly names a group, match it to the closest name in `available_groups` (or `"server"` if they explicitly refer to the server/main ledger). If they explicitly request a group that does not match anything in `available_groups`, still output that requested group name in `target_group` (rather than `null`) so the bot can warn or reject appropriately. Output `null` only when no group was mentioned.
8. **Audio transcript:** When audio is provided, set `transcript` to a clean verbatim transcription of the audio in the language spoken (e.g., Traditional Chinese Cantonese + English). For text-only input, set `transcript: ""`.
9. **Multiple payments vs. partial vs. non-payment:**
   - Emit multiple items in `payments` when the user describes distinct debts with different amounts, payees, currencies, or reasons (e.g., *"A owes me 50 for coffee and B owes me 80 for lunch"*).
   - Keep an equal split with the same payee, amount, currency, and reason as **one** entry with multiple names in `ppl_to_pay`.
   - If the user clearly intends to record a payment but omitted a field (e.g., forgot the amount or who paid), still emit 1 entry with the missing field as `null`/`[]` so the interactive UI can prompt for it.
   - Emit `payments: []` only when the message contains no payment intent at all (e.g., greetings, noise, silence, unrelated chat).

#### Multi-Provider Execution (`parse_payment_input` in `src/llm/providers.py`)

```python
async def parse_payment_input(
    *,
    text: str | None = None,
    audio_bytes: bytes | None = None,
    audio_mime_type: str | None = None,
    audio_filename: str | None = None,
    audio_speaker: str | None = None,
    referenced_text: str | None = None,
    referenced_speaker: str | None = None,
    valid_users: Sequence[str],
    speaker: str | None = None,
    base_currency: str = "HKD",
    default_ledger_name: str = "server",
    available_groups: Sequence[Mapping[str, Any]] | None = None,
    provider: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    timeout_seconds: float | None = None,
) -> PaymentParseResult:
```

- **Task resolution:** Uses `task = "audio"` when `audio_bytes is not None`, else `task = "text"`, resolved via `resolve_llm_config(task, ...)`.
- **Input validation:** Raise `LLMError` if `text`, `referenced_text` (both stripped), and `audio_bytes` are all empty.
- **Audio speaker default:** If `audio_speaker` is `None`, it defaults to `speaker` (for cross-user reply to a voice message, the caller passes `audio_speaker=referenced_speaker`).
- **Provider paths:**
  1. **`gemini`** (`google-genai` `genai.Client(api_key=api_key)`, closed in `finally` identically to `_call_gemini`):
     - `config = types.GenerateContentConfig(system_instruction=PAYMENT_SYSTEM_PROMPT, response_mime_type="application/json", response_schema=PaymentParseExtraction, ...)` (with `thinking_config` via `build_gemini_thinking_config` when effort is set).
     - `contents`: `[user_prompt]` for text-only; `[user_prompt, types.Part.from_bytes(data=audio_bytes, mime_type=audio_mime_type)]` for audio (**single-step multimodal call**).
  2. **`openai`** (`AsyncOpenAI(api_key=api_key)`, closed in `finally`):
     - **Text-only:** `client.chat.completions.create(model=..., messages=[system, user], response_format={"type": "json_object"}, **build_openai_kwargs(...))`.
     - **Audio:** Share the single `resolved_timeout` deadline across two sub-calls:
       1. Transcribe via `client.audio.transcriptions.create(model=transcribe_model, file=(safe_filename, audio_bytes, audio_mime_type), prompt=", ".join(valid_users))` (where `transcribe_model = (os.getenv("OPENAI_TRANSCRIBE_MODEL") or "").strip() or "gpt-4o-mini-transcribe"`).
       2. Pass the returned transcript (attributed to `audio_speaker`, plus any `text` / `referenced_text`) into the same `chat.completions.create` text-parsing call within the remaining timeout budget, and ensure `extraction.transcript` is populated from step 1 if the JSON model omitted it.
  3. **`deepseek`** (`AsyncOpenAI(api_key=api_key, base_url=DEEPSEEK_BASE_URL)`, closed in `finally`):
     - **Text-only:** `client.chat.completions.create(model=..., messages=[system, user], response_format={"type": "json_object"}, **build_deepseek_kwargs(...))` + `strip_json_fences`.
     - **Audio:** Raise `LLMConfigError("Audio payment parsing is not supported by provider 'deepseek'. Set LLM_AUDIO_PROVIDER=gemini or openai in .env.")` immediately before any network call.
- **Error hygiene:** Reuse `_sanitize_error_message(str(exc), api_key)` and `raise ... from None` so API keys never leak in tracebacks or Discord error replies.

#### Post-Parse Sanitization (in `src/payment/sources/llm.py`)

Never trust raw LLM JSON blindly — sanitize every `ParsedPaymentEntry` against live `target_ledger` state before building UI/drafts:
- **Target ledger resolution (when not locked by `-g`):**
  - If `extraction.target_group` is `None` → `default_ledger` (from `guild_state.resolve_target_ledger(channel_id, author_id)`).
  - If `extraction.target_group` is `"server"` or `"main"` → `guild_state.main_ledger`.
  - Else look up `extraction.target_group` case-insensitively among the caller's authorized custom groups in `scopes`:
    - **Matched:** select that group ledger (validating members against that group's `users` and defaulting currency to its `base_currency`).
    - **Unmatched (unknown group, misspelled, unlinked caller, or non-member):**
      - For **1 parsed payment** (`InputView`, which has a Row-4 group switcher): fall back to `default_ledger` and append `⚠️ Group '{target_group}' wasn't matched to your groups — defaulted to {default_ledger.name}.` to `source_note` so the user can fix it in 1 tap on Row 4 if STT misheard it.
      - For **2+ parsed payments** (`ConfirmBatchView`, which has no Row-4 switcher): abort with a clear error message (showing `Heard: "..."` if audio + `Group '{target_group}' was not found or you are not a member.`) so a multi-payment batch is never accidentally confirmed into the wrong ledger/currency.
- **Per-entry sanitization against `target_ledger.users`:**
  - Filter `ppl_to_pay` to names in `target_ledger.users` (recording any dropped unknown names — or server users who aren't members of the selected custom group — in `source_note`).
  - If `ppl_get_paid` is not in `target_ledger.users`: record in `source_note` and set `ppl_get_paid = None`.
  - If `ppl_get_paid` also appears inside `ppl_to_pay`:
    - When `len(ppl_to_pay) > 1` (e.g., LLM accidentally left the payer inside a split list), remove `ppl_get_paid` from `ppl_to_pay`.
    - When `ppl_to_pay == [ppl_get_paid]`, keep it flagged/incomplete (clear `ppl_to_pay` so `InputView` shows `???` and disables **Enter** until corrected).
  - `currency`: uppercase and check `currency in SUPPORTED_CURRENCY`; if missing or unsupported, default to `target_ledger.base_currency`.
  - `amount`: if finite and `> 0`, round to `ROUND_OFF_DP` (3 d.p.); else `None`.
  - `reason`: collapse whitespace and cap at 120 chars.

---

### 7.3 Audio Attachment Detection, Normalization & Download Safety

In `src/payment/parsing.py`:
- `AUDIO_EXTENSIONS: frozenset[str] = frozenset({".ogg", ".opus", ".mp3", ".m4a", ".wav", ".webm", ".flac", ".aac"})`
- `MAX_AUDIO_BYTES: int = 15 * 1024 * 1024` (15 MB)
- `find_first_audio_attachment(attachments) -> object | None`:
  - Mirrors `find_first_image_attachment`:
    - Check `attachment.content_type`: strip `;...` parameters (`audio/ogg; codecs=opus` → `audio/ogg`).
    - Return attachment if `normalized_ct.startswith("audio/")` or `normalized_ct == "application/ogg"`.
    - If `normalized_ct` is another non-generic type (not `""` and not `"application/octet-stream"`), skip it.
    - Otherwise check lowercase filename extension in `AUDIO_EXTENSIONS`.
- `resolve_audio_mime_type(response_ct: str | None, attachment_ct: str | None, filename: str | None) -> str`:
  - Normalize `audio/ogg; codecs=opus` → `audio/ogg`, `application/ogg` → `audio/ogg`, `audio/x-wav` → `audio/wav`, `audio/x-m4a` / `audio/mp4` → `audio/m4a`, `audio/x-flac` → `audio/flac`.
  - Fallback by extension map (`.ogg` → `audio/ogg`, `.opus` → `audio/opus`, `.mp3` → `audio/mpeg`, `.m4a` → `audio/m4a`, `.wav` → `audio/wav`, `.webm` → `audio/webm`, `.flac` → `audio/flac`, `.aac` → `audio/aac`), final default `"audio/ogg"`.

In `src/payment/sources/llm.py` (`download_audio_attachment`):
- Check `getattr(attachment, "size", None)`: if `isinstance(size, int) and size > MAX_AUDIO_BYTES`, fail immediately with `"Audio file is too large (max 15 MB)."` without starting a download.
- Download via `httpx.AsyncClient(timeout=timeout, follow_redirects=True)` using streaming (`client.stream("GET", attachment.url)`) with a hard byte counter aborting immediately if received bytes exceed `MAX_AUDIO_BYTES`, enforcing `LLM_TIMEOUT_SECONDS` across download + LLM parsing (same deadline pattern as `process_receipt_session`).
- Reject empty downloads (`0` bytes) with a clear error.

---

### 7.4 Discord Triggers, Routing & Gating

#### 1. `!pm` Router Extension (`src/payment/router.py`, `src/payment/pipeline.py`)

Update `SourceKind = Literal["text", "image", "audio", "ui"]` and `classify(...)`:

```python
def classify(
    content: str,
    *,
    has_image: bool = False,
    has_audio: bool = False,
    prev_draft: PaymentDraft | None = None,
) -> SourceKind:
```

Precedence:
1. `prev_draft is not None` → `"ui"` (Edit re-entry always reopens `InputView` directly; never re-calls the LLM).
2. Any line after stripping `!pm` (and optional leading `-g <target>` extracted beforehand) has `>= 4` tokens → `"text"` (preserves existing inline/multi-line `!pm` text commands even if files are attached as supporting docs).
3. `has_image` is `True` → `"image"` (existing PR #6 receipt flow; if both image and audio are attached to `!pm`, image wins).
4. `has_audio` is `True` → `"audio"` (routes to `LLMSource` with `audio_attachment=audio_att` and optional short note `extract_title_hint(effective_content)` as supplementary text).
5. Otherwise → `"ui"` (existing empty `InputView`).

| `!pm` Message | Image | Audio | `SourceKind` | Result |
|---|---:|---:|---|---|
| `!pm` | No | Yes | `audio` | Parse audio attachment → preview in `InputView` / `ConfirmBatchView`. |
| `!pm -g japan` | No | Yes | `audio` | Parse audio locked to `japan` group ledger. |
| `!pm dinner` | No | Yes | `audio` | Parse audio with `"dinner"` passed as supplementary note. |
| `!pm alice owe bob 50` | No | Yes | `text` | Standard text payment; audio is kept on `source_message_id` only. |
| `!pm` | Yes | Yes | `image` | Existing receipt splitter flow takes precedence. |

#### 2. `on_message` Listener (`src/main.py`)

Use `@bot.listen("on_message")` (never overriding `commands.Bot.on_message`, so prefix `!` commands always dispatch normally and never double-fire):

1. **Fast exits (silent ignore):**
   - `message.author.bot` is `True` → return.
   - `message.guild is None` (DM) → return.
   - `stripped = (message.content or "").strip()` starts with `"!"` → return (handled by prefix commands).
2. **Trigger detection:**
   - **Explicit bot mention:** `bot.user is not None` and regex `rf"<@!?{bot.user.id}>"` matches `message.content`.
     - *(Important: never use `bot.user in message.mentions`, because replying to a bot message with Discord's reply-ping enabled populates `message.mentions` even when the user did not mention `@paymentbot`.)*
   - **Native Discord Voice Message:** `bool(getattr(getattr(message, "flags", None), "voice", False))` is `True` and `find_first_audio_attachment(message.attachments)` is not `None`.
   - If neither trigger matches → return silently.
3. **Guild & Channel Gating:**
   - Load `guild_state = await asyncio.to_thread(_get_runtime().get_guild, str(message.guild.id))`.
   - **For native Voice Messages (without explicit `@bot` mention):**
     - If `not guild_state.setup_complete` or `guild_state.main_ledger is None` or `not guild_state.active` or `message.channel.id not in guild_state.get_allowed_payment_channels()` → **return silently** (never spam non-payment channels).
   - **For explicit `@bot` mentions:**
     - Match `!pm`'s `command_wrapper` messages verbatim:
       - Not set up → reply `_NOT_SET_UP_MSG`.
       - Paused → reply `"Bot is currently paused in this server! A server admin can run !switch to start it."`.
       - Outside allowed payment channels → reply `f"Please input the record in <#{main_pay_ch}> or a group's linked payment channel."`.
4. **Input extraction for `@bot` mentions (including reply-to-message):**
   - Strip all `<@!?{bot.user.id}>` tokens from `message.content` → `cleaned_text`.
   - Check `audio_att = find_first_audio_attachment(message.attachments)`; set `audio_speaker = caller_username`.
   - If `message.reference` is present (user replied to an earlier message while mentioning `@bot`):
     - Resolve referenced message (`message.reference.resolved` if it is a `discord.Message`, else `await message.channel.fetch_message(message.reference.message_id)` inside `try/except (discord.NotFound, discord.HTTPException)`).
     - Resolve `ref_speaker = guild_state.get_username_by_discord_id(ref_msg.author.id)` (when `ref_msg.author.id != message.author.id`, pass it separately as `referenced_speaker` so `"I / me / 我"` in the referenced message/audio attributes to its original author while any text in the reply attributes to the replier; the replier `ctx.author` remains the UI owner and scope/permission holder).
     - If `audio_att is None`: check `ref_audio = find_first_audio_attachment(ref_msg.attachments)`; if found, set `audio_att = ref_audio` and `audio_speaker = ref_speaker` (supports replying `@paymentbot` to an earlier voice message or audio file!).
     - If referenced message has non-empty `content`, pass it as `referenced_text` (also applying linked `<@user>` mention substitution) alongside `cleaned_text`.
   - **Mention-to-username substitution in `cleaned_text` and `referenced_text`:**
     - Before sending text to the LLM, replace any `<@!?(\d+)>` mention whose numeric ID maps to a registered bot user in `guild_state.users` with that bot username (e.g., `<@123456>` → `alice`). This uses **only** `guild_state.users` (never Discord nicknames) so typing `@paymentbot @alice owes me 50` works naturally.
   - If resolved `text`, `referenced_text`, and `audio_att` are all empty (bare `@paymentbot` with no reply): reply with a concise usage hint and return without calling the LLM.
5. **Dispatch into `PaymentPipeline`:**
   - Wrap `message` in `_MessageContextAdapter(message)` (`message`, `author`, `channel`, `guild`, `reply`, `send`).
   - Delegate to `payment_logic.natural_language_payment(bot, ctx, runtime_manager, text=..., audio_attachment=..., audio_speaker=..., referenced_text=..., referenced_speaker=..., trigger_kind="mention" | "voice")` → `PaymentPipeline.run_nl_payment(...)`.
   - Wrap unexpected exceptions cleanly with `notify_error(ctx, e)` (matching `!pm`).

---

### 7.5 Preview, Edit & Confirmation UI

#### Status Feedback (Zero Message Clutter)
- Before calling the LLM, immediately reply to the triggering message with:
  - Audio: `B("🎙️ Listening and parsing payment...")`
  - Text: `B("🤖 Parsing payment...")`
- Edit this **same** `status_msg` in place into the final outcome:
  - Error message (timeout, download failure, file > 15 MB, missing API key, DeepSeek audio error, invalid LLM response)
  - No-payment reply (`0` parsed entries)
  - Pre-filled `InputView` (`1` parsed entry)
  - `ConfirmBatchView` (`2+` parsed entries)

#### `InputView` Enhancements (`src/payment/payment_ui.py`)
Add two backward-compatible keyword parameters to `InputView.__init__`:
- `source_note: str | None = None`: rendered inside `update_description()` as a subtle subtext block beneath the payment line (e.g., `\n-# 🎙️ Heard: "我同alice食飯三百蚊加一"` and/or `\n-# ⚠️ Note: ...`), truncated to `<= 300` chars so it stays visible while the user edits fields.
- Pre-selected dropdown `default` state: in `SelectPplToPay` and `SelectPersonGetPaid`, when `pay_text` / `paid_text` are pre-filled (and not `"???"`), mark matching `SelectOption.default = True` for options present in the visible 25-item slice (and update `opt.default` inside `switch_ledger` and select callbacks) so Discord renders the pre-filled selections cleanly in the dropdowns as well as in the embed description.

#### Single-Payment Flow (`len(entries) == 1`)
- Map the single sanitized `ParsedPaymentEntry` to a `PaymentDraft` (or partial `InputView` init values):
  - `pay_text = ",".join(entry.ppl_to_pay) if entry.ppl_to_pay else "???"`
  - `owe = (entry.operation == "owe")`
  - `paid_text = entry.ppl_get_paid or "???"`
  - `amount = str(entry.amount) if entry.amount is not None else "0"`
  - `service_charge = entry.service_charge`
  - `currency = entry.currency or target_ledger.base_currency`
  - `reason = entry.reason`
  - `ledger_id = target_ledger.ledger_id`
- Open `UISource.acquire(ctx, prev_draft=..., status_message=status_msg, source_note=source_note)`:
  - When all required fields parsed cleanly, `InputView.correct_input()` is immediately `True`, so **Enter** is enabled right away (1-tap confirm!).
  - When any field was missing/unrecognized, `InputView` shows `???` or `0` and disables **Enter** until the user fills in only the missing piece.
  - Row 4 (`SelectLedger`) still lets the user switch between `Server` and any custom group they belong to before confirming.
  - On **Cancel** → replies `B("Process cancelled!")` (matching `!pm` UI).
  - On timeout (`MENU_TIMEOUT`) → disables buttons and replies timeout notice (matching `!pm` UI).
  - On **Enter** → returns `AcquireResult(drafts=[draft], errors=[], allows_edit=True)`.
  - Post-submit confirmation embed includes both **Undo** and **Edit** buttons; clicking **Edit** reverses the payment and reopens `InputView` directly from `PaymentDraft` without calling the LLM again.

#### Multi-Payment Batch Flow (`len(entries) >= 2`)
- Separate sanitized entries into `valid_drafts` (complete: non-empty `ppl_to_pay`, valid `ppl_get_paid` not in `ppl_to_pay`, positive `amount`) and `incomplete_notes` (human-readable reasons for any incomplete entry).
- **Fallback edge cases:**
  - If `len(valid_drafts) == 0` and there is at least 1 partial entry → open `InputView` pre-filled with the first partial entry (plus a note explaining the remaining entries couldn't be parsed), so the user isn't forced to start over.
  - If `len(valid_drafts) == 1` and `incomplete_notes` is empty → treat as single-payment flow and open `InputView`.
  - Otherwise (`len(valid_drafts) >= 2`, or `1` valid + skipped warnings) → edit `status_msg` into **`ConfirmBatchView`** (`src/payment/payment_ui.py`):
    - **Embed title:** `f"Confirm parsed payments [{scope_label} · {base_currency}]"`
    - **Embed description:**
      ```text
      1. alice owe jaga $50 (coffee)
      2. bob owe jaga $80 (lunch) [+10%] [JPY]
      -# 🎙️ Heard: "alice欠我五十蚊咖啡，bob欠我八十円午餐加一"
      ```
      *(Plus a `⚠️ Skipped ...` warning block if any entry was incomplete, and a truncation guard under 4000 chars.)*
    - **Buttons (row 0):** `Confirm All` (`ButtonStyle.primary`), `Cancel` (`ButtonStyle.danger`).
    - **Permissions & timeout:** Owner-gated (`interaction.user.id == owner_id`, same message `"You can't interrupt other users!"`) with `timeout=MENU_TIMEOUT`; on timeout disables buttons and posts timeout notice.
    - **On Confirm All:** returns `AcquireResult(drafts=valid_drafts, errors=[], allows_edit=False)`. Executes as one atomic batch in `PaymentPipeline` with a single **Undo** button reversing all entries in reverse order.

---

### 7.6 Target Ledger & Permission Enforcement

1. **Before LLM call:**
   - `!pm -g <target>` + audio: resolved via `guild_state.resolve_target_ledger(channel_id, author_id, explicit_target=explicit_target)`. On error (unknown group, unlinked user, non-member), reply with error immediately — zero LLM cost.
   - `!pm` (no `-g`) + audio, `@bot`, or native Voice Message: resolved via `guild_state.resolve_target_ledger(channel_id, author_id)`. If the target ledger has zero registered users (`not target_ledger.users`), reply with the existing `"No registered users in this ledger yet..."` message before calling the LLM.
   - Scope list passed to LLM:
     - When `-g` is explicit: `valid_users = target_ledger.users`, `available_groups = None` (locked).
     - When `-g` is absent: build `scopes = guild_state.build_scopes_for_discord_user(author_id)`. Pass `valid_users = sorted(set(guild_state.main_ledger.users))` whenever `len(scopes) > 1` (else `target_ledger.users`) so every authorized scope's member can be recognized, while post-parse sanitization strictly filters against the resolved `target_ledger.users` (noting any server user who isn't a member of the resolved custom group).
2. **After user confirms (`Enter` or `Confirm All`):**
   - Reuse `PaymentPipeline`'s existing live re-validation block (`pipeline.py` lines 794–824): re-check `guild_state.active`, `guild_state.get_ledger(chosen_ledger_id)` still exists, caller is still a member of a custom group, and every involved user in every draft is still a member of `live_ledger`.

---

### 7.7 Logging, Audit Trail & `!info` Help Text

- **Firestore payment log `command` field (`BatchMetadata.command_text`):**
  - `@bot` text mention: `ctx.message.content` (exact Discord text, matching `!pm`).
  - `!pm` + audio attachment: `f"!pm (audio) {transcript}".strip()[:200]` (paralleling PR #6's `f"!pm (image) {clean_title}".strip()`).
  - Native Voice Message: `f"[voice] {transcript}".strip()[:200]`.
  - `@bot` reply to voice/audio message: `f"@bot (audio) {transcript}".strip()[:200]`.
- **`source_message_id`:** Always `ctx.message.id` (`int`).
- **`!info` (`BOT_INFO_SECTIONS` in `src/constants.py`):** Add three concise bullets under `"Payment"` documenting `!pm [-g group] [note]` + audio, `@bot <free text>` / reply `@bot`, and Voice Messages in payment channels.

---

### 7.8 Standalone CLI Tester (`scripts/test_payment_llm.py`)

Keep `scripts/test_llm.py` backward compatible for receipt image testing (updating its default provider lookup to check `LLM_IMAGE_PROVIDER` before `LLM_PROVIDER`).

Add `scripts/test_payment_llm.py`:
- Usage:
  - Text: `uv run python scripts/test_payment_llm.py --text "我同sdr食飯300蚊加一，我俾先" --users jaga,sdr,larry --speaker jaga`
  - Audio: `uv run python scripts/test_payment_llm.py --audio voice.ogg --users jaga,sdr,larry --speaker jaga --provider gemini --provider openai`
- Flags: `--text`, `--audio`, `--users` (comma-separated, required), `--speaker`, `--base-currency` (default `HKD`), `--group` (repeatable `name:CUR:u1,u2`), `--provider` (repeatable; defaults to `LLM_AUDIO_PROVIDER` / `LLM_TEXT_PROVIDER` → `LLM_PROVIDER` → `gemini`), `--model`, `--reasoning-effort`.
- Loads `.env` via `python-dotenv` without importing `src/constants.py` or `src/firebase_manager.py`.
- Prints provider, model, reasoning effort, latency in ms, pretty-printed `PaymentParseExtraction` JSON, and exit code `0` if at least one provider succeeds else `1`.

---

## 8. Target File Map

| Path | Action | Role |
|---|---|---|
| `src/llm/models.py` | Update | Add `ParsedPaymentEntry`, `PaymentParseExtraction`, `PaymentParseResult`. |
| `src/llm/payment_prompt.py` | Add | Cantonese/English natural-language & audio payment parsing system/user prompts. |
| `src/llm/providers.py` | Update | Add `resolve_llm_config(task, ...)` for `LLM_IMAGE_*` / `LLM_AUDIO_*` / `LLM_TEXT_*` overrides; wire `extract_receipt` to `"image"` task; add `parse_payment_input(...)` (Gemini native audio/text, OpenAI transcribe→parse & text, DeepSeek text + clear audio error). |
| `src/llm/__init__.py` | Update | Re-export `ParsedPaymentEntry`, `PaymentParseExtraction`, `PaymentParseResult`, `parse_payment_input`, `resolve_llm_config`. |
| `src/constants.py` | Update | Expose optional per-modality `LLM_*` constants and `OPENAI_TRANSCRIBE_MODEL`; add natural-language/audio payment bullets to `BOT_INFO_SECTIONS`. |
| `.env.example` | Update | Document `LLM_IMAGE_*`, `LLM_AUDIO_*`, `LLM_TEXT_*`, and `OPENAI_TRANSCRIBE_MODEL` alongside existing `LLM_*` defaults. |
| `src/payment/parsing.py` | Update | Add `AUDIO_EXTENSIONS`, `MAX_AUDIO_BYTES`, `find_first_audio_attachment`, `resolve_audio_mime_type`. |
| `src/payment/router.py` | Update | Extend `SourceKind` with `"audio"` and update `classify(..., has_audio=...)`. |
| `src/payment/payment_ui.py` | Update | Add optional `source_note` and pre-selected option `default` state to `InputView`; add `ConfirmBatchView` for 2+ parsed payments. |
| `src/payment/sources/ui.py` | Update | Support optional `status_message` (edit in place), `source_note`, and partial pre-fill values in `UISource.acquire`. |
| `src/payment/sources/llm.py` | Add | Audio download (15 MB cap, timeout budget), `LLMSource` (invoke `parse_payment_input`, sanitize entries, route 0 / 1 / 2+ payments to status error / `InputView` / `ConfirmBatchView`). |
| `src/payment/sources/__init__.py` | Update | Export `LLMSource`. |
| `src/payment/pipeline.py` | Update | Route `kind == "audio"` in `run_pm_command`; add `run_nl_payment(...)` reusing `LLMSource` + post-acquire validation/execution/undo/edit; support optional `command_text_override`. |
| `src/payment/payment_logic.py` | Update | Add `natural_language_payment(...)` entrypoint delegating to `PaymentPipeline.run_nl_payment`. |
| `src/main.py` | Update | Add `@bot.listen("on_message")` for `@bot` text/reply mentions and native Discord Voice Messages with `_MessageContextAdapter` and linked-user mention substitution. |
| `scripts/test_llm.py` | Minor update | Default `--provider` checks `LLM_IMAGE_PROVIDER` before `LLM_PROVIDER` (backward compatible). |
| `scripts/test_payment_llm.py` | Add | Standalone local CLI tester for free-text and audio payment parsing. |
| `tests/` | Update & add | Add unit/integration tests covering per-modality config resolution, `parse_payment_input` (Gemini/OpenAI/DeepSeek, Cantonese/English, audio, dual speaker attribution, errors, secret redaction), `find_first_audio_attachment`, `classify` with `has_audio`, `InputView` `source_note` & `ConfirmBatchView`, `LLMSource` (0/1/partial/2+ drafts, size limit, group targeting & unmatched group handling), `on_message` triggers/gating/reply-ping guard, and `scripts/test_payment_llm.py`. |

---

## 9. Engineering Calls Made in This Spec

These details were settled cleanly without requiring extra back-and-forth (please flag any you want changed):

1. **Three-way `.env` overrides (`LLM_IMAGE_*`, `LLM_AUDIO_*`, `LLM_TEXT_*`):** Added `LLM_TEXT_*` alongside the requested image/audio separation so free-text `@bot` mentions can also use a different model while falling back seamlessly to `LLM_*` if unset.
2. **OpenAI audio transcription model env var (`OPENAI_TRANSCRIBE_MODEL`):** Defaults to `"gpt-4o-mini-transcribe"` when `LLM_AUDIO_PROVIDER=openai`, configurable in `.env`.
3. **15 MB audio download cap (`MAX_AUDIO_BYTES`):** Checked via `attachment.size` before downloading and enforced while streaming to stay within Gemini's 20 MB inline limit and protect Koyeb memory.
4. **Silent ignore for native Voice Messages outside payment channels:** Prevents the bot from replying to casual voice messages sent in `#general` or unconfigured/paused servers, while explicit `@bot` mentions outside payment channels still give the helpful channel redirect message (matching `!pm`).
5. **Reply-ping safety for `@bot` mentions:** Match `<@!?{bot.user.id}>` explicitly in `message.content` rather than `bot.user in message.mentions`, so replying to a bot message with reply-ping ON doesn't falsely trigger parsing.
6. **Dual speaker attribution on cross-user replies:** When User B replies `@paymentbot` to User A's text or voice message, the referenced message/audio attributes `"I / me / 我"` to User A (`referenced_speaker`) while User B's reply text attributes to User B (`speaker`), keeping User B as UI owner and permission holder.
7. **Unmatched explicit spoken group names:** For 1 payment (`InputView`), fall back to `default_ledger` with a `⚠️` note in `source_note` so the user can fix it in 1 tap on Row 4; for 2+ payments (`ConfirmBatchView`, which has no Row-4 group switcher), reject with an error so batches aren't accidentally recorded into the wrong ledger/currency.
8. **Linked `<@user>` mention substitution in free text:** Deterministically replace `<@123456>` with the mapped payment username from `guild_state.users` before calling the LLM (still using zero Discord nicknames).
9. **Separate `scripts/test_payment_llm.py` CLI script:** Preserves `scripts/test_llm.py`'s existing positional-image CLI contract and tests without breaking changes.

---

## 10. Verification & Acceptance Criteria

Automated checks (`uv run pytest -q` + `node --test tests/test_frontend_math.mjs`):
- All existing tests continue passing with zero regressions.
- Per-modality env resolution tests verify:
  - Unset modality vars fall back to `LLM_PROVIDER` / `LLM_MODEL` / `LLM_REASONING_EFFORT`.
  - `LLM_IMAGE_PROVIDER` / `LLM_IMAGE_MODEL` and `LLM_AUDIO_PROVIDER` / `LLM_AUDIO_MODEL` and `LLM_TEXT_*` resolve independently.
  - Switching provider via `LLM_AUDIO_PROVIDER=gemini` when `LLM_PROVIDER=openai` & `LLM_MODEL=gpt-5-mini` resolves to `DEFAULT_MODELS["gemini"]` (never leaks `gpt-5-mini`).
  - `LLM_AUDIO_REASONING_EFFORT=off` overrides a global `LLM_REASONING_EFFORT=medium`.
- `parse_payment_input` tests verify Gemini text + inline audio (`Part.from_bytes`), OpenAI text + 2-step transcribe→parse, DeepSeek text + clear audio `LLMConfigError`, cross-user dual speaker attribution, invalid JSON/timeout/error handling, and zero API-key leakage.
- Audio attachment & router tests verify `find_first_audio_attachment` (including `audio/ogg; codecs=opus`), `MAX_AUDIO_BYTES` rejection before & during download, and all `classify(..., has_audio=...)` cases.
- `LLMSource` & UI tests verify:
  - 0 parsed payments → edits status message with transcript (if audio) + friendly message, mutates zero balances.
  - 1 complete payment → pre-filled `InputView` with `Enter` enabled, `Heard:` note shown, confirm applies through `PaymentPipeline` with `Undo` + `Edit`, and `Edit` reopens `InputView` without re-calling LLM.
  - 1 partial payment (missing amount or unrecognized name) → pre-filled `InputView` with `???`/`0` and `Enter` disabled until user fills missing field.
  - 2+ payments → `ConfirmBatchView` with Confirm All / Cancel; Confirm All applies atomically and Undo reverses all.
  - Unmatched explicit `target_group` → warns + falls back to `default_ledger` for 1 payment (`InputView`), rejects with clear error for 2+ payments (`ConfirmBatchView`).
  - Unknown user names emitted by LLM are sanitized out (never passed to `PaymentLedger`), and self-owe payee in multi-payer splits is stripped safely.
- `on_message` listener tests verify:
  - `@bot <text>` in main or group payment channel parses and opens preview.
  - `@bot` replying to an earlier voice message or text message extracts the referenced audio/text and attributes cross-user speakers accurately.
  - Replying to a bot message with reply-ping ON (without `<@bot_id>` in `content`) is ignored.
  - Native Voice Message (`flags.voice=True`) in a payment channel auto-triggers; outside payment channels, in DMs, when paused, or when unconfigured is silently ignored.
  - `!pm` + audio attachment routes through `router.py` without double-triggering `on_message`, and respects `-g <group>`.
  - Linked `<@user>` mentions inside `@bot` text substitute to payment usernames from `guild_state.users`.

---

## 11. What's Left to the Builder

- Exact helper naming and internal decomposition inside `src/llm/providers.py` and `src/payment/sources/llm.py`.
- Exact wording of `PAYMENT_SYSTEM_PROMPT` within the rules specified in §7.2 (while keeping zero hardcoded user pronunciations and retaining the `"JSON"` keyword).
- Exact Discord embed styling/emojis for `ConfirmBatchView` and status messages.
- Exact test file layout under `tests/` (e.g., `tests/test_payment_llm.py`, `tests/test_llm_source_and_triggers.py`).
- Git commit breakdown during implementation (handled in the subsequent implementation plan after spec approval).
