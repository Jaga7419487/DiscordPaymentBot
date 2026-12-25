# Image Input with LLM Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement GitHub issue #3 so `!pm` with a receipt image instantly returns a session link while a configurable Vision LLM (`gemini`, `openai`, or `deepseek`, with optional reasoning effort) parses line items and negative discounts in the background into a mobile-first split-pane web UI backed by Firestore, SSE, and the existing payment/Discord pipeline.

**Architecture:** `discord.py` and FastAPI stay in the same `asyncio` event loop inside this repo. Firestore's `sessions` collection stores ephemeral 2-hour session state (auto-created, single-field `createdAt` cleanup), while an in-process `SessionEventBus` feeds SSE (`GET /api/sessions/{session_id}/events`) with a `GET` polling fallback so no Firebase web config or security rules are exposed. Static zero-build ES-module assets live in `frontend/`, served directly by FastAPI, and `src/llm/` stays isolated from `src/constants.py` and `src/firebase_manager.py` so `scripts/test_llm.py` runs standalone.

**Tech Stack:** Python (`>=3.11.11`, `uv`), FastAPI, Uvicorn, `discord.py`, `firebase-admin` (Cloud Firestore), `httpx`, `google-genai`, `openai`, Pydantic v2, vanilla HTML/CSS/ES modules, `pytest`, Node.js built-in test runner (`node --test`).

**Spec:** [`docs/superpowers/specs/2026-12-25-image-input-llm-design.md`](../specs/2026-12-25-image-input-llm-design.md)

## Global Constraints

- **Python & `uv`:** `pyproject.toml` requires `>=3.11.11`. On this VM only Python `3.12.3` is installed (`.python-version` asks pyenv for `3.11.11`), so run `uv` commands with `--python 3.12` (e.g. `uv add --python 3.12 ...`, `uv run --python 3.12 pytest -v`). Do not commit changes to `.python-version`.
- **Deployment:** Koyeb runs `web: python src/main.py` (`Procfile`). Zero Node.js build step may be required at deploy time.
- **Event loop safety:** `discord.py` and FastAPI/Uvicorn share one `asyncio` event loop. Wrap all synchronous `firebase-admin` Firestore calls in `asyncio.to_thread(...)`. Guard `start_background_tasks(bot)` against duplicate spawns when `on_ready()` fires again on reconnect.
- **Gitignore:** `.gitignore` ignores `test/` and `*.json`. All tests MUST live under `tests/`, and `frontend/` MUST NOT commit `.json` files.
- **Pytest import path:** Configure `[tool.pytest.ini_options]` in `pyproject.toml` with `pythonpath = ["src"]` and `asyncio_mode = "auto"` (or explicit `asyncio.run(...)` / `pytest-asyncio`).
- **Existing env/flows untouched:** Leave `KOYEB_PUBLIC_LINK` usage in `src/ping_worker.py` unchanged. Leave `!pm` single-line text, multi-line text, and Discord button/modal UI flows intact.
- **LLM isolation:** `src/llm/` MUST NOT import `src/constants.py` or `src/firebase_manager.py` (they eagerly read Discord/Firebase env vars at import time). `scripts/test_llm.py` must run with only LLM API key(s) set.
- **Security:** Never leak API keys in HTTP responses, Firestore `error` fields, or logs. Never expose Firebase credentials/web config to the browser.
- **Existing constants:** `SUPPORTED_CURRENCY`, `UNIFIED_CURRENCY` (`"HKD"`), `ROUND_OFF_DP` (`3`), `EXCHANGE_RATE_ROUND_OFF_DP` (`6`), `TIMEZONE` (`Asia/Hong_Kong`), `PAYMENT_CHANNEL_ID`, `LOG_CHANNEL_ID`, `USER_MAPPING`, `UNDO_TIMEOUT` (`3600.0`).
- **Dependencies:** Bump/relax `httpx~=0.24.1` in `pyproject.toml` only if `uv` resolution requires it for `google-genai` / `openai`.

## Review Focus

1. **Negative discount exceeding a debtor's positive items (`net < 0`):** `POST /api/submit` MUST revert its `SUBMITTING` claim back to `prev_status` and return `400` naming the debtor; `frontend/math.js` MUST report the negative-debtor error so Submit stays disabled. → Pinned by tests in Task 2, Task 3, and Task 5.
2. **Discord `on_ready()` firing multiple times on gateway reconnect:** `start_background_tasks(bot)` MUST spawn `ping_bot`, `start_fastapi`, and `session_cleanup_loop` only once. → Pinned by test in Task 4.
3. **Concurrent double-submit on the same session:** Atomic Firestore transaction MUST allow only the first caller to transition `READY`/`ERROR -> SUBMITTING`; the second MUST get `409 Conflict` without calling `payment_handling`. → Pinned by tests in Task 2 and Task 3.
4. **Malformed/fenced LLM JSON, unsupported currency, or stale `PROCESSING` session after restart:** Markdown code fences are stripped before JSON parsing; unsupported currency falls back to `"HKD"`; `PROCESSING` sessions older than `LLM_TIMEOUT_SECONDS + 30s` automatically recover to `ERROR` and allow manual submission (`ERROR -> SUBMITTING -> SUBMITTED`). → Pinned by tests in Task 1, Task 2, and Task 3.
5. **Discord confirmation failure after balances were already applied:** `submit_session` MUST still mark the session `SUBMITTED` (with a warning field) rather than reverting to `READY`, preventing duplicate balance charges on retry. → Pinned by test in Task 3.

---

## File Structure

| Action | Path | Responsibility |
|---|---|---|
| Modify | `pyproject.toml`, `uv.lock` | Add `google-genai`, `openai`, `pydantic` (explicit), dev `pytest`, and `[tool.pytest.ini_options]`; relax `httpx` if needed for resolution. |
| Create | `src/llm/__init__.py` | Public re-exports for the standalone LLM package. |
| Create | `src/llm/models.py` | Pydantic schemas (`ExtractedItem`, `ReceiptExtraction`, `ExtractionResult`) and errors (`LLMError`, `LLMConfigError`). |
| Create | `src/llm/prompt.py` | Shared Vision LLM system/user prompt including `"JSON"`, negative discounts, qty 2–5 expansion, service-charge detection. |
| Create | `src/llm/providers.py` | `normalize_reasoning_effort`, provider config builders, fence stripper, and async `extract_receipt(...)` for `gemini`, `openai`, `deepseek`. |
| Create | `scripts/test_llm.py` | Standalone CLI to test/compare providers, models, and `--reasoning-effort` on a local receipt image. |
| Modify | `src/constants.py` | Add `APP_PUBLIC_URL`, `LLM_PROVIDER`, `LLM_MODEL`, `LLM_REASONING_EFFORT`, `LLM_TIMEOUT_SECONDS`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `DEEPSEEK_BASE_URL`, `SESSION_TTL_SECONDS`. |
| Modify | `src/firebase_manager.py` | Export `sessions_ref = db.collection("sessions")` (and `db` client already exists). |
| Create | `src/split_math.py` | Pure server-authoritative split math (`compute_split`, `SplitValidationError`, `SplitResult`, `DebtorShare`). |
| Create | `src/session_store.py` | `SessionEventBus`, `SessionStore` (Firestore CRUD, expiry checks, stale `PROCESSING` recovery, atomic submit claim transaction, revert, finalize, cleanup), and session errors. |
| Create | `src/session_service.py` | `process_receipt_session`, `submit_session`, `session_cleanup_loop`, `format_session_response`, `create_receipt_session`. |
| Modify | `src/backend.py` | Accept `bot` in `start_fastapi(bot)`, serve `/session/{session_id}`, `/static`, `/api/sessions/{session_id}`, `/api/sessions/{session_id}/events`, `POST /api/submit`. |
| Modify | `src/payment/payment_logic.py` | Add image-attachment helper and route bare/short-title `!pm` + image into `create_receipt_session` + tracked background task. |
| Modify | `src/main.py` | Pass `bot` to `start_fastapi(bot)`, add `session_cleanup_loop`, and guard `start_background_tasks` against duplicate reconnect invocations. |
| Create | `frontend/index.html` | Zero-build mobile-first HTML shell. |
| Create | `frontend/styles.css` | Responsive CSS (`<900px` pinned split-pane `100dvh`, `>=900px` two-column desktop, discount tint, `>=44px` tap targets). |
| Create | `frontend/math.js` | Pure client-side split preview math matching `src/split_math.py` (ES module, importable by Node tests). |
| Create | `frontend/app.js` | SSE + 2.5s polling fallback, pointer pan/pinch-zoom, payer/item/sign-toggle/owner editing, breakdown drawer, `POST /api/submit`, all UI states. |
| Modify | `README.md`, `documentation/database_structure.txt` | Document `!pm` image flow, new env vars, `scripts/test_llm.py`, and `sessions` collection. |
| Create | `tests/test_llm.py`, `tests/test_split_math.py`, `tests/test_session_store.py`, `tests/test_backend_sessions.py`, `tests/test_discord_image_trigger.py`, `tests/test_frontend_math.mjs` | Unit and integration test suites (no live Discord, Firebase, or LLM network calls). |

---

### Task 1: Dependencies, Multi-Provider Vision LLM Package (`src/llm/`) & CLI Tester

**Files:**
- Modify: `pyproject.toml`, `uv.lock`
- Create: `src/llm/__init__.py`
- Create: `src/llm/models.py`
- Create: `src/llm/prompt.py`
- Create: `src/llm/providers.py`
- Create: `scripts/test_llm.py`
- Test: `tests/test_llm.py`

**Interfaces:**
- Consumes: Environment variables `LLM_PROVIDER`, `LLM_MODEL`, `LLM_REASONING_EFFORT`, `LLM_TIMEOUT_SECONDS`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `DEEPSEEK_BASE_URL` (read directly via `os.getenv`, never importing `src/constants.py`).
- Produces:
  - `src/llm/models.py`:
    - `class LLMError(Exception)`
    - `class LLMConfigError(LLMError)`
    - `class ExtractedItem(BaseModel)` with fields `id: str = ""`, `name: str`, `price: float` (rejects `0`, `NaN`, `Inf`; allows negative discounts)
    - `class ReceiptExtraction(BaseModel)` with fields `title: str = ""`, `currency: str = "HKD"`, `service_charge_detected: bool = False`, `items: list[ExtractedItem]`
    - `class ExtractionResult(BaseModel)` with fields `extraction: ReceiptExtraction`, `provider: str`, `model: str`, `reasoning_effort: str | None = None`, `latency_ms: int`
  - `src/llm/prompt.py`:
    - `SYSTEM_PROMPT: str`
    - `USER_PROMPT: str`
  - `src/llm/providers.py`:
    - `DEFAULT_MODELS: dict[str, str]` = `{"gemini": "gemini-3.5-flash-lite", "openai": "gpt-5-mini", "deepseek": "deepseek-flash"}`
    - `DEFAULT_DEEPSEEK_BASE_URL: str` = `"https://api.deepseek.com"`
    - `VALID_REASONING_EFFORTS: tuple[str, ...]` = `("none", "minimal", "low", "medium", "high", "xhigh", "max")`
    - `def normalize_reasoning_effort(value: str | None) -> str | None`
    - `def strip_json_fences(raw_text: str) -> str`
    - `def build_gemini_thinking_config(model: str, effort: str | None) -> dict | None` (returns `{"thinking_level": ...}` for Gemini 3+/4+ or `{"thinking_budget": ...}` for `gemini-2.5-*`, never both; `None` when `effort is None`)
    - `def build_openai_kwargs(model: str, effort: str | None) -> dict`
    - `def build_deepseek_kwargs(effort: str | None) -> dict`
    - `async def extract_receipt(image_bytes: bytes, mime_type: str, provider: str | None = None, model: str | None = None, reasoning_effort: str | None = None, timeout_seconds: float | None = None) -> ExtractionResult`
  - `src/llm/__init__.py`: re-exports `ExtractedItem`, `ExtractionResult`, `LLMConfigError`, `LLMError`, `ReceiptExtraction`, `DEFAULT_MODELS`, `extract_receipt`, `normalize_reasoning_effort`.
  - `scripts/test_llm.py`: CLI `uv run --python 3.12 python scripts/test_llm.py <image> [--provider P]... [--model M] [--reasoning-effort E]`.

- [ ] **Step 1: Add dependencies and pytest config via `uv`**

Update `pyproject.toml` dependencies (add `google-genai`, `openai`, `pydantic`; relax `httpx~=0.24.1` to `httpx>=0.24.1` only if `uv` fails to resolve) and add `[tool.pytest.ini_options] pythonpath = ["src"]`, plus dev dependency `pytest` (use `uv add --python 3.12 --dev pytest` and `uv add --python 3.12 google-genai openai pydantic`). If `uv add` reports an `httpx` version conflict, update `httpx` constraint in `pyproject.toml` to `httpx>=0.24.1,<1` and rerun `uv add`.

- [ ] **Step 2: Write failing tests in `tests/test_llm.py`**

```python
import asyncio
import json
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from llm.models import ExtractedItem, ReceiptExtraction
from llm.prompt import SYSTEM_PROMPT, USER_PROMPT
from llm.providers import (
    DEFAULT_MODELS,
    LLMConfigError,
    build_deepseek_kwargs,
    build_gemini_thinking_config,
    build_openai_kwargs,
    extract_receipt,
    normalize_reasoning_effort,
    strip_json_fences,
)


def test_extracted_item_allows_negative_and_rejects_zero_or_non_finite():
    assert ExtractedItem(name="Member Discount", price=-20.0).price == -20.0
    assert ExtractedItem(name="Ramen", price=98.0).price == 98.0
    for bad in (0, 0.0, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValidationError):
            ExtractedItem(name="Bad", price=bad)


def test_prompts_contain_json_keyword_and_discount_instruction():
    combined = f"{SYSTEM_PROMPT}\n{USER_PROMPT}"
    assert "json" in combined.lower()
    assert "negative" in combined.lower()
    assert "service charge" in combined.lower()


def test_default_models_match_spec():
    assert DEFAULT_MODELS == {
        "gemini": "gemini-3.5-flash-lite",
        "openai": "gpt-5-mini",
        "deepseek": "deepseek-flash",
    }


def test_normalize_reasoning_effort():
    assert normalize_reasoning_effort(None) is None
    assert normalize_reasoning_effort("") is None
    assert normalize_reasoning_effort("  ") is None
    assert normalize_reasoning_effort("OFF") == "none"
    assert normalize_reasoning_effort("None") == "none"
    assert normalize_reasoning_effort("Low") == "low"
    assert normalize_reasoning_effort("XHIGH") == "xhigh"
    with pytest.raises(LLMConfigError):
        normalize_reasoning_effort("turbo")


def test_provider_reasoning_mappings():
    # Gemini 3+/4+ uses thinking_level only
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", None) is None
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", "none") == {"thinking_level": "MINIMAL"}
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", "minimal") == {"thinking_level": "MINIMAL"}
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", "low") == {"thinking_level": "LOW"}
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", "medium") == {"thinking_level": "MEDIUM"}
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", "high") == {"thinking_level": "HIGH"}
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", "xhigh") == {"thinking_level": "XHIGH"}
    assert build_gemini_thinking_config("gemini-3.5-flash-lite", "max") == {"thinking_level": "HIGH"}

    # Gemini 2.5 uses thinking_budget only
    assert build_gemini_thinking_config("gemini-2.5-flash", "none") == {"thinking_budget": 0}
    assert build_gemini_thinking_config("gemini-2.5-flash", "minimal") == {"thinking_budget": 512}
    assert build_gemini_thinking_config("gemini-2.5-flash", "low") == {"thinking_budget": 1024}
    assert build_gemini_thinking_config("gemini-2.5-flash", "medium") == {"thinking_budget": 4096}
    assert build_gemini_thinking_config("gemini-2.5-flash", "high") == {"thinking_budget": 8192}
    assert build_gemini_thinking_config("gemini-2.5-flash", "max") == {"thinking_budget": 8192}

    # OpenAI omits reasoning_effort when unset and never sets temperature
    assert build_openai_kwargs("gpt-5-mini", None) == {}
    assert build_openai_kwargs("gpt-5-mini", "low") == {"reasoning_effort": "low"}

    # DeepSeek mapping
    assert build_deepseek_kwargs(None) == {}
    assert build_deepseek_kwargs("none") == {"extra_body": {"thinking": {"type": "disabled"}}}
    assert build_deepseek_kwargs("minimal") == {
        "extra_body": {"thinking": {"type": "enabled"}},
        "reasoning_effort": "low",
    }
    assert build_deepseek_kwargs("high") == {
        "extra_body": {"thinking": {"type": "enabled"}},
        "reasoning_effort": "high",
    }


def test_strip_json_fences():
    fenced = "```json\n{\"title\": \"Cafe\", \"items\": []}\n```"
    assert json.loads(strip_json_fences(fenced)) == {"title": "Cafe", "items": []}


def test_extract_receipt_missing_api_key_raises_config_error(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    for provider in ("gemini", "openai", "deepseek"):
        with pytest.raises(LLMConfigError):
            asyncio.run(extract_receipt(b"img", "image/jpeg", provider=provider))


def test_extract_receipt_deepseek_parses_fenced_json_and_assigns_ids(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://custom.deepseek.example")
    payload = '```json\n{"title":"Ramen","currency":"jpy","service_charge_detected":true,"items":[{"name":"Ramen","price":1000},{"name":"Coupon","price":-100}]}\n```'
    captured = {}

    class FakeClient:
        def __init__(self, **init_kwargs):
            captured["init"] = init_kwargs
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **req_kwargs):
            captured["req"] = req_kwargs
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=payload))]
            )

    monkeypatch.setattr("llm.providers.AsyncOpenAI", FakeClient)
    result = asyncio.run(
        extract_receipt(b"rawbytes", "image/png", provider="deepseek", reasoning_effort="off")
    )
    assert captured["init"]["base_url"] == "https://custom.deepseek.example"
    assert captured["req"]["model"] == "deepseek-flash"
    assert captured["req"]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert "reasoning_effort" not in captured["req"]
    assert "temperature" not in captured["req"]
    assert result.reasoning_effort == "none"
    assert result.extraction.currency == "JPY"
    assert [i.id for i in result.extraction.items] == ["item_1", "item_2"]
    assert result.extraction.items[1].price == -100.0


def test_extract_receipt_gemini_uses_thinking_level_for_3_plus(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gm-test")
    captured = {}

    async def fake_generate_content(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            text='{"title":"Tea","currency":"HKD","service_charge_detected":false,"items":[{"name":"Oolong","price":32}]}'
        )

    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(side_effect=fake_generate_content)
    monkeypatch.setattr("llm.providers.genai.Client", lambda api_key: fake_client)

    result = asyncio.run(
        extract_receipt(b"raw", "image/jpeg", provider="gemini", reasoning_effort="low")
    )
    assert captured["model"] == "gemini-3.5-flash-lite"
    assert result.provider == "gemini"
    assert result.extraction.items[0].id == "item_1"


def test_cli_parses_multiple_providers_and_reasoning_effort():
    import importlib.util
    spec = importlib.util.spec_from_file_location("test_llm_cli", "scripts/test_llm.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    args = mod.parse_args(["receipt.jpg", "--provider", "gemini", "--provider", "deepseek", "--reasoning-effort", "low"])
    assert args.image == "receipt.jpg"
    assert args.provider == ["gemini", "deepseek"]
    assert args.reasoning_effort == "low"
```

- [ ] **Step 3: Run pytest to verify tests fail**

Run: `uv run --python 3.12 pytest tests/test_llm.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'llm'`.

- [ ] **Step 4: Implement `src/llm/{models,prompt,providers,__init__}.py` and `scripts/test_llm.py`**

- `models.py`: Implement Pydantic models listed in Interfaces; validate `price` is finite (`math.isfinite`) and `!= 0`. Strip whitespace on `name` and uppercase `currency`.
- `prompt.py`: Write concise `SYSTEM_PROMPT` and `USER_PROMPT` including the word `"JSON"`, exact keys (`title`, `currency`, `service_charge_detected`, `items: [{name, price}]`), `service_charge_detected` for ~10% SC (`10% SC`, `Service Charge`, `加一`, `服務費`), discounts/coupons/rebates as negative prices, excluding subtotal/service-charge/payment/change/grand total lines, and expanding integer quantities `2–5` into separate unit-price rows when unambiguous.
- `providers.py`: Implement all functions in Interfaces. Pass `timeout_seconds` (from arg or `LLM_TIMEOUT_SECONDS`, default `45.0`) via `asyncio.wait_for`. Assign deterministic IDs `item_1`, `item_2`, ... after parsing. Use `google.genai.types.Part.from_bytes(data=image_bytes, mime_type=mime_type)` and `GenerateContentConfig(response_mime_type="application/json", response_schema=ReceiptExtraction, thinking_config=...)` (omit `temperature`) for Gemini; OpenAI SDK `chat.completions.create` with base64 `data:{mime_type};base64,...` `image_url`, `response_format={"type": "json_object"}` (omit `temperature`) for OpenAI and DeepSeek. Raise `LLMConfigError` on unknown provider, invalid reasoning effort, or missing API key; raise `LLMError` on JSON/schema validation failure or provider errors (never interpolating API keys into messages).
- `__init__.py`: Re-export public symbols.
- `scripts/test_llm.py`: Call `load_dotenv()`, prepend `src` to `sys.path`, parse `image`, repeatable `--provider` (defaults to `[os.getenv("LLM_PROVIDER", "gemini")]`), `--model`, `--reasoning-effort`. Detect MIME type via `mimetypes.guess_type` (fallback `image/jpeg`). Run each provider, print provider, model, `reasoning_effort`, `latency_ms`, pretty JSON, sum of item prices, or error message. Exit non-zero if all requested providers fail. Never import `constants` or `firebase_manager`.

- [ ] **Step 5: Run tests and verify standalone CLI `--help`**

Run: `uv run --python 3.12 pytest tests/test_llm.py -v && uv run --python 3.12 python scripts/test_llm.py --help`
Expected: All tests PASS and `--help` prints usage without requiring Discord or Firebase env vars.

- [ ] **Step 6: Commit Task 1**

```bash
git add pyproject.toml uv.lock src/llm scripts/test_llm.py tests/test_llm.py
git commit -m "feat: add multi-provider vision LLM package and CLI tester"
```

---

### Task 2: Config Constants, Split Math Engine & Firestore Session Store

**Files:**
- Modify: `src/constants.py:212-236`
- Modify: `src/firebase_manager.py:18-23`
- Create: `src/split_math.py`
- Create: `src/session_store.py`
- Test: `tests/test_split_math.py`
- Test: `tests/test_session_store.py`

**Interfaces:**
- Consumes: `src/constants.py` (`SUPPORTED_CURRENCY`, `UNIFIED_CURRENCY`, `ROUND_OFF_DP`, `TIMEZONE`), `src/firebase_manager.py` (`db`).
- Produces:
  - `src/constants.py` new constants:
    - `APP_PUBLIC_URL: str = os.getenv("APP_PUBLIC_URL", "").strip().rstrip("/")`
    - `LLM_PROVIDER: str = os.getenv("LLM_PROVIDER", "gemini").strip().lower()`
    - `LLM_MODEL: str = os.getenv("LLM_MODEL", "").strip()`
    - `LLM_REASONING_EFFORT: str = os.getenv("LLM_REASONING_EFFORT", "").strip()`
    - `LLM_TIMEOUT_SECONDS: float = float(os.getenv("LLM_TIMEOUT_SECONDS", "45"))`
    - `GEMINI_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `DEEPSEEK_BASE_URL`
    - `SESSION_TTL_SECONDS: int = 2 * 60 * 60`
  - `src/firebase_manager.py`: exports `sessions_ref = db.collection("sessions")`.
  - `src/split_math.py`:
    - `class SplitValidationError(ValueError)`
    - `@dataclass(frozen=True) class DebtorShare: debtor: str; amount: float`
    - `@dataclass(frozen=True) class SplitResult: payer: str; currency: str; service_charge: bool; exchange_rate: float; records: list[DebtorShare]`
    - `def compute_split(payer: str, currency: str, service_charge: bool, items: list[dict], valid_users: list[str], supported_currencies: dict[str, str], unified_currency: str = "HKD", exchange_rate: float = 1.0, round_dp: int = 3) -> SplitResult`
  - `src/session_store.py`:
    - `class SessionError(Exception)`
    - `class SessionNotFoundError(SessionError)`
    - `class SessionExpiredError(SessionError)`
    - `class SessionConflictError(SessionError)`
    - `class SessionEventBus`: `subscribe(session_id: str) -> asyncio.Queue`, `unsubscribe(session_id: str, queue: asyncio.Queue) -> None`, `publish(session_id: str, snapshot: dict) -> None`
    - `class SessionStore`: initialized with `(collection_ref, ttl_seconds: int = 7200, stale_processing_seconds: float = 75.0, clock: Callable[[], datetime] = ...)`
      - `def create_session(session_id: str, discord_info: dict, image_url: str, users: list[str], default_payer: str | None, title_hint: str) -> dict`
      - `def get_session(session_id: str) -> dict` (raises `SessionNotFoundError` / `SessionExpiredError`; automatically calls recovery logic if `PROCESSING` is stale)
      - `def mark_ready(session_id: str, payload: dict, llm_meta: dict) -> dict`
      - `def mark_error(session_id: str, error_message: str, llm_meta: dict | None = None) -> dict`
      - `def claim_for_submit(session_id: str) -> tuple[dict, str]` (atomic Firestore transaction via `collection_ref._client.transaction()` or injected `transaction_runner`; transitions `READY`/`ERROR -> SUBMITTING`; raises `SessionNotFoundError`/`SessionExpiredError`/`SessionConflictError`; returns `(doc_dict, prev_status)`)
      - `def revert_submit_claim(session_id: str, prev_status: str) -> None`
      - `def mark_submitted(session_id: str, submitted_result: dict, warning: str | None = None) -> dict`
      - `def cleanup_expired_and_stale() -> tuple[int, int]` (returns `(deleted_count, recovered_count)`)

- [ ] **Step 1: Write failing tests in `tests/test_split_math.py` and `tests/test_session_store.py`**

`tests/test_split_math.py`:
- Equal split with payer exclusion + `+10%` service charge (`Tonkotsu Ramen 98` shared `jaga, larry`; `Gyoza 42` shared `larry, 741`; payer `jaga`; SC `True`; expected `larry=77.0`, `741=23.1`).
- Duplicate owners on one item are deduplicated (`["larry", "larry"]` charges `larry` once).
- Negative discount item reduces debtor's net subtotal (`Ramen 100` for `larry` + `Coupon -20` for `larry` → `larry=80.0`).
- Zero-net debtor is skipped without error when at least one other debtor owes `> 0` (`larry`: `50 + -50 = 0`, `741`: `40` → only `741=40.0`).
- Negative-net debtor raises `SplitValidationError` mentioning the debtor's name (`larry`: `20 + -50 = -30`).
- All items assigned only to payer (or all debtors net to `0`) raises `SplitValidationError`.
- Currency conversion multiplies debtor net subtotals by `exchange_rate` and rounds to `round_dp` (`3` d.p.).
- Rejects invalid `payer`, unknown `currency`, empty `items`, `price == 0`, `NaN`/`Inf`, empty `owners`, unknown owner.

`tests/test_session_store.py` (using a lightweight in-memory fake Firestore collection + transaction wrapper):
- `create_session` writes `status="PROCESSING"`, `createdAt`, `expiresAt = createdAt + 2h`, `payload=None`, `error=None`.
- `get_session` raises `SessionNotFoundError` when missing and `SessionExpiredError` when `now >= expiresAt`.
- `get_session` transitions `PROCESSING` older than `stale_processing_seconds` to `ERROR` with the timeout/restart message.
- `claim_for_submit` succeeds once from `READY` (returns `prev_status="READY"`) and once from `ERROR` (returns `prev_status="ERROR"`).
- Second `claim_for_submit` while `SUBMITTING` or after `SUBMITTED` raises `SessionConflictError`; `claim_for_submit` while `PROCESSING` raises `SessionConflictError`; expired raises `SessionExpiredError`.
- `revert_submit_claim` restores `prev_status` (`READY` or `ERROR`).
- `cleanup_expired_and_stale` deletes docs with `createdAt < now - 2h` and recovers stale `PROCESSING` docs within the 2h window.
- `SessionEventBus` delivers published snapshots to subscribers and cleans up on `unsubscribe`.

- [ ] **Step 2: Run pytest to verify tests fail**

Run: `uv run --python 3.12 pytest tests/test_split_math.py tests/test_session_store.py -v`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement constants, `sessions_ref`, `src/split_math.py`, and `src/session_store.py`**

- Update `src/constants.py` after line 235 to define the new env constants (keep `KOYEB_PUBLIC_LINK` untouched). Note: `LLM_TIMEOUT_SECONDS` uses safe `float(...)` parsing.
- Update `src/firebase_manager.py` after line 21 to add `sessions_ref = db.collection("sessions")`.
- Implement `src/split_math.py` with `compute_split` performing exact server-authoritative math matching spec §6.5 step 2. Sort debtors deterministically (alphabetically).
- Implement `src/session_store.py` with `SessionEventBus` (`dict[str, set[asyncio.Queue]]`) and `SessionStore`. In `claim_for_submit`, use `@firestore.transactional` when a real Firestore client is passed (falling back cleanly to an injected `transaction_runner` in unit tests so tests don't require live credentials).

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run --python 3.12 pytest tests/test_split_math.py tests/test_session_store.py -v`
Expected: PASS.

- [ ] **Step 5: Commit Task 2**

```bash
git add src/constants.py src/firebase_manager.py src/split_math.py src/session_store.py tests/test_split_math.py tests/test_session_store.py
git commit -m "feat: add split math engine, session store, and env config"
```

---

### Task 3: Session Service & FastAPI Routes + SSE Streaming

**Files:**
- Create: `src/session_service.py`
- Modify: `src/backend.py:1-42`
- Test: `tests/test_backend_sessions.py`

**Interfaces:**
- Consumes: `src/llm` (`extract_receipt`, `LLMError`), `src/split_math` (`compute_split`, `SplitValidationError`), `src/session_store` (`SessionStore`, `SessionEventBus`, exceptions), `src/payment/payment_logic` (`user_list`, `payment_handling`, `exchange_currency`, `build_reason_text`, `build_currency_text`), `src/payment/payment_ui` (`UndoView`), `src/firebase_manager` (`sessions_ref`, `write_log`, `update_log`), `src/constants.py`.
- Produces:
  - `src/session_service.py`:
    - `COMMON_CURRENCIES: list[str]` = `["HKD", "JPY", "CNY", "TWD", "USD", "GBP", "EUR", "SGD", "KRW", "THB", "AUD", "CAD"]`
    - `def serialize_session(doc: dict) -> dict` (converts datetimes to ISO-8601 strings; attaches `supportedCurrencies` list ordered with `COMMON_CURRENCIES` first, then remaining `SUPPORTED_CURRENCY` codes alphabetically)
    - `async def create_receipt_session(store, event_bus, *, discord_info: dict, image_url: str, users: list[str], default_payer: str | None, title_hint: str) -> dict`
    - `async def process_receipt_session(session_id: str, image_url: str, attachment_content_type: str | None, title_hint: str, store: SessionStore, event_bus: SessionEventBus, *, extractor=extract_receipt, http_client_factory=httpx.AsyncClient) -> None`
    - `async def submit_session(body: dict, bot, store: SessionStore, event_bus: SessionEventBus, *, payment_ops=None) -> dict`
    - `async def session_cleanup_loop(store: SessionStore, interval_seconds: int = 3600) -> None`
    - `default_event_bus: SessionEventBus`
    - `def get_default_store() -> SessionStore`
    - `def track_background_task(coro) -> asyncio.Task` (stores task in module-level `set`, discards on done, logs unexpected exceptions)
  - `src/backend.py`:
    - `app: FastAPI`
    - `def configure_app(target_app: FastAPI, *, bot=None, store=None, event_bus=None, payment_ops=None) -> FastAPI` (for clean test injection)
    - `async def start_fastapi(bot=None) -> None` (sets `app.state.bot = bot` and serves Uvicorn on `0.0.0.0:8000`)
    - Routes:
      - `GET /session/{session_id}` → `FileResponse("frontend/index.html")`
      - `GET /static/...` → `StaticFiles(directory="frontend")`
      - `GET /api/sessions/{session_id}` → `200` serialized JSON, `404`, or `410`
      - `GET /api/sessions/{session_id}/events` → `text/event-stream` (`event: session\ndata: <json>\n\n`), emits current snapshot immediately, waits on `event_bus` with 2s safety poll & 15s `: keepalive` comment, closes once `status != "PROCESSING"`; returns `404`/`410` JSON before opening stream
      - `POST /api/submit` → `200 {"status": "SUBMITTED", "submittedResult": ...}`, `400`, `404`, `409`, `410`

- [ ] **Step 1: Write failing tests in `tests/test_backend_sessions.py`**

Cover all of the following using FastAPI `TestClient` + injected fake `SessionStore`, `SessionEventBus`, `payment_ops`, and fake Discord `bot`:
- `GET /api/sessions/{id}` returns `200` with ISO timestamps and `supportedCurrencies` starting with `HKD`, `JPY`, `CNY`; `404` when missing; `410` when expired.
- `GET /api/sessions/{id}/events` streams `event: session` and closes immediately when status is already `READY`, and transitions from `PROCESSING` to `READY` when `event_bus.publish(...)` fires.
- `process_receipt_session`: downloads raw bytes, falls back to `title_hint` when LLM returns empty `title`, falls back to `"HKD"` when LLM returns unsupported currency `"XYZ"`, sets `READY` with `llmMeta` including `reasoningEffort`, and publishes to `event_bus`.
- `process_receipt_session` on exception (including an exception string containing an API key pattern): sets `ERROR` with a sanitized user-facing error message and never leaks the secret.
- `POST /api/submit` valid non-HKD submission: calls `exchange_currency` **exactly once**, applies `payment_handling` per debtor, writes `write_log` with `sessionId`, posts Discord confirmation embed (with `imageUrl`) + `UndoView`, returns `200` with `status == "SUBMITTED"`, and second submit returns `409`.
- `POST /api/submit` with negative net debtor: reverts claim (`READY` restored) and returns `400` naming the debtor.
- `POST /api/submit` from `ERROR` status (manual entry after LLM failure) succeeds (`ERROR -> SUBMITTING -> SUBMITTED`).
- `POST /api/submit` when Discord confirmation raises **after** `payment_handling` ran: still marks session `SUBMITTED` with `warning` set and returns `200` (so retries cannot double-charge).
- `UndoView` undo callback reverses applied transactions in reverse order, calls `update_log(ref, cancelled=True)`, sends `__UNDO__` lines to `log_channel`, writes `"manage"` undo logs, and replies `"All records have been undone!"` (or `"Undo has been executed!"` for 1 record).
- `GET /session/{id}` returns `200` HTML shell.

- [ ] **Step 2: Run pytest to verify tests fail**

Run: `uv run --python 3.12 pytest tests/test_backend_sessions.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'session_service'`.

- [ ] **Step 3: Implement `src/session_service.py` and update `src/backend.py`**

- Resolve `frontend/` path relative to repo root (`Path(__file__).resolve().parent.parent / "frontend"`) so `FileResponse` and `StaticFiles` work regardless of CWD.
- In `submit_session`: validate & compute split via `compute_split` *after* `claim_for_submit`; call `exchange_currency(currency, 1.0)` once when `currency != UNIFIED_CURRENCY`; revert claim on `SplitValidationError` or any error before the first `payment_handling` call; once `payment_applied = True`, finalize `SUBMITTED` even if Discord posting raises (storing `warning`).
- In `submit_session`, spawn the `UndoView.wait()` listener with `track_background_task(...)` so `POST /api/submit` returns immediately.
- Handle `messageId` reply fallback: fetch channel (`get_channel` then `fetch_channel`), try `fetch_message` + `reply()`, fall back to `channel.send()` if `NotFound`/`HTTPException`.
- Truncate `title` reason to 120 chars; default to `"receipt split"` when blank.
- Keep `src/backend.py`'s existing `/` and `/keep_alive` endpoints unchanged.
- Guard `session_cleanup_loop` so exceptions inside one iteration are logged and the loop keeps running.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run --python 3.12 pytest tests/test_backend_sessions.py -v`
Expected: PASS.

- [ ] **Step 5: Commit Task 3**

```bash
git add src/session_service.py src/backend.py tests/test_backend_sessions.py
git commit -m "feat: add session service, SSE endpoint, and submit API"
```

---

### Task 4: Discord `!pm` Image Trigger & `on_ready` Background Task Guard

**Files:**
- Modify: `src/payment/payment_logic.py:618-700`
- Modify: `src/main.py:46-51,110-116`
- Test: `tests/test_discord_image_trigger.py`

**Interfaces:**
- Consumes: `src/constants.py` (`APP_PUBLIC_URL`, `LLM_PROVIDER`, `LLM_MODEL`, `LLM_REASONING_EFFORT`), `src/session_service.py` (`create_receipt_session`, `process_receipt_session`, `session_cleanup_loop`, `get_default_store`, `default_event_bus`, `track_background_task`), `src/utils.py` (`get_mapped_name`, `B`).
- Produces:
  - `src/payment/payment_logic.py`:
    - `IMAGE_EXTENSIONS: frozenset[str]` = `frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})`
    - `def find_first_image_attachment(attachments) -> object | None`
    - `async def start_receipt_image_flow(message, attachment, title_hint: str) -> None` (called by `payment_system` when `attachment is not None and not cmd_input and not is_multi_line`)
  - `src/main.py`:
    - `async def start_background_tasks(bot) -> None` (idempotent via module/attribute flag `_background_tasks_started` on `bot` so reconnects never spawn duplicate `ping_bot`, `start_fastapi`, or `session_cleanup_loop`).

- [ ] **Step 1: Write failing tests in `tests/test_discord_image_trigger.py`**

Tests (mocking `firebase_manager` before importing `payment_logic` if needed, or patching module attrs):
- `find_first_image_attachment`: matches `content_type="image/png"`, skips `application/pdf`, matches `filename="bill.WEBP"` when `content_type` is `None`.
- Bare `!pm` + image attachment: creates session (`title_hint=""`, `default_payer="jaga"` when mapped user is in `user_list`), replies with `{APP_PUBLIC_URL}/session/{session_id}` mentioning 2-hour expiry, and schedules `process_receipt_session` via `track_background_task`.
- `!pm dinner ichiran` + image (`len(msg) < 5`): triggers image flow with `title_hint="dinner ichiran"`.
- `!pm` + image when `APP_PUBLIC_URL` is empty: replies with config error message and creates NO session.
- Full inline `!pm larry owe jaga 50 dinner` + image (`cmd_input=True`): does NOT enter image flow (continues normal text path).
- `start_background_tasks(bot)` called twice (simulating `on_ready()` reconnect): creates `ping_bot`, `start_fastapi(bot)`, and `session_cleanup_loop` tasks exactly once.

- [ ] **Step 2: Run pytest to verify tests fail**

Run: `uv run --python 3.12 pytest tests/test_discord_image_trigger.py -v`
Expected: FAIL (`ImportError` / missing helper).

- [ ] **Step 3: Modify `src/payment/payment_logic.py` and `src/main.py`**

- In `src/payment/payment_logic.py`: add `find_first_image_attachment` and `start_receipt_image_flow`; inside `payment_system`, right after computing `cmd_input` and `is_multi_line`, check `if not cmd_input and not is_multi_line and (image_att := find_first_image_attachment(message.message.attachments)):` and invoke `start_receipt_image_flow(...)` then `return`. Resolve `default_payer = get_mapped_name(message.author.id)` only if it is in `user_list` (else `None`). Extract `title_hint = message.message.content.split(maxsplit=1)[1].strip()` when `len(msg) > 1` else `""`.
- In `src/main.py`: pass `bot` into `start_fastapi(bot)`, create `session_cleanup_loop(get_default_store())`, and guard `start_background_tasks(bot)` with `if getattr(bot, "_background_tasks_started", False): return` and set `bot._background_tasks_started = True`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run --python 3.12 pytest tests/test_discord_image_trigger.py -v`
Expected: PASS.

- [ ] **Step 5: Commit Task 4**

```bash
git add src/payment/payment_logic.py src/main.py tests/test_discord_image_trigger.py
git commit -m "feat: trigger receipt image flow from !pm and guard on_ready tasks"
```

---

### Task 5: Mobile-First Pinned Split-Pane Web Frontend (`frontend/`)

**Files:**
- Create: `frontend/math.js`
- Create: `frontend/index.html`
- Create: `frontend/styles.css`
- Create: `frontend/app.js`
- Test: `tests/test_frontend_math.mjs`

**Interfaces:**
- Consumes: Backend routes from Task 3:
  - `GET /api/sessions/{sessionId}`
  - `GET /api/sessions/{sessionId}/events` (SSE `event: session`)
  - `POST /api/submit` body `{ sessionId, payer, title, currency, serviceCharge, items: [{ name, price, owners }] }`
- Produces:
  - `frontend/math.js`:
    - `export function parsePriceInput(raw, sign)` (`sign` is `1` or `-1`; if `raw` begins with `-`, honors negative sign; returns `number | null`)
    - `export function computeClientSplit({ payer, serviceCharge, items, validUsers = null, roundDp = 3 })` returning `{ ok: boolean, debtors: Array<{ debtor: string, amount: number }>, totalOwed: number, itemErrors: Map<number, string>, negativeDebtors: Array<{ debtor: string, amount: number }>, errors: string[] }`
  - Complete mobile-first web UI served at `/session/{session_id}` with zero build step and zero committed `.json` files.

- [ ] **Step 1: Write failing tests in `tests/test_frontend_math.mjs`**

```javascript
import assert from "node:assert/strict";
import test from "node:test";
import { computeClientSplit, parsePriceInput } from "../frontend/math.js";

test("parsePriceInput handles sign toggle and typed minus", () => {
  assert.equal(parsePriceInput("20.5", -1), -20.5);
  assert.equal(parsePriceInput("-20.5", 1), -20.5);
  assert.equal(parsePriceInput("-20.5", -1), -20.5);
  assert.equal(parsePriceInput("0", 1), 0);
  assert.equal(parsePriceInput("", 1), null);
  assert.equal(parsePriceInput("abc", 1), null);
});

test("computeClientSplit matches server split math with SC and payer exclusion", () => {
  const res = computeClientSplit({
    payer: "jaga",
    serviceCharge: true,
    items: [
      { name: "Ramen", price: 98, owners: ["jaga", "larry"] },
      { name: "Gyoza", price: 42, owners: ["larry", "741"] },
    ],
  });
  assert.equal(res.ok, true);
  assert.deepEqual(res.debtors, [
    { debtor: "741", amount: 23.1 },
    { debtor: "larry", amount: 77 },
  ]);
  assert.equal(res.totalOwed, 100.1);
});

test("computeClientSplit handles negative discounts and skips zero-net debtors", () => {
  const res = computeClientSplit({
    payer: "jaga",
    serviceCharge: false,
    items: [
      { name: "Tea", price: 50, owners: ["larry"] },
      { name: "Coupon", price: -50, owners: ["larry"] },
      { name: "Cake", price: 40, owners: ["741"] },
    ],
  });
  assert.equal(res.ok, true);
  assert.deepEqual(res.debtors, [{ debtor: "741", amount: 40 }]);
  assert.equal(res.totalOwed, 40);
});

test("computeClientSplit blocks submit when a debtor net total is negative", () => {
  const res = computeClientSplit({
    payer: "jaga",
    serviceCharge: false,
    items: [
      { name: "Snack", price: 20, owners: ["larry"] },
      { name: "Huge Discount", price: -50, owners: ["larry"] },
    ],
  });
  assert.equal(res.ok, false);
  assert.equal(res.negativeDebtors[0].debtor, "larry");
  assert.equal(res.negativeDebtors[0].amount, -30);
});

test("computeClientSplit flags zero-price and zero-owner items", () => {
  const res = computeClientSplit({
    payer: "jaga",
    serviceCharge: false,
    items: [
      { name: "Bad Price", price: 0, owners: ["larry"] },
      { name: "No Owner", price: 15, owners: [] },
    ],
  });
  assert.equal(res.ok, false);
  assert.ok(res.itemErrors.has(0));
  assert.ok(res.itemErrors.has(1));
});
```

- [ ] **Step 2: Run Node tests to verify they fail**

Run: `node --test tests/test_frontend_math.mjs`
Expected: FAIL (`ERR_MODULE_NOT_FOUND`).

- [ ] **Step 3: Implement `frontend/math.js`, `frontend/index.html`, `frontend/styles.css`, and `frontend/app.js`**

- `frontend/math.js`: Implement `parsePriceInput` and `computeClientSplit` matching `src/split_math.py` (`roundDp = 3`, `1.1` multiplier when `serviceCharge` is `true`, deduplicate owners, skip `0`, error on negative non-payer debtor, require `>= 1` positive debtor).
- `frontend/index.html`: Load `/static/styles.css` and `<script type="module" src="/static/app.js">`; mobile viewport `width=device-width, initial-scale=1, viewport-fit=cover`.
- `frontend/styles.css`: Clean, crisp high-contrast mobile-first theme with `>= 44px` tap targets on pills, buttons, and sign toggles. Mobile (`< 900px`): `100dvh` flex column with top pinned receipt pane (`Hide`: `0`, `Split`: `35dvh` default, `Half`: `50dvh`, `Full`: `82dvh`), slim preset bar, independently scrollable form, sticky bottom footer + expandable breakdown drawer (respecting `env(safe-area-inset-bottom)`). Desktop (`>= 900px`): two-column grid (`45%` sticky receipt left, `55%` scrollable form + inline breakdown + Submit right). Subtle green/discount tint for negative item cards. `touch-action: none` on the zoomable image canvas.
- `frontend/app.js`:
  - Extract `sessionId` from `window.location.pathname` (`/session/<id>`).
  - Fetch/hydrate via `EventSource("/api/sessions/<id>/events")` (falling back to polling `GET /api/sessions/<id>` every `2500ms` if `EventSource` errors while still `PROCESSING`).
  - Render all states: `PROCESSING` (image preview + spinner), `READY` (pre-populated editor), `ERROR` (dismissible banner + image + 1 blank manual item row), `SUBMITTING` (disabled button + spinner), `SUBMITTED` (read-only HKD summary + exchange rate note), `410` (expired), `404` (not found).
  - Implement pointer-event pan & two-finger pinch-zoom plus `-` / `+` / `Reset` buttons on the receipt viewer.
  - Each item row has editable name, compact `+` / `−` sign toggle button, `inputmode="decimal"` price input, remove `×` button, flat member owner pills + `All` toggle chip.
  - Populate currency dropdown directly from `session.supportedCurrencies` (common currencies pinned first by backend).
  - Display inline note when currency is not `HKD` noting conversion happens on submit.
  - Disable Submit and show inline validation errors whenever `!split.ok`.
  - Send `POST /api/submit` with `{ sessionId, payer, title, currency, serviceCharge, items }`; handle `400`, `409`, `410` cleanly by showing the server's `detail` message (and re-fetching session state on `409`/`410`).

- [ ] **Step 4: Run Node tests**

Run: `node --test tests/test_frontend_math.mjs`
Expected: PASS.

- [ ] **Step 5: Visual smoke check in browser (390×844 mobile & 1280×800 desktop)**

Launch a temporary mock FastAPI server (in-memory fake session with a real SVG receipt data URL, containing both normal items and a negative discount item) on a free localhost port, delegate opening it to the `browser` subagent to verify both mobile (`390×844`) and desktop (`1280×800`) layouts, preset buttons (`Hide`/`Split`/`Half`/`Full`), sign toggle, owner chip selection, and breakdown drawer, then stop the mock server and remove any temporary script.

- [ ] **Step 6: Commit Task 5**

```bash
git add frontend/index.html frontend/styles.css frontend/math.js frontend/app.js tests/test_frontend_math.mjs
git commit -m "feat: add mobile-first pinned split-pane receipt splitter UI"
```

---

### Task 6: Documentation & Full Verification

**Files:**
- Modify: `README.md`
- Modify: `documentation/database_structure.txt`

**Interfaces:**
- Consumes: Final behavior and env vars from Tasks 1–5.
- Produces: Up-to-date README and Firestore schema docs.

- [ ] **Step 1: Update `README.md` and `documentation/database_structure.txt`**

- `README.md`: Document `!pm` with an image attachment (plus optional short title hint), environment variables (`APP_PUBLIC_URL`, `LLM_PROVIDER`, `LLM_MODEL`, `LLM_REASONING_EFFORT`, `LLM_TIMEOUT_SECONDS`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `DEEPSEEK_BASE_URL`), note that `sessions` collection auto-creates in Firestore, and document `uv run --python 3.12 python scripts/test_llm.py <image> --provider gemini --provider openai --provider deepseek --reasoning-effort low`.
- `documentation/database_structure.txt`: Add `sessions (collection)` entry listing all fields (`sessionId`, `status`, `createdAt`, `expiresAt`, `discordInfo`, `imageUrl`, `users`, `defaultPayer`, `titleHint`, `payload`, `llmMeta`, `error`, `submittedAt`, `submittedResult`).

- [ ] **Step 2: Run full test suite & syntax/import checks**

Run:
```bash
uv run --python 3.12 pytest -v && node --test tests/test_frontend_math.mjs && uv run --python 3.12 python scripts/test_llm.py --help
```
Expected: All Python tests PASS, all Node tests PASS, CLI `--help` exits 0.

- [ ] **Step 3: Check git status/diff and commit Task 6**

Verify `git status` shows no untracked temporary files, no `.json` credentials, and `.python-version` unchanged.
```bash
git add README.md documentation/database_structure.txt
git commit -m "docs: document image receipt splitting, env vars, and sessions schema"
```

---

## Self-Review Check (Completed)
- **Spec coverage:** §6.1 env vars (Task 2), §6.2 `!pm` trigger & background task (Task 4), §6.3 `sessions` schema/TTL/stale recovery/cleanup (Tasks 2–3), §6.4 multi-provider LLM + reasoning effort + negative prices + CLI tester (Task 1), §6.5 FastAPI/SSE/atomic submit/UndoView/Discord failure safety (Task 3), §6.6 mobile split-pane/sign toggle/desktop layout/states (Task 5), §8 user setup docs (Task 6).
- **Type & name consistency:** `DEFAULT_MODELS`, `ExtractedItem`, `ReceiptExtraction`, `ExtractionResult`, `LLMConfigError`, `normalize_reasoning_effort`, `extract_receipt`, `compute_split`, `SplitValidationError`, `SessionEventBus`, `SessionStore`, `claim_for_submit` -> `(doc, prev_status)`, `revert_submit_claim`, `mark_submitted`, `serialize_session`, `start_fastapi(bot)` match across all tasks.
- **Review Focus coverage:** All 5 failure modes map to explicit tests in Tasks 1–5.
