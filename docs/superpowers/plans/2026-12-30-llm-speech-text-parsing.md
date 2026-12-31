# LLM-Based Speech & Text Payment Parsing Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add LLM-powered natural-language free-text (`@bot`) and audio/voice (`!pm` + audio file, native Discord Voice Messages, and `@bot` reply-to-audio) payment parsing in Cantonese/English with preview-and-confirm UX reusing `InputView` (plus `ConfirmBatchView` for multi-payment batches), per-modality `.env` model configuration, and a standalone CLI tester.

**Architecture:** Extend `src/llm/` with per-modality environment config resolution (`LLM_IMAGE_*`, `LLM_AUDIO_*`, `LLM_TEXT_*` falling back to `LLM_*`) and a unified single-step multimodal `parse_payment_input(...)` (Gemini native audio/text, OpenAI audio transcription → text parser, DeepSeek text + clear audio error). Wire `!pm` + audio through `payment.router.classify(..., has_audio=...)` and wire `@bot` mentions / native Voice Messages through `@bot.listen("on_message")` in `src/main.py` via a lightweight `_MessageContextAdapter`, funneling all parsed payments through a new `LLMSource` → pre-filled `InputView` (1 payment) or `ConfirmBatchView` (2+ payments) → existing `PaymentPipeline`.

**Tech Stack:** Python (`>=3.11.11`, `uv`), `discord.py` (`~=2.3.2` / `2.7.1`), `google-genai>=3.12.0`, `openai>=2.54.0`, `httpx>=0.24.1,<1`, `pydantic>=2.13.5`, `python-dotenv~=1.0.1`, `pytest`.

**Spec:** [`docs/superpowers/specs/2026-12-30-llm-speech-text-parsing-design.md`](../specs/2026-12-30-llm-speech-text-parsing-design.md)

## Global Constraints

- **Runtime & tooling:** Python `>=3.11.11`, managed by `uv` (`uv run pytest -q`, `node --test tests/test_frontend_math.mjs`), no new third-party dependencies.
- **Module isolation:** `src/llm/*` MUST NOT import `constants`, `firebase_manager`, or `payment.*` so standalone CLI scripts and unit tests run with only LLM env vars. `src/payment/models.py`, `parsing.py`, `router.py`, `sources/*`, and `pipeline.py` MUST NOT import `firebase_manager` or `payment.payment_logic` at module top level.
- **Payment usernames only:** Pass **only** payment service usernames (`valid_users`) and linked speaker payment username(s) to the LLM — NEVER pass Discord display names, server nicknames, Discord usernames, or hardcoded per-user pronunciation tables.
- **Confirmation required:** NEVER mutate balances, ping mentioned users, or write payment logs from LLM output without explicit user confirmation (**Enter** in `InputView` or **Confirm All** in `ConfirmBatchView`).
- **Audio safety:** Cap audio downloads at `MAX_AUDIO_BYTES = 15 * 1024 * 1024` (15 MB) both before download (`attachment.size`) and while streaming; share `LLM_TIMEOUT_SECONDS` (default `45.0`) across download + LLM calls; never leak API keys in exceptions, logs, or Discord replies.
- **Discord limits:** `InputView` already uses all 5 ActionRows (`row=0..4`) when `len(scopes) > 1` — transcript/notes MUST live in the embed description (truncated cleanly under Discord's 4096-char embed cap); plain replies stay `<= 2000` chars; `discord.ui.Select` holds at most 25 options.
- **Gating parity:** Payments-only (`!pm`), server-only (ignore DMs), require `setup_complete`, `active`, and an allowed payment channel; native Voice Messages outside payment channels (or on unconfigured/paused servers) MUST be silently ignored; `@bot` triggers MUST check `<@!?{bot.user.id}>` in `message.content` (never `bot.user in message.mentions`).
- **Backward compatibility:** Preserve all existing `!pm` text/UI/image flows, `extract_receipt(...)` signature/behavior, `scripts/test_llm.py` positional CLI contract, and all existing tests.

## Review Focus

1. **Cross-provider `.env` model leakage:** When `LLM_PROVIDER=openai` and `LLM_MODEL=gpt-5-mini`, setting `LLM_AUDIO_PROVIDER=gemini` with `LLM_AUDIO_MODEL=""` must resolve to `DEFAULT_MODELS["gemini"]` (never `gpt-5-mini`), and `LLM_AUDIO_REASONING_EFFORT=off` must override a global `LLM_REASONING_EFFORT=medium`. → Pinned by tests in **Task 1**.
2. **Oversized audio stream when `attachment.size` is absent or under-reported:** `download_audio_attachment` must enforce `MAX_AUDIO_BYTES` incrementally during streaming and abort without buffering unbounded bytes into Koyeb RAM. → Pinned by tests in **Task 4**.
3. **Accidental Discord reply-pings & cross-user reply speaker attribution:** Replying to a bot message with reply-ping enabled (without `<@bot_id>` in `message.content`) must be ignored; when User B replies `@bot` to User A's voice or text message (`"我俾咗300蚊"`), `"我"` in User A's message/audio must attribute to User A (`referenced_speaker`/`audio_speaker`) while User B's reply text attributes to User B (`speaker`) and User B owns the UI/permissions. → Pinned by tests in **Task 1 & Task 5**.
4. **LLM hallucinations — unknown users, self-owe splits, and unmatched spoken groups:** Unknown names must be stripped with a user-visible note (never passed to `PaymentLedger`); a payee left inside a multi-payer `ppl_to_pay` split must be stripped cleanly; an unmatched explicit `target_group` must warn + fall back to `default_ledger` for 1 payment (`InputView` Row-4 recovery) and abort with a clear error for 2+ payment batches (`ConfirmBatchView`, no Row-4 selector). → Pinned by tests in **Task 4**.
5. **Post-preview TOCTOU & Edit-without-re-calling-LLM:** If the server is paused (`!switch`), a group is deleted, or a member is removed while `InputView` or `ConfirmBatchView` waits for confirmation, confirming must refuse to mutate balances; clicking **Edit** after confirming a single LLM payment must reopen `InputView` directly from `PaymentDraft` without re-calling the LLM (even when the triggering message has an audio attachment). → Pinned by tests in **Task 5**.

---

## File Structure

| Action | Path | Responsibility |
|---|---|---|
| Modify | `src/llm/models.py` | Add `ParsedPaymentEntry`, `PaymentParseExtraction`, `PaymentParseResult` Pydantic schemas and normalizers. |
| Create | `src/llm/payment_prompt.py` | Cantonese/English natural-language & audio payment parsing `PAYMENT_SYSTEM_PROMPT` and `build_payment_user_prompt(...)`. |
| Modify | `src/llm/providers.py` | Add `ResolvedLLMConfig`, `resolve_llm_config(task, ...)`, route `extract_receipt` through `"image"` task, and add `parse_payment_input(...)` (Gemini native audio/text, OpenAI transcribe→parse & text, DeepSeek text + clear audio `LLMConfigError`). |
| Modify | `src/llm/__init__.py` | Re-export new payment parsing models, `parse_payment_input`, `resolve_llm_config`, `ResolvedLLMConfig`. |
| Modify | `src/constants.py` | Expose optional per-modality `LLM_IMAGE_*`, `LLM_AUDIO_*`, `LLM_TEXT_*`, `OPENAI_TRANSCRIBE_MODEL` constants; update `BOT_INFO_SECTIONS` under `"Payment"`. |
| Modify | `.env.example` | Document per-modality LLM override env vars and `OPENAI_TRANSCRIBE_MODEL`. |
| Modify | `src/payment/parsing.py` | Add `AUDIO_EXTENSIONS`, `MAX_AUDIO_BYTES`, `find_first_audio_attachment`, `resolve_audio_mime_type`. |
| Modify | `src/payment/router.py` | Extend `SourceKind` with `"audio"` and update `classify(..., has_audio=...)`. |
| Modify | `src/payment/payment_ui.py` | Add optional `source_note` and pre-selected `SelectOption.default` sync to `InputView`; add `ConfirmBatchView`. |
| Modify | `src/payment/sources/ui.py` | Support optional `status_message` (edit in place) and `source_note` on `UISource.acquire`, formatting `0.0` partial amounts as `"0"`. |
| Modify | `src/payment/models.py` | Add `handled: bool = False` and `command_text_override: str | None = None` to `AcquireResult`. |
| Create | `src/payment/sources/llm.py` | Streaming audio download (`MAX_AUDIO_BYTES`), post-parse sanitization, and `LLMSource` routing 0 / 1 / 2+ entries to status text / `UISource` / `ConfirmBatchView`. |
| Modify | `src/payment/sources/__init__.py` | Export `LLMSource`. |
| Modify | `src/payment/pipeline.py` | Route `kind == "audio"` in `run_pm_command`; add `run_nl_payment(...)`; honor `result.handled`, `result.command_text_override`, and live `guild_state.active` re-check on confirm. |
| Modify | `src/payment/payment_logic.py` | Add `natural_language_payment(...)` delegating to `PaymentPipeline.run_nl_payment`. |
| Modify | `src/main.py` | Add `_MessageContextAdapter`, `substitute_linked_mentions`, and `@bot.listen("on_message")` handling `@bot` text/reply mentions and native Voice Messages. |
| Modify | `scripts/test_llm.py` | Default `--provider` checks `LLM_IMAGE_PROVIDER` before `LLM_PROVIDER`. |
| Create | `scripts/test_payment_llm.py` | Standalone local CLI tester for free-text and audio payment parsing. |
| Create / Modify | `tests/test_payment_llm.py`, `tests/test_payment_foundation.py`, `tests/test_payment_ui_preview.py`, `tests/test_llm_source.py`, `tests/test_nl_triggers_and_pipeline.py`, `tests/test_payment_llm_cli.py` | Unit and integration tests covering every spec requirement and review focus item. |

---

### Task 1: Per-Modality LLM Config & Payment Parsing Layer (`src/llm/`, `src/constants.py`, `.env.example`)

**Files:**
- Modify: `src/llm/models.py:1-72`
- Create: `src/llm/payment_prompt.py`
- Modify: `src/llm/providers.py:1-339`
- Modify: `src/llm/__init__.py:1-20`
- Modify: `src/constants.py:276-290` and `src/constants.py:378-387`
- Modify: `.env.example:26-43`
- Test: `tests/test_payment_llm.py`

**Interfaces:**
- Consumes: Existing `LLMError`, `LLMConfigError`, `DEFAULT_MODELS`, `DEFAULT_DEEPSEEK_BASE_URL`, `normalize_reasoning_effort`, `strip_json_fences`, `build_gemini_thinking_config`, `build_openai_kwargs`, `build_deepseek_kwargs` in `src/llm/`.
- Produces:
  - `ParsedPaymentEntry`, `PaymentParseExtraction`, `PaymentParseResult` (`src/llm/models.py`, re-exported by `src/llm/__init__.py`)
  - `PAYMENT_SYSTEM_PROMPT: str`, `build_payment_user_prompt(*, valid_users, speaker=None, base_currency="HKD", default_ledger_name="server", available_groups=None, text=None, referenced_text=None, referenced_speaker=None, audio_transcript=None, audio_speaker=None, has_audio_part=False) -> str` (`src/llm/payment_prompt.py`)
  - `ResolvedLLMConfig` dataclass (`provider: str`, `model: str`, `reasoning_effort: str | None`, `timeout_seconds: float`, `api_key: str`) and `resolve_llm_config(task: Literal["image", "text", "audio"], *, provider: str | None = None, model: str | None = None, reasoning_effort: str | None = None, timeout_seconds: float | None = None) -> ResolvedLLMConfig` (`src/llm/providers.py`, re-exported by `src/llm/__init__.py`)
  - `async def parse_payment_input(*, text: str | None = None, audio_bytes: bytes | None = None, audio_mime_type: str | None = None, audio_filename: str | None = None, audio_speaker: str | None = None, referenced_text: str | None = None, referenced_speaker: str | None = None, valid_users: Sequence[str], speaker: str | None = None, base_currency: str = "HKD", default_ledger_name: str = "server", available_groups: Sequence[Mapping[str, Any]] | None = None, provider: str | None = None, model: str | None = None, reasoning_effort: str | None = None, timeout_seconds: float | None = None) -> PaymentParseResult` (`src/llm/providers.py`, re-exported by `src/llm/__init__.py`)

- [ ] **Step 1: Write failing tests for schemas, per-modality config resolution, prompt rules, and multi-provider `parse_payment_input`**

Create `tests/test_payment_llm.py` covering:
```python
def test_parsed_payment_entry_normalizes_and_coerces_partial_fields():
    entry = ParsedPaymentEntry.model_validate(
        {
            "ppl_to_pay": [" Alice ", "alice", "BOB", ""],
            "operation": "PAID",
            "ppl_get_paid": " Jaga ",
            "amount": -5,
            "service_charge": None,
            "currency": " jpy ",
            "reason": None,
        }
    )
    assert entry.ppl_to_pay == ["alice", "bob"]
    assert entry.operation == "payback"
    assert entry.ppl_get_paid == "jaga"
    assert entry.amount is None  # non-positive coerced to None for InputView
    assert entry.service_charge is False
    assert entry.currency == "JPY"
    assert entry.reason == ""

    # NaN / inf / 0 coerce to None; null extraction fields normalize cleanly
    ext = PaymentParseExtraction.model_validate(
        {"transcript": None, "target_group": "  Japan ", "payments": None, "notes": None}
    )
    assert ext.transcript == ""
    assert ext.target_group == "japan"
    assert ext.payments == []
    assert ext.notes == ""

def test_resolve_llm_config_per_modality_overrides_and_cross_provider_guard(monkeypatch):
    # Global openai + gpt-5-mini + medium; audio switches to gemini with blank model & effort=off
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_MODEL", "gpt-5-mini")
    monkeypatch.setenv("LLM_REASONING_EFFORT", "medium")
    monkeypatch.setenv("LLM_IMAGE_PROVIDER", "deepseek")
    monkeypatch.setenv("LLM_IMAGE_MODEL", "deepseek-flash")
    monkeypatch.setenv("LLM_AUDIO_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_AUDIO_MODEL", "")
    monkeypatch.setenv("LLM_AUDIO_REASONING_EFFORT", "off")
    monkeypatch.setenv("LLM_TEXT_MODEL", "gpt-5-nano")
    monkeypatch.setenv("GEMINI_API_KEY", "g-key")
    monkeypatch.setenv("OPENAI_API_KEY", "o-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d-key")

    img = resolve_llm_config("image")
    assert (img.provider, img.model, img.reasoning_effort) == ("deepseek", "deepseek-flash", "medium")

    aud = resolve_llm_config("audio")
    assert (aud.provider, aud.model, aud.reasoning_effort) == ("gemini", DEFAULT_MODELS["gemini"], "none")

    txt = resolve_llm_config("text")
    assert (txt.provider, txt.model, txt.reasoning_effort) == ("openai", "gpt-5-nano", "medium")

def test_payment_prompt_rules_and_dual_speaker_attribution():
    assert "json" in PAYMENT_SYSTEM_PROMPT.lower()
    # Zero hardcoded pronunciations or Discord nickname rules
    assert "je-ga" not in PAYMENT_SYSTEM_PROMPT.lower()
    prompt = build_payment_user_prompt(
        valid_users=["jaga", "sdr", "larry"],
        speaker="larry",
        referenced_text="我俾咗300蚊食飯",
        referenced_speaker="jaga",
        text="in japan group",
        available_groups=[{"name": "japan", "base_currency": "JPY", "members": ["jaga", "larry"]}],
    )
    assert "jaga" in prompt and "sdr" in prompt
    assert "referenced_speaker" in prompt.lower() or "jaga" in prompt
    assert "japan" in prompt

def test_parse_payment_input_gemini_audio_single_step_and_text(monkeypatch): ...
    # Mocks genai.Client: verifies audio call sends [user_prompt, Part.from_bytes(audio_bytes, "audio/ogg")],
    # uses LLM_AUDIO_PROVIDER/MODEL, returns PaymentParseResult with transcript + payments, closes client.

def test_parse_payment_input_openai_audio_two_step_and_deepseek_audio_error(monkeypatch): ...
    # OpenAI audio: mocks AsyncOpenAI audio.transcriptions.create (checks model=OPENAI_TRANSCRIBE_MODEL,
    # prompt contains valid_users) + chat.completions.create; ensures transcript populates from STT if omitted.
    # DeepSeek audio: raises LLMConfigError mentioning LLM_AUDIO_PROVIDER before making any network call.
    # Secret redaction + timeout + empty-input error + zero constants/firebase_manager import isolation check.
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_payment_llm.py -v`
Expected: FAIL with `ImportError` (`ParsedPaymentEntry`, `resolve_llm_config`, `parse_payment_input` not defined).

- [ ] **Step 3: Implement Pydantic payment extraction models in `src/llm/models.py`**

Add `ParsedPaymentEntry`, `PaymentParseExtraction`, and `PaymentParseResult` matching Spec §7.2:
- `ParsedPaymentEntry`: `ppl_to_pay: list[str]`, `operation: Literal["owe", "payback"] = "owe"`, `ppl_get_paid: str | None = None`, `amount: float | None = None`, `service_charge: bool = False`, `currency: str | None = None`, `reason: str = ""`, with `mode="before"` validators normalizing case/whitespace, deduplicating `ppl_to_pay`, mapping `"pay"`/`"paid"`/`"pay back"` → `"payback"`, coercing non-finite or `<= 0` amounts to `None`, uppercasing `currency`, and coercing `None` booleans/strings safely.
- `PaymentParseExtraction`: `transcript: str = ""`, `target_group: str | None = None`, `payments: list[ParsedPaymentEntry] = Field(default_factory=list)`, `notes: str = ""`.
- `PaymentParseResult`: `extraction: PaymentParseExtraction`, `provider: str`, `model: str`, `reasoning_effort: str | None = None`, `latency_ms: int`.

- [ ] **Step 4: Create `src/llm/payment_prompt.py`**

Implement `PAYMENT_SYSTEM_PROMPT` and `build_payment_user_prompt(...)` encoding all 9 prompt rules from Spec §7.2:
- Include the word `"JSON"` explicitly (DeepSeek `json_object` compatibility) and the exact output schema.
- Cantonese/English code-switching idioms (`俾咗`, `夾錢`, `平分`, `加一`, `還錢`, `過數`, `蚊`, `円`/`羊`, `人仔`).
- Generic spoken-username matching against `valid_users` (spelled letters, digits, phonetic STT approximations) with zero hardcoded user pronunciations and zero Discord handles.
- First-person attribution to `speaker` for the main text and `referenced_speaker` / `audio_speaker` for referenced text/audio on cross-user replies.
- Per-debtor `amount` rule (divide total by `N` on equal splits and exclude payer from `ppl_to_pay`), pre-surcharge `service_charge` rule, ISO currency rule, `target_group` rule (always emit explicitly requested group name even if absent from `available_groups`), verbatim `transcript` rule for audio, and partial vs. empty `payments` rules.

- [ ] **Step 5: Implement `resolve_llm_config` and `parse_payment_input` in `src/llm/providers.py` and re-export in `src/llm/__init__.py`**

- Add `DEFAULT_OPENAI_TRANSCRIBE_MODEL = "gpt-4o-mini-transcribe"` and `ResolvedLLMConfig` dataclass.
- Implement `resolve_llm_config(task: Literal["image", "text", "audio"], *, provider=None, model=None, reasoning_effort=None, timeout_seconds=None) -> ResolvedLLMConfig` following the exact 8-step precedence and cross-provider guard in Spec §7.1.
- Refactor `extract_receipt(...)` to resolve its config via `resolve_llm_config("image", ...)` (preserving exact existing behavior and error messages).
- Implement `parse_payment_input(...)`:
  - Validate that at least one of stripped `text`, stripped `referenced_text`, or non-empty `audio_bytes` is provided; otherwise raise `LLMError`.
  - Resolve config via `resolve_llm_config("audio" if audio_bytes is not None else "text", ...)`.
  - Default `effective_audio_speaker = audio_speaker if audio_speaker is not None else speaker`.
  - `gemini`: `client.aio.models.generate_content(...)` with `system_instruction=PAYMENT_SYSTEM_PROMPT`, `response_mime_type="application/json"`, `response_schema=PaymentParseExtraction`, optional `thinking_config`, and `contents=[user_prompt]` (text) or `[user_prompt, types.Part.from_bytes(data=audio_bytes, mime_type=mime_type)]` (audio). Always close `client.aio` and `client` in `finally`.
  - `openai`: text uses `chat.completions.create(..., response_format={"type": "json_object"}, **build_openai_kwargs(...))`; audio shares the single `resolved_timeout` deadline across `client.audio.transcriptions.create(model=transcribe_model, file=(safe_filename, audio_bytes, audio_mime_type), prompt=", ".join(valid_users))` → text `chat.completions.create(...)`, preserving the STT transcript if the JSON model omitted `transcript`.
  - `deepseek`: if `audio_bytes is not None`, raise `LLMConfigError("Audio payment parsing is not supported by provider 'deepseek'. Set LLM_AUDIO_PROVIDER=gemini or openai in .env.")` before opening a client; text uses `chat.completions.create(..., response_format={"type": "json_object"}, **build_deepseek_kwargs(...))` + `strip_json_fences`.
  - Validate parsed JSON with `PaymentParseExtraction.model_validate(payload)` and sanitize all errors with `_sanitize_error_message(..., api_key)` + `from None`.
- Update `src/llm/__init__.py` exports.

- [ ] **Step 6: Expose optional per-modality env vars and `!info` help bullets in `src/constants.py` and `.env.example`**

- Add `LLM_IMAGE_PROVIDER`, `LLM_IMAGE_MODEL`, `LLM_IMAGE_REASONING_EFFORT`, `LLM_AUDIO_PROVIDER`, `LLM_AUDIO_MODEL`, `LLM_AUDIO_REASONING_EFFORT`, `LLM_TEXT_PROVIDER`, `LLM_TEXT_MODEL`, `LLM_TEXT_REASONING_EFFORT`, `OPENAI_TRANSCRIBE_MODEL` in `src/constants.py`.
- Add the three natural-language/audio payment bullets under `"Payment"` in `BOT_INFO_SECTIONS` (verify `len(build_help_embed_text()) < 4096`).
- Update `.env.example` with commented per-modality override examples and `OPENAI_TRANSCRIBE_MODEL`.

- [ ] **Step 7: Run tests and verify everything passes**

Run: `uv run pytest tests/test_payment_llm.py tests/test_llm.py -v`
Expected: All tests PASS.

- [ ] **Step 8: Commit Task 1**

```bash
git add src/llm/models.py src/llm/payment_prompt.py src/llm/providers.py src/llm/__init__.py src/constants.py .env.example tests/test_payment_llm.py
git commit -m "feat(llm): add per-modality config and multimodal payment command parser"
```

---

### Task 2: Audio Attachment Detection, MIME Normalization & `!pm` Router Extension

**Files:**
- Modify: `src/payment/parsing.py:1-34`
- Modify: `src/payment/router.py:1-31`
- Test: `tests/test_payment_foundation.py`

**Interfaces:**
- Consumes: Existing `PaymentDraft`, `IMAGE_EXTENSIONS`, `find_first_image_attachment`, `classify`.
- Produces:
  - `AUDIO_EXTENSIONS: frozenset[str]` (`{".ogg", ".opus", ".mp3", ".m4a", ".wav", ".webm", ".flac", ".aac"}`)
  - `MAX_AUDIO_BYTES: int` (`15 * 1024 * 1024`)
  - `find_first_audio_attachment(attachments) -> object | None`
  - `resolve_audio_mime_type(response_ct: str | None, attachment_ct: str | None, filename: str | None) -> str`
  - `SourceKind = Literal["text", "image", "audio", "ui"]`
  - `classify(content: str, *, has_image: bool = False, has_audio: bool = False, prev_draft: PaymentDraft | None = None) -> SourceKind`

- [ ] **Step 1: Write failing tests in `tests/test_payment_foundation.py`**

Add tests pinning:
```python
def test_find_first_audio_attachment_and_mime_normalization():
    assert AUDIO_EXTENSIONS == frozenset(
        {".ogg", ".opus", ".mp3", ".m4a", ".wav", ".webm", ".flac", ".aac"}
    )
    assert MAX_AUDIO_BYTES == 15 * 1024 * 1024
    pdf = SimpleNamespace(content_type="application/pdf", filename="voice.ogg")
    voice = SimpleNamespace(content_type="audio/ogg; codecs=opus", filename="voice-message.ogg")
    app_ogg = SimpleNamespace(content_type="application/ogg", filename="clip.bin")
    oct_m4a = SimpleNamespace(content_type="application/octet-stream", filename="NOTE.M4A")
    mp4_vid = SimpleNamespace(content_type="video/mp4", filename="video.mp4")

    assert find_first_audio_attachment([pdf, mp4_vid, voice]) is voice
    assert find_first_audio_attachment([app_ogg]) is app_ogg
    assert find_first_audio_attachment([oct_m4a]) is oct_m4a
    assert find_first_audio_attachment([pdf, mp4_vid]) is None

    assert resolve_audio_mime_type("audio/ogg; codecs=opus", None, "voice.ogg") == "audio/ogg"
    assert resolve_audio_mime_type(None, "application/ogg", "clip.bin") == "audio/ogg"
    assert resolve_audio_mime_type("audio/x-m4a", None, "a.m4a") == "audio/m4a"
    assert resolve_audio_mime_type("application/octet-stream", None, "clip.mp3") == "audio/mpeg"
    assert resolve_audio_mime_type(None, None, "unknown.bin") == "audio/ogg"

@pytest.mark.parametrize(
    ("content", "has_image", "has_audio", "has_prev", "expected"),
    [
        ("!pm", False, True, False, "audio"),
        ("!pm dinner", False, True, False, "audio"),
        ("!pm dinner at ichiran", False, True, False, "audio"),
        ("!pm alice owe bob 50", False, True, False, "text"),
        ("!pm", True, True, False, "image"),
        ("!pm", False, True, True, "ui"),
    ],
)
def test_classify_audio_cases(content, has_image, has_audio, has_prev, expected): ...
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_payment_foundation.py -v`
Expected: FAIL (`AUDIO_EXTENSIONS`, `find_first_audio_attachment`, `has_audio` keyword not defined).

- [ ] **Step 3: Implement audio helpers in `src/payment/parsing.py` and `"audio"` route in `src/payment/router.py`**

- Add `AUDIO_EXTENSIONS`, `MAX_AUDIO_BYTES`, `find_first_audio_attachment`, and `resolve_audio_mime_type` in `src/payment/parsing.py` following Spec §7.3.
- Extend `SourceKind` and `classify(..., has_audio: bool = False, ...)` in `src/payment/router.py` following Spec §7.4 precedence (`prev_draft` → `"text"` → `"image"` → `"audio"` → `"ui"`).

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_payment_foundation.py -v`
Expected: All tests PASS.

- [ ] **Step 5: Commit Task 2**

```bash
git add src/payment/parsing.py src/payment/router.py tests/test_payment_foundation.py
git commit -m "feat(payment): detect audio attachments and extend !pm router"
```

---

### Task 3: Preview & Confirm UI (`InputView` Enhancements, `ConfirmBatchView`, & `UISource` In-Place Edit)

**Files:**
- Modify: `src/payment/payment_ui.py:15-115` and `src/payment/payment_ui.py:361-569`
- Modify: `src/payment/sources/ui.py:41-127`
- Test: `tests/test_payment_ui_preview.py`

**Interfaces:**
- Consumes: `PaymentDraft` (`src/payment/models.py`), `MENU_TIMEOUT`, `UNIFIED_CURRENCY` (`src/constants.py`).
- Produces:
  - `InputView(..., source_note: str | None = None)` — renders truncated `-# {source_note}` (capped at 300 chars) in `update_description()` and synchronizes `SelectOption.default` on `SelectPplToPay` / `SelectPersonGetPaid` (at init, on callback, and inside `switch_ledger`).
  - `ConfirmBatchView(owner_id: int, drafts: Sequence[PaymentDraft], *, base_currency: str = UNIFIED_CURRENCY, ledger_name: str = "server", is_main: bool = True, source_note: str | None = None, warnings: Sequence[str] = ())` — exposes `confirmed: bool`, `cancelled: bool`, `embed_text: discord.Embed`, `message`, owner-only `interaction_check`, `Confirm All` & `Cancel` buttons, and `on_timeout()` disabling children.
  - `UISource.acquire(self, ctx: Any, *, prev_draft: PaymentDraft | None = None, status_message: Any = None, source_note: str | None = None) -> AcquireResult` — edits `status_message` in place (`content=None, view=menu, embed=menu.embed_text`) when provided, formats `0.0` partial amounts as `"0"`, and preserves existing `ctx.reply(...)` behavior when `status_message is None`.

- [ ] **Step 1: Write failing tests in `tests/test_payment_ui_preview.py`**

Write async tests verifying:
```python
def test_input_view_source_note_and_preselected_defaults():
    # Pre-filled InputView sets default=True on matching SelectPplToPay / SelectPersonGetPaid options,
    # enables Enter immediately when complete, and renders truncated source_note beneath description.
    # Switching ledger prunes non-member selections and updates SelectOption.default cleanly.
    # Partial pre-fill (pay_text="???", amount="0") keeps Enter disabled while showing source_note.

def test_confirm_batch_view_confirm_cancel_owner_check_and_truncation():
    # Renders title "Confirm parsed payments [Server · HKD]", numbered lines with [+10%] / [JPY],
    # source_note, and warning lines; description stays <= 4096 chars even with long inputs.
    # Non-owner interaction_check sends ephemeral "You can't interrupt other users!" and returns False.
    # Clicking Confirm All sets confirmed=True, disables buttons, edits message, stops view.
    # Clicking Cancel sets cancelled=True, disables buttons, edits message, stops view.

def test_ui_source_edits_status_message_in_place_and_passes_source_note():
    # When status_message is supplied, UISource edits status_message(content=None, view=..., embed=...)
    # instead of calling ctx.reply, preserves source_note, formats prev_draft.amount==0.0 as "0",
    # and returns AcquireResult(drafts=[...], allows_edit=True) on Enter.
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_payment_ui_preview.py -v`
Expected: FAIL (`ConfirmBatchView` not found, `source_note` / `status_message` unexpected keyword).

- [ ] **Step 3: Enhance `InputView` and add `ConfirmBatchView` in `src/payment/payment_ui.py`**

- Update `list_to_options` (optional `selected: Collection[str] = ()` marking `default=(each_name in selected)` only on the visible `[:25]` options) and keep `SelectPplToPay.callback`, `SelectPersonGetPaid.callback`, and `InputView.switch_ledger` updating `opt.default` in sync.
- Add `source_note: str | None = None` to `InputView.__init__`, sanitize/truncate to 300 chars (`"..."` suffix), and render `\n-# ...` per non-empty note line inside `update_description()` without adding any ActionRow.
- Add `ConfirmBatchView` (`ConfirmBatchButton`, `CancelBatchButton`) with `timeout=MENU_TIMEOUT`, owner `interaction_check`, `on_timeout()` disabling children safely, and embed description capped cleanly under 4096 chars.

- [ ] **Step 4: Update `UISource.acquire` in `src/payment/sources/ui.py`**

- Accept `status_message: Any = None` and `source_note: str | None = None`.
- Pass `source_note` through `_filter_supported_kwargs` to `self.input_view_cls`.
- Format `amount_str = "0" if prev_draft.amount == 0 else str(prev_draft.amount)` when constructing `InputView` from `prev_draft`.
- If `status_message is not None`: `menu.message = await status_message.edit(content=None, view=menu, embed=menu.embed_text)`; else `menu.message = await ctx.reply(view=menu, embed=menu.embed_text)`.

- [ ] **Step 5: Run tests to verify they pass**

Run: `uv run pytest tests/test_payment_ui_preview.py tests/test_payment_pipeline.py -v`
Expected: All tests PASS.

- [ ] **Step 6: Commit Task 3**

```bash
git add src/payment/payment_ui.py src/payment/sources/ui.py tests/test_payment_ui_preview.py
git commit -m "feat(ui): add InputView source note/defaults and ConfirmBatchView"
```

---

### Task 4: `LLMSource` — Audio Download, LLM Parsing, Sanitization & Preview Routing

**Files:**
- Modify: `src/payment/models.py:54-64`
- Create: `src/payment/sources/llm.py`
- Modify: `src/payment/sources/__init__.py:1-7`
- Test: `tests/test_llm_source.py`

**Interfaces:**
- Consumes: `parse_payment_input`, `LLMConfigError`, `LLMError`, `ParsedPaymentEntry`, `PaymentParseExtraction`, `PaymentParseResult` (Task 1); `MAX_AUDIO_BYTES`, `resolve_audio_mime_type` (Task 2); `ConfirmBatchView`, `InputView`, `UISource` (Task 3).
- Produces:
  - `AcquireResult` fields: existing fields + `handled: bool = False` and `command_text_override: str | None = None` (`src/payment/models.py`).
  - `AudioDownloadError(Exception)` and `async def download_audio_attachment(attachment: Any, *, timeout_seconds: float, max_bytes: int = MAX_AUDIO_BYTES, http_client_factory: Any = httpx.AsyncClient) -> tuple[bytes, str, str]` returning `(audio_bytes, mime_type, filename)`.
  - `SanitizedEntry`, `SanitizedBatch` dataclasses and `sanitize_parse_extraction(extraction: PaymentParseExtraction, *, guild_state: Any, default_ledger: Any, scopes: list[dict] | None, explicit_locked: bool) -> SanitizedBatch`.
  - `LLMSource` class in `src/payment/sources/llm.py` (re-exported in `src/payment/sources/__init__.py`):
    - `__init__(self, default_ledger: Any, *, guild_state: Any = None, scopes: list[dict] | None = None, explicit_locked: bool = False, input_view_cls: type = InputView, confirm_batch_view_cls: type = ConfirmBatchView, parser: Callable[..., Awaitable[PaymentParseResult]] = parse_payment_input, http_client_factory: Any = httpx.AsyncClient, timeout_seconds: float | None = None)`
    - `async def acquire(self, ctx: Any, *, text: str | None = None, audio_attachment: Any = None, audio_speaker: str | None = None, referenced_text: str | None = None, referenced_speaker: str | None = None, trigger_kind: Literal["mention", "voice", "pm_audio"] = "mention") -> AcquireResult`

- [ ] **Step 1: Write failing tests in `tests/test_llm_source.py`**

Pin every path and review-focus failure mode:
```python
def test_download_audio_attachment_enforces_size_before_and_during_stream():
    # 1) attachment.size > MAX_AUDIO_BYTES raises AudioDownloadError without calling HTTP client.
    # 2) attachment.size is None (or under-reported as 100), but streamed chunks exceed max_bytes ->
    #    aborts mid-stream and raises AudioDownloadError ("Audio file is too large (max 15 MB).").
    # 3) 0-byte download raises AudioDownloadError.

def test_sanitize_parse_extraction_filters_unknown_users_self_owe_and_groups():
    # Unknown username dropped + warning note emitted; never kept in ppl_to_pay/ppl_get_paid.
    # Multi-payer split containing payee ["jaga", "alice", "bob"] with payee="jaga" strips "jaga" -> ["alice", "bob"].
    # Single self-owe ["jaga"] with payee="jaga" clears ppl_to_pay -> [] (incomplete for InputView).
    # Unsupported currency falls back to target_ledger.base_currency.
    # Matched target_group switches target_ledger to authorized group and validates members against group.users.
    # Unmatched explicit target_group sets unmatched_group_name so 1-entry opens InputView with warning
    # while 2+ entries reject with clear error.

def test_llm_source_zero_single_partial_and_batch_flows():
    # 0 payments: edits status_msg with "Heard: ..." (audio) + "Couldn't find a payment..." -> AcquireResult(drafts=[], handled=True).
    # 1 complete payment: edits status_msg -> pre-filled InputView (Enter enabled, Heard note shown);
    #   on Enter returns AcquireResult(drafts=[draft], allows_edit=True, command_text_override=...).
    # 1 partial payment (missing amount or unknown user): opens InputView with "0"/"???" and Enter disabled.
    # 2+ valid payments: edits status_msg -> ConfirmBatchView; on Confirm All returns AcquireResult(drafts=[...], allows_edit=False).
    # 2+ payments with unmatched explicit target_group: edits status_msg with group error -> AcquireResult(drafts=[], handled=True), never opens ConfirmBatchView.
    # 2+ payments with 1 valid + 1 incomplete: opens ConfirmBatchView showing warning for skipped entry.
    # 2+ payments with 0 valid + 1 partial: falls back to InputView for first partial entry with note.
    # DeepSeek LLMConfigError / timeout / download error: edits status_msg cleanly without leaking API keys -> AcquireResult(drafts=[], handled=True).
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_llm_source.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'payment.sources.llm'`).

- [ ] **Step 3: Extend `AcquireResult` in `src/payment/models.py`**

Add `handled: bool = False` and `command_text_override: str | None = None` with defaults so all existing callers stay unchanged.

- [ ] **Step 4: Implement `src/payment/sources/llm.py` and export `LLMSource` in `src/payment/sources/__init__.py`**

Implement:
- `download_audio_attachment`: check `attachment.size > max_bytes` first, stream via `client.stream("GET", attachment.url)` under deadline `timeout_seconds`, accumulate chunks in `bytearray` aborting immediately if `len(buf) > max_bytes`, reject empty bytes, normalize MIME type via `resolve_audio_mime_type`.
- `sanitize_parse_extraction`: implement the exact ledger selection, unmatched-group flag, member filtering (distinguishing unknown names vs. server users not in the resolved group), self-owe stripping, currency validation (`SUPPORTED_CURRENCY`), and `ROUND_OFF_DP` amount rounding from Spec §7.2 & §7.6.
- `LLMSource.acquire`:
  1. Guard empty ledger (`not target_ledger.users`) before calling LLM.
  2. Post immediate status reply: `B("🎙️ Listening and parsing payment...")` (audio) or `B("🤖 Parsing payment...")` (text).
  3. Within shared `LLM_TIMEOUT_SECONDS` deadline: download audio (if present) and invoke `self.parser(...)` passing ONLY payment usernames (`valid_users`), `speaker` (`guild_state.get_username_by_discord_id(ctx.author.id)`), `audio_speaker`, `referenced_text`, `referenced_speaker`, `base_currency`, `default_ledger_name`, and `available_groups` (when not `explicit_locked`).
  4. On `AudioDownloadError` / `LLMConfigError` / `LLMError` / `TimeoutError`: log sanitized error, edit `status_msg` with concise user-facing error (preserving actionable `LLMConfigError` message for unsupported DeepSeek audio while never leaking secrets), return `AcquireResult(drafts=[], errors=[], allows_edit=False, handled=True)`.
  5. Compute `command_text_override` per Spec §7.7:
     - `trigger_kind == "mention"` with no audio → `ctx.message.content`
     - `trigger_kind == "mention"` with audio → `f"@bot (audio) {transcript}".strip()[:200]`
     - `trigger_kind == "pm_audio"` → `f"!pm (audio) {transcript}".strip()[:200]`
     - `trigger_kind == "voice"` → `f"[voice] {transcript}".strip()[:200]`
  6. Route sanitized entries (`0` / `1` / `2+`) per Spec §7.5, editing `status_msg` in place and propagating `command_text_override` onto the returned `AcquireResult`.

- [ ] **Step 5: Run tests to verify they pass**

Run: `uv run pytest tests/test_llm_source.py tests/test_payment_ui_preview.py -v`
Expected: All tests PASS.

- [ ] **Step 6: Commit Task 4**

```bash
git add src/payment/models.py src/payment/sources/llm.py src/payment/sources/__init__.py tests/test_llm_source.py
git commit -m "feat(payment): add LLMSource for audio download, sanitization, and preview routing"
```

---

### Task 5: `PaymentPipeline`, `payment_logic`, and `main.py` Triggers (`!pm` + Audio, `@bot` Mentions, Reply-Mentions & Voice Messages)

**Files:**
- Modify: `src/payment/pipeline.py:26-30` and `src/payment/pipeline.py:658-942`
- Modify: `src/payment/payment_logic.py:28-46` and `src/payment/payment_logic.py:471-514`
- Modify: `src/main.py:1-52` and `src/main.py:322-330` and `src/main.py:612-674`
- Test: `tests/test_nl_triggers_and_pipeline.py`

**Interfaces:**
- Consumes: `find_first_audio_attachment` (Task 2); `LLMSource`, `AcquireResult.handled`, `AcquireResult.command_text_override` (Task 4); `GuildRuntimeManager`, `GuildState`.
- Produces:
  - `PaymentPipeline.run_pm_command(...)` supporting `kind == "audio"` (extracting `audio_att = find_first_audio_attachment(attachments)` when `prev_draft is None`, routing to `LLMSource` with `trigger_kind="pm_audio"`, `explicit_locked=(explicit_target is not None)`, and passing `llm_source_factory` / `llm_parser` optional injection for tests).
  - `PaymentPipeline.run_nl_payment(self, bot: Any, ctx: Any, *, text: str | None = None, audio_attachment: Any = None, audio_speaker: str | None = None, referenced_text: str | None = None, referenced_speaker: str | None = None, trigger_kind: Literal["mention", "voice"] = "mention", guild_state: Any = None, default_ledger: Any = None, available_scopes: list[dict] | None = None, runtime_manager: Any = None, llm_parser: Any = None) -> None` — runs `LLMSource`, then executes the exact same post-acquire validation (`guild_state.active`, live ledger existence, membership, member checks), `prepare_drafts`, `execute_batch`, `UndoView`, and `on_edit` (reopening `run_pm_command(..., prev_draft=draft)` so Edit never re-calls the LLM!).
  - `natural_language_payment(bot, ctx, runtime_manager=None, *, text=None, audio_attachment=None, audio_speaker=None, referenced_text=None, referenced_speaker=None, trigger_kind="mention", llm_parser=None) -> None` (`src/payment/payment_logic.py`).
  - `_MessageContextAdapter`, `substitute_linked_mentions(text: str, user_discord_map: Mapping[str, str | None]) -> str`, and `@bot.listen("on_message")` in `src/main.py` (with explicit `<@!?{bot.user.id}>` regex check, `message.reference` resolution + dual speaker attribution, and native Voice Message handling).

- [ ] **Step 1: Write failing integration tests in `tests/test_nl_triggers_and_pipeline.py`**

Cover all triggers, gates, and review focus items #3 and #5:
```python
def test_pm_with_audio_attachment_routes_to_llm_and_edit_skips_llm():
    # !pm + audio attachment -> calls LLM once -> InputView Enter -> balances updated + UndoView/EditView posted;
    # log writes command="!pm (audio) ..." and source_message_id=ctx.message.id.
    # Clicking Edit reverses balance and reopens InputView directly from PaymentDraft WITHOUT calling LLM a second time!
    # !pm -g japan + audio locks explicit_target="japan" and rejects non-members before calling LLM.

def test_on_message_bot_mention_text_and_linked_user_mention_substitution():
    # @bot <@MEMBER_ID> owes me 50 -> substitutes <@MEMBER_ID> to linked bot username (never Discord display name),
    # passes speaker=caller's bot username, executes confirmed draft through PaymentPipeline.
    # Bare @bot (no text, no reply, no audio) replies usage hint without calling LLM.
    # @bot outside payment channel replies redirect message; when paused replies paused message; when unconfigured replies setup message.

def test_on_message_ignores_accidental_reply_ping_without_mention_tag():
    # User replies to bot's message with bot.user in message.mentions but NO "<@bot_id>" in message.content -> ignored, 0 LLM calls.

def test_on_message_reply_mention_cross_user_dual_speaker_attribution():
    # User A posts voice message ("我俾咗300蚊"), User B replies "@bot in japan group".
    # Handler extracts ref audio attachment, sets audio_speaker=User A's bot username, referenced_speaker=User A,
    # speaker=User B (via ctx.author), text="in japan group"; User B owns InputView & scopes.

def test_on_message_native_voice_message_gating():
    # flags.voice=True + audio attachment in main or linked group payment channel -> auto-triggers with trigger_kind="voice",
    # log command="[voice] ...".
    # flags.voice=True in non-payment channel, DM, paused server, or unconfigured server -> silently ignored (0 replies, 0 LLM calls).
    # Message starting with "!" (e.g. !pm + audio) is ignored by on_message listener (no double trigger).

def test_confirm_refuses_mutation_when_server_paused_or_group_deleted_mid_preview():
    # While InputView / ConfirmBatchView is waiting, server is paused via toggle_active (or group deleted).
    # Clicking Enter / Confirm All replies clear error and leaves all ledger balances untouched.
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_nl_triggers_and_pipeline.py -v`
Expected: FAIL (`natural_language_payment` / `run_nl_payment` / `on_message` listener not defined).

- [ ] **Step 3: Wire `PaymentPipeline` (`src/payment/pipeline.py`) and `payment_logic.py`**

- Factor the post-acquire validation + execution tail of `run_pm_command` into a shared private helper `_finalize_acquired_result(...)` used by both `run_pm_command` and `run_nl_payment`:
  - Handle `result.handled` (return quietly without extra reply).
  - Re-check live `guild_state.active` after interactive acquisition (`ui`, `audio`, `nl`) before mutating balances (if paused mid-preview, reply `"Bot is currently paused in this server! A server admin can run !switch to start it."` and return).
  - Re-validate live `chosen_ledger_id` existence, caller group membership, and all draft members (existing TOCTOU guard, extended to also run for `kind in ("ui", "audio", "nl")`).
  - Use `result.command_text_override or ctx.message.content` as `BatchMetadata.command_text`.
  - Keep `on_edit` invoking `self.run_pm_command(bot, ctx, prev_draft=draft, ...)` — because `prev_draft is not None`, `classify()` returns `"ui"`, guaranteeing Edit reopens `InputView` directly without re-invoking the LLM!
- In `run_pm_command`: detect `audio_att = None if prev_draft is not None else find_first_audio_attachment(attachments)`, pass `has_audio=(audio_att is not None)` into `classify(...)`, and on `kind == "audio"` delegate to `LLMSource(...).acquire(ctx, text=extract_title_hint(effective_content) or None, audio_attachment=audio_att, trigger_kind="pm_audio")`.
- Add `run_nl_payment(...)` on `PaymentPipeline` and `natural_language_payment(...)` in `src/payment/payment_logic.py` (exported in `__all__`).

- [ ] **Step 4: Add `@bot.listen("on_message")` and helpers in `src/main.py`**

- Add `_MessageContextAdapter` (wrapping `discord.Message` with `.message`, `.author`, `.channel`, `.guild`, `.reply`, `.send`, `.command = "mention/voice"`).
- Add `substitute_linked_mentions(text: str, user_discord_map: Mapping[str, str | None]) -> str` replacing `<@!?(\d+)>` with the mapped bot username from `user_discord_map` when linked (leaving unlinked mentions untouched or unchanged; zero Discord nickname lookup).
- Register `@bot.listen("on_message")` inside `create_bot(...)` implementing the exact fast-exits, explicit `<@!?{bot.user.id}>` regex match, `flags.voice` check, gating rules, `message.reference` resolution with dual speaker attribution, bare-mention usage hint, and `notify_error` fallback from Spec §7.4.

- [ ] **Step 5: Run tests and verify no regressions**

Run: `uv run pytest tests/test_nl_triggers_and_pipeline.py tests/test_main_commands.py tests/test_payment_pipeline.py tests/test_discord_image_trigger.py -v`
Expected: All tests PASS.

- [ ] **Step 6: Commit Task 5**

```bash
git add src/payment/pipeline.py src/payment/payment_logic.py src/main.py tests/test_nl_triggers_and_pipeline.py
git commit -m "feat(bot): wire !pm audio, @bot mentions, and voice messages into PaymentPipeline"
```

---

### Task 6: Standalone CLI Testers (`scripts/test_llm.py`, `scripts/test_payment_llm.py`) & Full Verification

**Files:**
- Modify: `scripts/test_llm.py:47-51`
- Create: `scripts/test_payment_llm.py`
- Test: `tests/test_payment_llm_cli.py`

**Interfaces:**
- Consumes: `parse_payment_input`, `LLMError` (`src/llm/`), `resolve_audio_mime_type` (or stdlib `mimetypes` + extension map inside script so `scripts/test_payment_llm.py` never imports `src/constants.py` or `src/firebase_manager.py`!).
- Produces:
  - Updated `scripts/test_llm.py` where default `--provider` checks `LLM_IMAGE_PROVIDER` → `LLM_PROVIDER` → `"gemini"`.
  - `scripts/test_payment_llm.py` CLI supporting `--text`, `--audio`, `--users` (required comma-separated), `--speaker`, `--base-currency` (default `"HKD"`), `--group` (repeatable `name:CUR:u1,u2`), `--provider` (repeatable; defaults to `LLM_AUDIO_PROVIDER` when `--audio` else `LLM_TEXT_PROVIDER`, falling back to `LLM_PROVIDER` → `"gemini"`), `--model`, `--reasoning-effort`.

- [ ] **Step 1: Write failing tests in `tests/test_payment_llm_cli.py`**

Test:
- `scripts/test_llm.py`: `LLM_IMAGE_PROVIDER=deepseek` overrides `LLM_PROVIDER=openai` for default `--provider`, while `LLM_IMAGE_PROVIDER` unset preserves `LLM_PROVIDER` behavior.
- `scripts/test_payment_llm.py`:
  - `parse_args(["--text", "alice owe me 50", "--users", "jaga,alice", "--speaker", "jaga"])` parses users, speaker, default provider (`LLM_TEXT_PROVIDER` → `LLM_PROVIDER` → `"gemini"`).
  - `parse_args(["--audio", "clip.ogg", "--users", "jaga,sdr", "--group", "japan:JPY:jaga,sdr", "--provider", "gemini", "--provider", "openai"])` parses audio path, group spec, multiple providers, and defaults to `LLM_AUDIO_PROVIDER` when `--provider` omitted.
  - Missing both `--text` and `--audio`, or missing audio file, returns exit code `1`.
  - Subprocess import check confirming `scripts/test_payment_llm.py --help` runs cleanly in an environment with ZERO Discord/Firebase env vars set.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_payment_llm_cli.py -v`
Expected: FAIL (`scripts/test_payment_llm.py` does not exist).

- [ ] **Step 3: Update `scripts/test_llm.py` and create `scripts/test_payment_llm.py`**

- Update `scripts/test_llm.py` default provider lookup: `(os.getenv("LLM_IMAGE_PROVIDER") or os.getenv("LLM_PROVIDER") or "gemini").strip() or "gemini"`.
- Create `scripts/test_payment_llm.py` mirroring `scripts/test_llm.py`'s structure (`load_dotenv()`, zero `constants`/`firebase_manager` imports, pretty-printed `PaymentParseExtraction` JSON, latency in ms, exit code `0` iff at least one provider succeeds).

- [ ] **Step 4: Run full project test suite (Python + JS frontend math)**

Run: `uv run pytest -q && node --test tests/test_frontend_math.mjs`
Expected: All existing and new tests PASS with 0 failures and 0 errors.

- [ ] **Step 5: Commit Task 6**

```bash
git add scripts/test_llm.py scripts/test_payment_llm.py tests/test_payment_llm_cli.py
git commit -m "feat(cli): add standalone payment LLM tester and support LLM_IMAGE_PROVIDER"
```
