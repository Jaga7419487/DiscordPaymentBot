# Multi-Server Support & Custom Groups Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Refactor `DiscordPaymentBot` from hard-coded single-server configuration into a multi-server bot with self-service `!setup` onboarding, dynamic per-server user-to-Discord linking, and custom per-server groups with independent balances, base currencies, optional channel linkage, Discord UI / web receipt scope switching, and a non-destructive Firestore migration tool.

**Architecture:** Follow Approach 2 (per-server subcollections with Uniform Ledgers) under `guilds/{guildId}`: `users/{username}` stores identity only (`discordId`), `ledgers/main` and `ledgers/{groupId}` share an identical balance-map schema with independent `baseCurrency` and optional channel IDs, and `logs/{logId}` is indexed by `ledgerId`. A lazy, thread-safe `GuildRuntimeManager` caches `GuildState` per server and routes all background balance writes through one shared `SyncWorker` thread with a `flush()` barrier before structural writes, while `PaymentPipeline` and the web receipt splitter operate on resolved `LedgerScope`s.

**Tech Stack:** Python (`>=3.11.11`, `uv`), `discord.py ~= 2.3.2`, FastAPI, Uvicorn, `firebase-admin` / `google-cloud-firestore`, `requests`, Vanilla ES Modules frontend (`frontend/`), `pytest`, Node.js built-in test runner (`node --test`).

**Spec:** [`docs/superpowers/specs/2026-12-26-multi-server-and-groups-design.md`](../specs/2026-12-26-multi-server-and-groups-design.md)

## Global Constraints

- **Runtime & tooling:** Python `>=3.11.11`, managed by `uv` (`uv run pytest -q`, `node --test tests/test_frontend_math.mjs`), Koyeb deploys `web: python src/main.py`.
- **Zero import-time side effects:** Importing `constants`, `utils`, `firebase_manager`, `payment.*`, and `main` MUST NOT write files to disk, initialize `firebase_admin`, query Firestore, spawn threads, or crash when `PAYMENT_CHANNEL_ID`, `LOG_CHANNEL_ID`, and `BOT_OWNER_ID` are unset.
- **Module isolation:** `payment.models`, `payment.formatting`, `payment.currency`, `payment.parsing`, `payment.router`, `payment.sync_worker`, `payment.ledger`, `payment.guild_runtime`, `payment.sources.*`, `payment.pipeline`, `split_math`, `session_store`, `backend`, and `session_service` MUST NOT import `firebase_manager` or `payment.payment_logic` at module top level.
- **Concurrency & worker safety:** Use **one** shared `SyncWorker` thread (`daemon=False`) across all guilds and ledgers. Always call `sync_worker.flush()` before structural writes/deletes (`!create`, `!delete`, `!group leave`, `!group delete`, member removal). Never `await` between individual `apply_transfer(...)` calls in a batch or undo. Wrap sync Firestore and Open Exchange Rates HTTP calls in `asyncio.to_thread(...)`.
- **Validation & invariants:** `IDENTIFIER_RE = r"^[a-z0-9_-]{1,32}$"`; `RESERVED_GROUP_NAMES = frozenset({"server", "main", "all", "none", "list", "create", "edit", "info", "leave", "quit", "delete", "add", "remove", "rename", "currency", "channel", "help"})`; 1:1 `discordId` uniqueness per guild when non-null; `baseCurrency` in `SUPPORTED_CURRENCY`; strict `== 0.0` guards for user deletion, group member removal, group leave, group delete, and changing `baseCurrency`; last-member guard on `!delete` and `!group leave`.
- **Discord limits:** Plain text messages `<= 2000` chars (`!info` uses a Discord Embed, 4096-char description cap); `discord.ui.View` max 5 ActionRows (rows `0..4`); `discord.ui.Select` max 25 options (with text-command fallbacks for >25 server users or >24 custom groups).
- **Authorization:** `!setup`/`!config` and `!switch` require Discord `manage_guild` or `administrator` permission (or `BOT_OWNER_ID`). `!create`, `!link` (including overwriting an existing link on `<name>` while enforcing 1:1 `discordId` uniqueness), `!unlink`, and `!delete` follow the trusted-friends model (any member in the main payment channel). Custom groups require a linked Discord account and enforce flat, member-only permissions. Pausing a server (`active=False`) blocks both server commands and `POST /api/submit` (HTTP `409` with submit-claim revert).
- **Untouched modules:** `src/split_math.py`, `src/bookkeeping.py`, `src/encryption.py`, `src/ping_worker.py`, `src/config_logger.py`, `src/llm/*`.
- **Migration safety:** Never delete legacy top-level `users` or `logs` collections automatically; default `scripts/migrate_firestore.py` to `--dry-run`.

## Review Focus

1. **Queued balance write racing with structural delete (`SyncWorker.flush()` barrier):** Settling a user or group to `$0` and immediately running `!delete` or `!group delete` must flush all queued balance writes before executing the Firestore batch/delete so delayed writes never resurrect deleted map fields or fail against a deleted doc. → Pinned by tests in **Task 3 & Task 4**.
2. **Group activity leaking into `ledgerId="main"` logs:** Group-targeted commands (`!list -g`, `!history -g`, `!group info/create/edit/add/remove/rename/currency/channel/leave/delete`) must record their `read`/`manage` log under `ledgerId=groupId` and never double-log raw command strings under `ledgerId="main"` in `command_wrapper`. → Pinned by tests in **Task 6 & Task 8**.
3. **Mid-form scope switching in `InputView` and web receipt frontend:** Switching from `Server (HKD)` to `japan (JPY)` after selecting a payer or item owners outside `japan` must prune non-members, update active `baseCurrency`, block invalid cross-ledger submissions, and route execution/logs to `japan`. → Pinned by tests in **Task 5 & Task 7**.
4. **In-flight web receipt submission colliding with `!switch` pause, group deletion, or member removal:** `POST /api/submit` must return HTTP `409` (paused) or `400` (deleted group / removed member / unauthorized `ledgerId`) AND revert the `SUBMITTING` claim so paused sessions stay retryable once resumed. → Pinned by tests in **Task 7**.
5. **Fresh-environment boot without legacy env vars:** Importing `constants`, `utils`, `firebase_manager`, `payment.*`, and `main` in a clean subprocess with `PAYMENT_CHANNEL_ID`, `LOG_CHANNEL_ID`, and `BOT_OWNER_ID` unset (and after Task 8, with `USER_MAPPING` deleted from `constants`) must succeed with zero errors, zero disk writes, and zero threads. → Pinned by tests in **Task 1 & Task 8**.

---

## File Structure

| Action | Path | Responsibility |
|---|---|---|
| Modify | `src/constants.py` | Safe optional `PAYMENT_CHANNEL_ID`, `LOG_CHANNEL_ID`, `BOT_OWNER_ID`; `IDENTIFIER_RE`, `RESERVED_GROUP_NAMES`, `BOT_INFO_SECTIONS`, `build_help_embed_text()`; delete `USER_MAPPING` in Task 8 (once all callers are migrated). |
| Modify | `src/utils.py` | Remove `PAYMENT_CHANNEL_ID` / `USER_MAPPING` imports; parameterize `channel_to_text` & `get_mapped_name`; add `is_valid_identifier`, `is_valid_group_name`, `sanitize_bot_username`. |
| Modify | `src/payment/currency.py` | Cross-currency `exchange_currency(..., to_cur=...)` and `process_amount(..., base_currency=...)` with positive finite rate validation. |
| Modify | `src/payment/models.py` | Add `ledger_id` to `PaymentDraft`; add guild/ledger/channel/user-map fields to `BatchMetadata`. |
| Modify | `src/payment/parsing.py` | Parameterize `parse_optional_args` and `parse_payment_cmd` with `base_currency`. |
| Modify | `src/payment/router.py` | Add pure `extract_group_flag(content)` preserving all 13 `classify()` cases. |
| Modify | `src/payment/formatting.py` | Remove `USER_MAPPING` import; parameterize `build_currency_text`, `format_balance_summary`, and `format_confirmation` with `base_currency`, `title`, and `user_discord_map`. |
| Modify | `src/firebase_manager.py` | Preserve lazy init & legacy facades; add guild-scoped CRUD, atomic user batches, partial balance updates, and guild log read/write methods. |
| Create | `firestore.indexes.json` | Two composite indexes on `collectionGroup: "logs"` (`COLLECTION` scope). |
| Create | `src/payment/sync_worker.py` | Single process-wide FIFO `SyncWorker` thread with `flush()` barrier. |
| Modify | `src/payment/ledger.py` | Generalize `PaymentLedger` with guild/ledger/currency/channel metadata and optional shared `sync_worker` (preserving standalone mode when `sync_worker=None`). |
| Create | `src/payment/guild_runtime.py` | `LedgerScope`, `GuildState`, and lazy thread-safe `GuildRuntimeManager`. |
| Modify | `src/payment/payment_ui.py` | Dynamic `user_discord_map`, dynamic `base_currency` in `AmountModal`, Row-4 `SelectLedger` switcher on `InputView`, custom `title` on `UndoView`. |
| Modify | `src/payment/sources/text.py` & `ui.py` | Support `base_currency`, `content_override`, `user_discord_map`, `scopes`, and `ledger_id` on returned `PaymentDraft`. |
| Modify | `src/payment/pipeline.py` | Route audit logs, guild log writes, currency formatting, mentions, and Undo safety guard through `LedgerScope`/`BatchMetadata`/`undo_validator`. |
| Create | `src/payment/setup_ui.py` | `SetupView`, `BaseCurrencyModal`, `parse_setup_shorthand`, and `handle_setup_command`. |
| Create | `src/payment/group_ui.py` | `GroupCreateView`, `GroupEditView`, `GroupMetaModal`, text subcommands, and `handle_groups_command` / `handle_group_command`. |
| Modify | `src/session_store.py` | Optional `guild_id`, `default_ledger_id`, and `scopes` on `create_session`. |
| Modify | `src/session_service.py` | Dynamic `fallback_currency` in `process_receipt_session`; `runtime_manager` path in `submit_session` with HTTP `409`/`400` validation and claim revert; `ledgerId`/`ledgerName`/`baseCurrency` in `submittedResult`. |
| Modify | `src/backend.py` | Store `runtime_manager` on `app.state`; stop `runtime_manager.stop_worker()` on shutdown; forward `runtime_manager` into `submit_session`. |
| Modify | `frontend/math.js`, `frontend/index.html`, `frontend/app.js`, `frontend/styles.css` | Export `applyScopeChange`, add Group `<select>`, dynamic `state.unifiedCurrency`, member pruning on switch, `ledgerId` in submit body, `Group:` chip on submitted view. |
| Modify | `src/payment/payment_logic.py` | Wire `GuildRuntimeManager` lifecycle and guild-aware helpers (`show_payment_record`, `show_logs`, `list_users`, `create_user`, `delete_user`, `link_user`, `unlink_user`, `start_receipt_image_flow`, `payment_system`). |
| Modify | `src/main.py` | Guild-aware `command_wrapper`, owner-aware `notify_error`, Embed `!info`, `!setup`/`!config`, `!link`/`!unlink`/`!users`, `!groups`/`!group`/`!g`, per-server `!switch`/`!status`, DM gating, and `runtime_manager` lifecycle. |
| Create | `scripts/migrate_firestore.py` | Non-destructive, idempotent `--dry-run`/`--apply` migration script with embedded `LEGACY_USER_MAPPING` snapshot. |
| Modify | `docs/database_structure.txt` & `README.md` | Document new schema (fixing `bots` → `bot`), commands, env vars, composite indexes, and migration workflow. |
| Create / Modify | `tests/test_payment_foundation.py`, `tests/test_firebase_manager.py`, `tests/test_sync_worker.py`, `tests/test_payment_ledger.py`, `tests/test_guild_runtime.py`, `tests/test_payment_pipeline.py`, `tests/test_setup_and_group_ui.py`, `tests/test_session_store.py`, `tests/test_backend_sessions.py`, `tests/test_frontend_math.mjs`, `tests/test_discord_image_trigger.py`, `tests/test_main_commands.py`, `tests/test_migrate_firestore.py` | Full unit and integration test coverage. |

---

### Task 1: Stateless Foundation, Optional Env Vars, Validators, Cross-Currency FX & `-g` Router

**Files:**
- Modify: `src/constants.py`
- Modify: `src/utils.py`
- Modify: `src/payment/currency.py`
- Modify: `src/payment/models.py`
- Modify: `src/payment/parsing.py`
- Modify: `src/payment/router.py`
- Modify: `src/payment/formatting.py`
- Modify: `tests/test_payment_foundation.py`

**Interfaces:**
- Consumes: `constants.SUPPORTED_CURRENCY`, `constants.UNIFIED_CURRENCY` (`"HKD"`), `constants.ROUND_OFF_DP` (`3`), `constants.EXCHANGE_RATE_ROUND_OFF_DP` (`6`), `constants.OPEN_EXCHANGE_RATE_API_KEY`, `constants.EMOJI_MAPPING`, `constants.VALID_CHARS_SET`
- Produces:
  - `src/constants.py`:
    - `PAYMENT_CHANNEL_ID: int | None`, `LOG_CHANNEL_ID: int | None`, `BOT_OWNER_ID: int | None` (parsed via `_parse_optional_int_env(name: str) -> int | None`; empty/invalid → `None`, never raises at import)
    - `IDENTIFIER_RE: str = r"^[a-z0-9_-]{1,32}$"`
    - `RESERVED_GROUP_NAMES: frozenset[str] = frozenset({"server", "main", "all", "none", "list", "create", "edit", "info", "leave", "quit", "delete", "add", "remove", "rename", "currency", "channel", "help"})`
    - `BOT_INFO_SECTIONS: tuple[tuple[str, str], ...]` and `build_help_embed_text() -> str`
    - Keep `USER_MAPPING` temporarily in `src/constants.py` (unused by `src/utils.py` and `src/payment/formatting.py`) until Task 8 migrates `src/main.py` and `tests/test_discord_image_trigger.py` so every commit stays green.
  - `src/utils.py`:
    - `channel_to_text(channel, *, main_payment_channel_id: int | None = None, group_payment_channel_ids: Collection[int] = ()) -> str`
    - `get_mapped_name(user_id: int | str | None, user_discord_map: Mapping[str, str | None] | None = None) -> str | None`
    - `is_valid_identifier(value: str) -> bool`
    - `is_valid_group_name(value: str) -> bool`
    - `sanitize_bot_username(raw: str, existing: Collection[str], *, fallback_suffix: str = "0000") -> str`
  - `src/payment/currency.py`:
    - `exchange_currency(from_cur: str, amount: float, *, to_cur: str = UNIFIED_CURRENCY) -> tuple[float, float]`
    - `process_amount(amount: float | str, currency: str, service_charge: bool, *, exchange_fn: Callable[..., tuple[float, float]] = exchange_currency, base_currency: str = UNIFIED_CURRENCY) -> tuple[float, float]` (inspects `exchange_fn` signature: passes `to_cur=base_currency` when accepted so legacy 2-arg test lambdas `lambda c, a: ...` remain compatible)
  - `src/payment/models.py`:
    - `PaymentDraft(..., ledger_id: str = "main")`
    - `BatchMetadata(..., guild_id: str | None = None, ledger_id: str = "main", ledger_name: str = "server", is_main: bool = True, base_currency: str = UNIFIED_CURRENCY, log_channel_id: int | None = None, channel_id: int | None = None, user_discord_map: Mapping[str, str | None] | None = None, main_payment_channel_id: int | None = None, group_payment_channel_ids: tuple[int, ...] = ())`
  - `src/payment/parsing.py`:
    - `parse_optional_args(args: list[str], *, base_currency: str = UNIFIED_CURRENCY) -> tuple[bool, str, str] | Literal[False]`
    - `parse_payment_cmd(tokens: list[str], valid_users: Collection[str], *, base_currency: str = UNIFIED_CURRENCY) -> PaymentDraft | str`
  - `src/payment/router.py`:
    - `extract_group_flag(content: str) -> tuple[str | None, str, str | None]` (returns `(target, stripped_content, error)`)
  - `src/payment/formatting.py`:
    - `build_currency_text(currency: str, exchange_rate: float, *, base_currency: str = UNIFIED_CURRENCY) -> str`
    - `format_balance_summary(payment_records: Mapping[str, float], author_id: int | None = None, *, user_discord_map: Mapping[str, str | None] | None = None, title: str | None = None, base_currency: str = UNIFIED_CURRENCY) -> str`
    - `format_confirmation(applied: Sequence[AppliedPayment], *, user_discord_map: Mapping[str, str | None] | None = None) -> str`

- [ ] **Step 1: Write failing tests in `tests/test_payment_foundation.py`**

Replace `from constants import USER_MAPPING` with a local `TEST_USER_MAPPING = {"jaga": "635760265975169044", "larry": "641546398764105759", "741": "688994217745580067"}` and add these tests (updating existing `format_balance_summary`/`format_confirmation` calls to pass `user_discord_map=TEST_USER_MAPPING`):

```python
def test_optional_env_vars_and_clean_import_without_legacy_channel_envs(tmp_path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    for key in ("PAYMENT_CHANNEL_ID", "LOG_CHANNEL_ID", "BOT_OWNER_ID"):
        env.pop(key, None)
    code = (
        "import constants, utils, payment.models, payment.formatting, "
        "payment.currency, payment.parsing, payment.router\n"
        "assert constants.PAYMENT_CHANNEL_ID is None\n"
        "assert constants.LOG_CHANNEL_ID is None\n"
        "assert constants.BOT_OWNER_ID is None\n"
        "assert 'server' in constants.RESERVED_GROUP_NAMES\n"
        "assert len(constants.build_help_embed_text()) <= 4096\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr


def test_utils_validators_channel_to_text_and_sanitize():
    from utils import (
        channel_to_text,
        get_mapped_name,
        is_valid_group_name,
        is_valid_identifier,
        sanitize_bot_username,
    )

    assert is_valid_identifier("jaga_1-a") is True
    assert is_valid_identifier("bad.name") is False
    assert is_valid_identifier("bad/name") is False
    assert is_valid_identifier("a" * 33) is False
    assert is_valid_group_name("japan-2026") is True
    assert is_valid_group_name("server") is False
    assert is_valid_group_name("main") is False
    assert is_valid_group_name("delete") is False
    assert sanitize_bot_username("Alice Tan!", []) == "alice_tan"
    assert sanitize_bot_username("Alice Tan!", ["alice_tan"]) == "alice_tan_2"
    assert sanitize_bot_username("!!!", [], fallback_suffix="9876") == "user_9876"
    assert sanitize_bot_username("a" * 40, ["a" * 32]) == ("a" * 30) + "_2"
    assert get_mapped_name(635760265975169044, TEST_USER_MAPPING) == "jaga"
    assert get_mapped_name(635760265975169044, {}) is None
    assert channel_to_text(SimpleNamespace(id=10), main_payment_channel_id=10) == "payment"
    assert channel_to_text(SimpleNamespace(id=20), main_payment_channel_id=10, group_payment_channel_ids=(20,)) == "payment"
    assert channel_to_text(SimpleNamespace(id=30), main_payment_channel_id=10, group_payment_channel_ids=(20,)) == "others"


def test_extract_group_flag_and_classify_preserved():
    from payment.router import extract_group_flag

    assert extract_group_flag("!pm -g japan Ichiran") == ("japan", "!pm Ichiran", None)
    assert extract_group_flag("!pm -g Japan\njaga owe larry 500") == ("japan", "!pm\njaga owe larry 500", None)
    assert extract_group_flag("!pm -g japan larry owe jaga 500 ramen") == ("japan", "!pm larry owe jaga 500 ramen", None)
    assert extract_group_flag("!pm -g japan") == ("japan", "!pm", None)
    assert extract_group_flag("!pm larry owe jaga 50") == (None, "!pm larry owe jaga 50", None)
    target, _, err = extract_group_flag("!pm -g")
    assert target is None and err is not None
    assert classify(extract_group_flag("!pm -g japan\njaga owe larry 500")[1]) == "text"
    assert classify(extract_group_flag("!pm -g japan Ichiran")[1], has_image=True) == "image"
    assert classify(extract_group_flag("!pm -g japan")[1]) == "ui"


def test_cross_currency_exchange_and_base_currency_defaults(monkeypatch):
    assert exchange_currency("JPY", 500.0, to_cur="JPY") == (500.0, 1.0)

    class FakeResp:
        def json(self):
            return {"rates": {"HKD": 7.8, "JPY": 156.0, "USD": 1.0}}

    monkeypatch.setattr("payment.currency.requests.get", lambda *a, **kw: FakeResp())
    converted, rate = exchange_currency("HKD", 10.0, to_cur="JPY")
    assert rate == 20.0
    assert converted == pytest.approx(200.0)
    assert process_amount(10.0, "HKD", True, base_currency="JPY") == (220.0, 20.0)

    class BadResp:
        def json(self):
            return {"rates": {"HKD": 0.0, "JPY": 156.0}}

    monkeypatch.setattr("payment.currency.requests.get", lambda *a, **kw: BadResp())
    with pytest.raises(ValueError, match="rate"):
        exchange_currency("HKD", 10.0, to_cur="JPY")

    draft = parse_payment_cmd(["jaga", "owe", "larry", "500"], ["jaga", "larry"], base_currency="JPY")
    assert draft.currency == "JPY"
    assert build_currency_text("JPY", 1.0, base_currency="JPY") == ""
    assert build_currency_text("HKD", 20.0, base_currency="JPY") == " [HKD(1) -> JPY(20.0)]"
    titled = format_balance_summary({"jaga": 50.0, "larry": -50.0}, title="Group: japan (JPY)")
    assert titled.startswith("### Group: japan (JPY)\n")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_payment_foundation.py -v`
Expected: FAIL (`PAYMENT_CHANNEL_ID` raises or non-`None`, missing `extract_group_flag` / `is_valid_identifier` / `to_cur` / `user_discord_map` parameters).

- [ ] **Step 3: Implement the Task 1 updates**

- In `src/constants.py`: add `_parse_optional_int_env(name: str) -> int | None` (strip whitespace, return `None` if empty or non-integer), set `PAYMENT_CHANNEL_ID`, `LOG_CHANNEL_ID`, and `BOT_OWNER_ID` via it; add `IDENTIFIER_RE`, `RESERVED_GROUP_NAMES`, `BOT_INFO_SECTIONS` (General, Setup & Users, Groups, Payment, Utilities), and `build_help_embed_text() -> str` (joining sections under 4096 chars); update `BOT_DESCRIPTION` from it (keeping `BOT_DESCRIPTION` concise or redirecting to `build_help_embed_text()`). Keep `USER_MAPPING` until Task 8 deletes it.
- In `src/utils.py`: drop `PAYMENT_CHANNEL_ID` and `USER_MAPPING` imports; implement `channel_to_text`, `get_mapped_name`, `is_valid_identifier` (lowercase check against `IDENTIFIER_RE`), `is_valid_group_name` (`is_valid_identifier` and not in `RESERVED_GROUP_NAMES`), and `sanitize_bot_username` (lowercase, replace runs of non-`[a-z0-9_-]` with `_`, strip leading/trailing `_`, empty → `f"user_{fallback_suffix[-4:]}"`, clamp base to 32 chars, append `_2`/`_3`... trimming base so total `<= 32` chars on collision with lowercased `existing`).
- In `src/payment/currency.py`: add `to_cur: str = UNIFIED_CURRENCY` to `exchange_currency` (normalize uppercase, short-circuit `from_cur == to_cur`, validate both `rates.get(to_cur)` and `rates.get(from_cur)` are finite numbers `> 0` before dividing, raising `ValueError` otherwise). Add `base_currency: str = UNIFIED_CURRENCY` to `process_amount`, using `inspect.signature` to pass `to_cur=base_currency` when supported.
- In `src/payment/models.py`: add `ledger_id: str = "main"` to `PaymentDraft` and the guild/ledger/channel/user-map optional fields to `BatchMetadata`.
- In `src/payment/parsing.py`: add keyword-only `base_currency: str = UNIFIED_CURRENCY` to `parse_optional_args` and `parse_payment_cmd`.
- In `src/payment/router.py`: implement `extract_group_flag(content: str)`: inspect line 1 tokens preserving `\n` and remaining lines; if line 1 starts with `!pm` (case-insensitive) and token 1 is `-g`: return `(None, content, "Please specify a group name after -g (e.g. -g japan or -g server).")` if token 2 missing, else return `(tokens[2].lower(), reconstructed_content_without_flag_pair, None)`.
- In `src/payment/formatting.py`: remove `USER_MAPPING` import; add keyword-only `base_currency`, `user_discord_map`, and `title` parameters. When `title` is provided, prepend `f"### {title}\n"` (keeping headerless output when `title is None`). Also ensure `_build_mentions` resolves strictly from `user_discord_map or {}`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_payment_foundation.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/constants.py src/utils.py src/payment/currency.py src/payment/models.py src/payment/parsing.py src/payment/router.py src/payment/formatting.py tests/test_payment_foundation.py
git commit -m "feat: add multi-server foundation, validators, cross-currency FX, and -g flag router"
```

---

### Task 2: Guild-Scoped `FirebaseManager` & `firestore.indexes.json`

**Files:**
- Modify: `src/firebase_manager.py`
- Create: `firestore.indexes.json`
- Modify: `tests/test_firebase_manager.py`

**Interfaces:**
- Consumes: `constants.FIREBASE_KEY`, `constants.FIREBASE_KEY_PATH`, `constants.TIMEZONE`, `firebase_admin.firestore`
- Produces (`src/firebase_manager.py`, additions on `FirebaseManager` while preserving lazy init and existing legacy methods for migration/backward compat):
  - `guilds_ref` property → `self.db.collection("guilds")`
  - `guild_ref(self, guild_id: str)`
  - `guild_users_ref(self, guild_id: str)`
  - `guild_ledgers_ref(self, guild_id: str)`
  - `guild_logs_ref(self, guild_id: str)`
  - `load_guild(self, guild_id: str) -> dict | None` — returns `{"config": dict, "users": dict[str, dict], "ledgers": dict[str, dict]}` or `None` when `guilds/{guildId}` does not exist
  - `save_guild_setup(self, guild_id: str, *, payment_channel_id: int, log_channel_id: int, base_currency: str, timestamp: datetime, initial_users: Mapping[str, str | None] | None = None, is_reconfigure: bool = False) -> None` — atomic batch creating/updating `guilds/{guildId}`, `ledgers/main` (preserving existing `balances` when `is_reconfigure=True`), and any `initial_users` (setting `discordId` and `balances.<username> = 0.0`)
  - `set_guild_active(self, guild_id: str, active: bool, timestamp: datetime) -> None`
  - `create_guild_user_batch(self, guild_id: str, username: str, discord_id: str | None, timestamp: datetime) -> None` — atomic batch creating `users/{username}` and setting `balances.<username> = 0.0` on `ledgers/main`
  - `delete_guild_user_batch(self, guild_id: str, username: str, group_ids: Sequence[str], timestamp: datetime) -> None` — atomic batch deleting `users/{username}` and `firestore.DELETE_FIELD` on `balances.<username>` across `main` + `group_ids`
  - `update_guild_user_link(self, guild_id: str, username: str, discord_id: str | None, timestamp: datetime) -> None`
  - `create_guild_ledger(self, guild_id: str, ledger_id: str, data: dict) -> None`
  - `update_guild_ledger(self, guild_id: str, ledger_id: str, updates: dict, *, remove_members: Sequence[str] = ()) -> None` — sets `balances.<member> = firestore.DELETE_FIELD` for each name in `remove_members`
  - `delete_guild_ledger(self, guild_id: str, ledger_id: str) -> None`
  - `get_guild_ledger(self, guild_id: str, ledger_id: str) -> dict | None`
  - `update_ledger_balances(self, guild_id: str, ledger_id: str, balances: Mapping[str, float], timestamp: datetime) -> None` — partial `.update(...)` on `balances.<user>` keys + `updatedAt`
  - `write_guild_log(self, guild_id: str, log_type: str, channel: str, channel_id: int, entered_by: str, cmd: str, timestamp: datetime, *, ledger_id: str = "main", ledger_name: str = "server", **kwargs) -> firestore.DocumentReference`
  - `get_guild_logs(self, guild_id: str, n: int, *, ledger_id: str = "main", command_type: str | None = "payment") -> list[dict]` — filters `ledgerId == ledger_id`, optional `type == command_type`, orders `timestamp DESC`, limits `n`
- Produces `firestore.indexes.json` matching Spec §6.3 verbatim (`collectionGroup: "logs"`, `queryScope: "COLLECTION"`, indexes on `(ledgerId ASC, type ASC, timestamp DESC)` and `(ledgerId ASC, timestamp DESC)`).

- [ ] **Step 1: Write failing tests in `tests/test_firebase_manager.py`**

Add an in-memory recursive fake Firestore DB supporting `collection()`, `document()`, `batch()` (`set`/`update`/`delete`/`commit`), `DELETE_FIELD` sentinel handling, dot-path updates (`balances.alice`), and query filters (`where`/`order_by`/`limit`). Assert:
- `load_guild("missing")` returns `None`.
- `save_guild_setup` writes `guilds/g1` (`setupComplete=True`, `active=True`), `ledgers/main` (`name="server"`, `isMain=True`, `baseCurrency="HKD"`), and `initial_users` (`users/jaga` + `balances["jaga"] == 0.0`).
- Reconfiguring via `save_guild_setup(..., is_reconfigure=True, payment_channel_id=99)` preserves existing `balances["jaga"] == 42.0`.
- `create_guild_user_batch`, `update_ledger_balances` (disjoint partial updates do not clobber each other), `update_guild_user_link`, and `delete_guild_user_batch` (deletes `users/tom` and removes `tom` from `main` and `grp-1` `balances` via `DELETE_FIELD`).
- `write_guild_log` writes `channelId`, `ledgerId`, `ledgerName`, and `currency` under `guilds/g1/logs`; `get_guild_logs("g1", 5, ledger_id="grp-1", command_type="payment")` isolates guild AND ledger.
- Two guilds `g1` and `g2` can both store `users/jaga` and `ledgers/main` with zero collision.
- `firestore.indexes.json` parses as valid JSON with the exact 2 indexes on `collectionGroup == "logs"`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_firebase_manager.py -v`
Expected: FAIL (`AttributeError: 'FirebaseManager' object has no attribute 'load_guild'`, missing `firestore.indexes.json`).

- [ ] **Step 3: Implement guild-scoped methods in `src/firebase_manager.py` and create `firestore.indexes.json`**

Use `self.db.batch()` for `save_guild_setup`, `create_guild_user_batch`, and `delete_guild_user_batch`, and `firestore.DELETE_FIELD` for member removals. Use `firestore.FieldFilter` (already imported in `src/firebase_manager.py`) in `get_guild_logs`. For `update_ledger_balances`, build `{f"balances.{user}": float(bal) for user, bal in balances.items()}` plus `"updatedAt": timestamp.astimezone(TIMEZONE)` and call `.update(...)` on `self.guild_ledgers_ref(guild_id).document(ledger_id)`.

Write `firestore.indexes.json` with the exact JSON from Spec §6.3.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_firebase_manager.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/firebase_manager.py firestore.indexes.json tests/test_firebase_manager.py
git commit -m "feat: add guild-scoped Firestore operations and composite indexes"
```

---

### Task 3: Shared `SyncWorker` & Generalized `PaymentLedger`

**Files:**
- Create: `src/payment/sync_worker.py`
- Modify: `src/payment/ledger.py`
- Create: `tests/test_sync_worker.py`
- Modify: `tests/test_payment_ledger.py`

**Interfaces:**
- Consumes: `constants.ROUND_OFF_DP`, `constants.UNIFIED_CURRENCY`, `payment.formatting.format_balance_summary`
- Produces (`src/payment/sync_worker.py`):
  - `class SyncWorker`:
    - `__init__(self, repo: Any = None, *, repo_getter: Callable[[], Any] | None = None) -> None` (zero threads/I/O in `__init__`)
    - `@property def is_alive(self) -> bool`
    - `def start(self) -> None` (idempotent, single `daemon=False` thread named `"payment-sync-worker"`)
    - `def stop(self, timeout: float | None = None) -> None` (idempotent; preserves live thread reference if timed out)
    - `def enqueue(self, task: dict[str, Any]) -> None`
    - `def flush(self, timeout: float | None = None) -> bool` (if worker not alive returns `True` immediately; otherwise enqueues `{"type": "__flush__", "event": event}` and returns `event.wait(timeout=timeout)`)
    - Handles task types `"update_balances"` → `repo.update_ledger_balances(task["guild_id"], task["ledger_id"], task["balances"], task["timestamp"])`, `"create"`, `"delete"`, `"payment"`, and `"__flush__"` (`event.set()` in `finally`).
- Produces (`src/payment/ledger.py`):
  - `PaymentLedger.__init__(self, repo: Any = None, *, initial_records: Mapping[str, float] | None = None, guild_id: str | None = None, ledger_id: str = "main", name: str = "server", is_main: bool = True, base_currency: str = UNIFIED_CURRENCY, payment_channel_id: int | None = None, log_channel_id: int | None = None, sync_worker: SyncWorker | None = None)`
  - Properties: `records`, `users`
  - Methods: `all_balances_zero(self) -> bool`, `has_member(self, name: str) -> bool`, `member_balance(self, name: str) -> float`, `replace_records(self, records: Mapping[str, float]) -> None`, `load(self) -> dict[str, float]` (calls `repo.get_guild_ledger(guild_id, ledger_id)["balances"]` when `guild_id` is set, else `repo.fetch_payment_list()`), `refetch(self) -> dict[str, float]`, `start_worker(self) -> None` (no-op when `self._sync_worker is not None`), `stop_worker(self, timeout=None) -> None` (no-op when `self._sync_worker is not None`), `apply_transfer(self, ppl_to_pay: str, ppl_get_paid: str, amount: float, timestamp: datetime) -> str` (enqueues one `update_balances` task to `sync_worker` when present, else per-user `"payment"` tasks to standalone queue), `format_records(self, author_id: int | None = None, *, user_discord_map: Mapping[str, str | None] | None = None) -> str` (passes `title=f"Server ({self.base_currency})" if self.is_main else f"Group: {self.name} ({self.base_currency})"` and `base_currency=self.base_currency`).

- [ ] **Step 1: Write failing tests in `tests/test_sync_worker.py` and `tests/test_payment_ledger.py`**

In `tests/test_sync_worker.py`, test:
- `SyncWorker()` spawns zero threads in `__init__`, `start()` / `stop()` are idempotent.
- FIFO ordering across multiple `(guild_id, ledger_id)` `update_balances` tasks.
- A transient exception inside the first `update_ledger_balances` call is caught/logged, does not kill the worker, and `flush(timeout=2.0)` still returns `True` after subsequent tasks run (**Review Focus #1**).
- `flush(timeout=0.05)` returns `False` when blocked on a slow write and releases cleanly once unblocked.
- Two `PaymentLedger` instances sharing one `SyncWorker` spawn only **1** thread and enqueue `update_balances` tasks tagged with their respective `guild_id`/`ledger_id`.
- Importing `payment.sync_worker` does not import `firebase_manager` or `payment.payment_logic` (clean subprocess test).

In `tests/test_payment_ledger.py`, add tests for `all_balances_zero()`, `has_member()`, `member_balance()`, `replace_records()`, group header formatting (`### Group: japan (JPY)`), and `guild_id` load via `get_guild_ledger`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_sync_worker.py tests/test_payment_ledger.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'payment.sync_worker'`).

- [ ] **Step 3: Implement `src/payment/sync_worker.py` and update `src/payment/ledger.py`**

Ensure `SyncWorker._run()` wraps each task in `try ... except Exception: logger.exception(...) finally: self._queue.task_done()` and sets the `__flush__` event unconditionally inside its `try`/`finally`. In `PaymentLedger`, preserve exact diff prose (`should receive`, `needs to pay`, `(new record)`, `doesn't need to pay`) and exact `"**ERROR: Person not found**"` return when any payer/payee is missing. When `self._sync_worker is not None`, deduplicate affected usernames preserving order and enqueue one `update_balances` task containing `{u: self._payment_records[u] for u in unique_users}`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_sync_worker.py tests/test_payment_ledger.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/payment/sync_worker.py src/payment/ledger.py tests/test_sync_worker.py tests/test_payment_ledger.py
git commit -m "feat: add shared SyncWorker with flush barrier and generalize PaymentLedger"
```

---

### Task 4: `GuildState`, `LedgerScope` & `GuildRuntimeManager`

**Files:**
- Create: `src/payment/guild_runtime.py`
- Create: `tests/test_guild_runtime.py`

**Interfaces:**
- Consumes: `utils.is_valid_identifier`, `utils.is_valid_group_name`, `constants.SUPPORTED_CURRENCY`, `constants.UNIFIED_CURRENCY`, `payment.ledger.PaymentLedger`, `payment.sync_worker.SyncWorker`, Task 2 `FirebaseManager` guild methods (resolved lazily only when `firebase_mgr` is `None`)
- Produces (`src/payment/guild_runtime.py`):
  - `_UNSET = object()`
  - `@dataclass class LedgerScope`: `guild_id: str`, `ledger: PaymentLedger`, `log_channel_id: int`, `user_discord_map: dict[str, str | None]`, `main_payment_channel_id: int`, `group_payment_channel_ids: tuple[int, ...]`
  - `@dataclass class GuildState`:
    - Fields: `guild_id: str`, `active: bool = False`, `setup_complete: bool = False`, `users: dict[str, str | None] = field(default_factory=dict)`, `main_ledger: PaymentLedger | None = None`, `groups: dict[str, PaymentLedger] = field(default_factory=dict)`
    - `get_username_by_discord_id(self, discord_id: int | str | None) -> str | None`
    - `get_ledger(self, ledger_id: str) -> PaymentLedger | None`
    - `get_group_by_name(self, name: str) -> PaymentLedger | None`
    - `get_user_groups(self, username: str) -> list[PaymentLedger]` (sorted by `name`)
    - `get_allowed_payment_channels(self) -> set[int]`
    - `get_log_channel_id(self, ledger_id: str) -> int | None` (`group.log_channel_id` if non-main and not `None`, else `main.log_channel_id`)
    - `make_scope(self, ledger_id: str) -> LedgerScope | None`
    - `resolve_target_ledger(self, channel_id: int, author_discord_id: int | str | None, *, explicit_target: str | None = None) -> tuple[PaymentLedger | None, str | None, bool]` — `(ledger, error, auto_selected)` implementing Spec §7.4
    - `build_scopes_for_discord_user(self, discord_id: int | str | None) -> list[dict[str, Any]]` — `[main_scope, *caller_groups_sorted]` with `{ledgerId, name, isMain, baseCurrency, users, defaultPayer}`
  - `class GuildRuntimeManager`:
    - `__init__(self, firebase_mgr: Any = None, *, sync_worker: SyncWorker | None = None) -> None` (zero I/O or threads in `__init__`)
    - `start_worker() -> None`, `stop_worker(timeout: float | None = None) -> None`
    - `get_guild(self, guild_id: int | str) -> GuildState` (thread-safe lazy load + cache)
    - `invalidate_guild(self, guild_id: int | str) -> None`
    - `save_setup(self, guild_id: int | str, *, payment_channel_id: int, log_channel_id: int | None, base_currency: str, timestamp: datetime, initial_users: Mapping[str, str | None] | None = None) -> tuple[bool, str, GuildState]`
    - `toggle_active(self, guild_id: int | str, timestamp: datetime) -> bool`
    - `create_user(self, guild_id: int | str, name: str, discord_id: str | None, timestamp: datetime) -> tuple[bool, str]`
    - `link_user(self, guild_id: int | str, name: str, discord_id: str, timestamp: datetime) -> tuple[bool, str]`
    - `unlink_user(self, guild_id: int | str, name: str, timestamp: datetime) -> tuple[bool, str]`
    - `delete_user(self, guild_id: int | str, name: str, timestamp: datetime) -> tuple[bool, str]`
    - `create_group(self, guild_id: int | str, *, creator_username: str, name: str, members: Sequence[str], base_currency: str | None = None, payment_channel_id: int | None = None, log_channel_id: int | None = None, timestamp: datetime) -> tuple[bool, str, PaymentLedger | None]`
    - `edit_group(self, guild_id: int | str, group_id: str, *, new_name: str | None = None, new_members: Sequence[str] | None = None, new_base_currency: str | None = None, payment_channel_id: Any = _UNSET, log_channel_id: Any = _UNSET, timestamp: datetime) -> tuple[bool, str]`
    - `leave_group(self, guild_id: int | str, group_id: str, username: str, timestamp: datetime) -> tuple[bool, str]`
    - `delete_group(self, guild_id: int | str, group_id: str) -> tuple[bool, str]`
    - `refetch_ledger(self, guild_id: int | str, ledger_id: str) -> dict[str, float] | None`
    - `validate_undo_target(self, guild_id: int | str, ledger_id: str, usernames: Sequence[str]) -> PaymentLedger | None`

- [ ] **Step 1: Write failing tests in `tests/test_guild_runtime.py`**

Build a `FakeGuildRepo` recording every method call including `"flush"` events and write tests verifying:
- Module import isolation (`payment.guild_runtime` does not eagerly import `firebase_manager` or `payment.payment_logic`).
- Guild A and Guild B are strictly isolated (same username `"jaga"` and same group name `"japan"` never collide).
- `save_setup` first-time creates `setup_complete=True`, `active=True`, `main_ledger`; re-run preserves existing balances; re-run blocks `baseCurrency` change when any main balance `!= 0.0`.
- `create_user` / `link_user` / `unlink_user`: validates identifier, enforces 1:1 `discordId` uniqueness (allows replacing existing link on same username, rejects linking a `discordId` already held by another username), calls `sync_worker.flush()` before `create_guild_user_batch`.
- `delete_user`: blocks if non-zero in main, blocks if non-zero in a group (naming group), blocks if sole remaining member of a group, flushes worker before `delete_guild_user_batch`, and cascades `$0.0` removal across groups.
- `create_group`: auto-includes `creator_username`, defaults `baseCurrency` to `main.base_currency`, rejects reserved/duplicate names and unknown members, creates UUID `ledger_id`.
- `edit_group`: blocks removing non-zero member, blocks emptying members to 0, blocks currency change when any group balance `!= 0.0`, preserves `ledger_id` on rename, updates channels with `_UNSET` vs `None` clear semantics.
- `leave_group`: blocks non-zero balance, blocks sole remaining member (pointing to `!group delete`), flushes before update.
- `delete_group`: blocks if any member non-zero (listing all non-zero members), flushes before `delete_guild_ledger` (**Review Focus #1**).
- `resolve_target_ledger`: explicit `server`/`main`, explicit group name (blocks unlinked & non-member), uniquely linked channel auto-selects for member and falls back to `main` for non-member or 2+ linked groups.
- `build_scopes_for_discord_user`: always includes `main`, appends only caller's groups sorted alphabetically.
- `validate_undo_target`: returns `None` when group was deleted or any involved user was removed.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_guild_runtime.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'payment.guild_runtime'`).

- [ ] **Step 3: Implement `src/payment/guild_runtime.py`**

Key non-obvious behaviors:
- Use `threading.RLock()` inside `GuildRuntimeManager` around cache loads/mutations.
- Inside `delete_user`, `create_user`, `leave_group`, `delete_group`, and `edit_group` (when removing members), call `self.sync_worker.flush(timeout=10.0)` before committing the Firestore write; if `flush` returns `False`, return `(False, "Timed out flushing pending balance writes; please try again.")`.
- `get_username_by_discord_id` compares `str(uid) == str(discord_id)` ignoring `None` entries.
- `resolve_target_ledger` returns exact user-facing error strings matching Spec §§7.3–7.4 (`"Your Discord account is not linked..."`, `"Group '<name>' not found."`, `"You are not a member of group '<name>'."`).

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_guild_runtime.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/payment/guild_runtime.py tests/test_guild_runtime.py
git commit -m "feat: add GuildState, LedgerScope, and GuildRuntimeManager"
```

---

### Task 5: Multi-Scope `PaymentPipeline`, `InputView` Row-4 Switcher & Sources

**Files:**
- Modify: `src/payment/payment_ui.py`
- Modify: `src/payment/sources/text.py`
- Modify: `src/payment/sources/ui.py`
- Modify: `src/payment/pipeline.py`
- Modify: `tests/test_payment_pipeline.py`

**Interfaces:**
- Consumes: Task 1 (`models`, `formatting`, `currency`, `parsing`, `router.extract_group_flag`, `utils.channel_to_text`), Task 3 (`PaymentLedger`), Task 4 (`GuildState`, `LedgerScope`, `GuildRuntimeManager`)
- Produces:
  - `src/payment/payment_ui.py`:
    - `list_to_options(record: list, owner_id: int | None = None, user_discord_map: Mapping[str, str | None] | None = None)`
    - `AmountModal(amount: str, reason: str, currency: str, *, base_currency: str = UNIFIED_CURRENCY)`
    - `SelectLedger(scopes: list[dict], active_ledger_id: str)` on `row=4` (caps dropdown at 25 options: `main` + first 24 groups)
    - `InputView(owner_id: int, record: list, pay_text="???", owe=True, paid_text="???", amount="0", service_charge=False, currency=None, reason="", *, user_discord_map=None, base_currency=UNIFIED_CURRENCY, scopes=None, ledger_id="main", ledger_name="server", is_main=True)` — `switch_ledger(scope: dict)` method swaps `SelectPplToPay` & `SelectPersonGetPaid` options, removes incompatible selections from `pay_text`/`paid_text` (resetting to `"???"` if empty), resets `currency` to `scope["baseCurrency"]` when unchanged/matching previous `base_currency`, updates embed title `Payment record [<scope> · <CUR>]`, and calls `update_description()`
    - `UndoView(owner_id: int, show_edit_btn: bool, response_content: str, *, title: str = "Payment record successfully updated!")`
  - `src/payment/sources/text.py`:
    - `TextSource(ledger: Any, *, base_currency: str | None = None)`
    - `async def acquire(self, ctx: Any, *, prev_draft: PaymentDraft | None = None, content_override: str | None = None) -> AcquireResult` — sets `ledger_id=self.ledger.ledger_id` on every `PaymentDraft`
  - `src/payment/sources/ui.py`:
    - `UISource(ledger: Any, *, input_view_cls: type = InputView, user_discord_map: Mapping[str, str | None] | None = None, scopes: list[dict] | None = None)` — passes scope metadata into `InputView` (when signature accepts those kwargs, staying compatible with minimal fake test views), returns `PaymentDraft(..., ledger_id=getattr(menu, "ledger_id", self.ledger.ledger_id))`
  - `src/payment/pipeline.py`:
    - Removes top-level `LOG_CHANNEL_ID` import
    - `prepare_drafts(self, drafts, *, author_name: str, base_currency: str = UNIFIED_CURRENCY, ledger_name: str = "server", is_main: bool = True) -> list[PreparedPayment]` — prefixes `log_content` with `f"[{ledger_name}] "` when `not is_main`, appends `f" {base_currency}"` after `${actual_amount}` when `not is_main or base_currency != "HKD"`
    - `execute_batch(self, prepared, meta, *, bot, edit_message=None, reply_to=None, wait_for_undo=True, on_edit=None, on_applied=None, on_warnings=None, undo_validator=None) -> ExecutionResult` — uses `write_guild_log` when `meta.guild_id` is set and `hasattr(self.log_store, "write_guild_log")` else `write_log`; sends audit lines to `meta.log_channel_id` (skipping cleanly when `None`); sets `UndoView` title to `Payment record successfully updated! [{'Server' if meta.is_main else meta.ledger_name} · {meta.base_currency}]`; calls `format_confirmation(applied, user_discord_map=meta.user_discord_map)`; checks `undo_validator(meta.guild_id, meta.ledger_id, involved_users)` before reversing on Undo/Edit
    - `run_pm_command(self, bot, ctx, *, prev_draft=None, receipt_starter=None, guild_state=None, default_ledger=None, available_scopes=None, runtime_manager=None) -> None` — runs `extract_group_flag`, resolves explicit `-g` target (when `guild_state` is supplied), passes `content_override` to `TextSource`, resolves post-`InputView` ledger if user switched `SelectLedger` (**Review Focus #3**), re-builds `PaymentPipeline(target_ledger, self.log_store, ...)` for execution, and wires `undo_validator=runtime_manager.validate_undo_target` when `runtime_manager` is supplied.

- [ ] **Step 1: Write failing tests in `tests/test_payment_pipeline.py`**

Update existing `BatchMetadata` constructions in `tests/test_payment_pipeline.py` to pass `log_channel_id=LOG_CHANNEL_ID` (keeping existing expectations intact), and add new tests:
- `test_input_view_switch_ledger_prunes_non_members_and_updates_currency`: select `pay_text="jaga,tom"`, `paid_text="larry"` on `main` (`HKD`), call `view.switch_ledger(japan_scope)` (`["jaga", "larry"]`, `JPY`) → `pay_text == "jaga"` (`tom` pruned), `paid_text == "larry"`, `currency == "JPY"`, `embed_text.title` contains `japan · JPY`; switching when `paid_text == "tom"` resets `paid_text == "???"` and disables `enter_btn` (**Review Focus #3**).
- `test_run_pm_command_routes_group_flag_and_group_log_channel`: `!pm -g japan larry owe jaga 500 ramen` mutates `japan` ledger (leaving `main` untouched), posts `[japan] ... $500 JPY (ramen)` to `japan.log_channel_id`, writes `write_guild_log` with `ledger_id=japan.ledger_id`, `ledger_name="japan"`, `currency="JPY"`.
- `test_ui_switch_mid_flow_executes_against_selected_group`: fake `InputView` switches `menu.ledger_id` to `japan.ledger_id` → `run_pm_command` routes balance mutation, confirmation title, and audit log to `japan`, and payback-edit reopens `InputView` with `prev_draft.ledger_id == japan.ledger_id`.
- `test_undo_guard_blocks_reversal_when_group_or_user_deleted`: when `undo_validator` returns `None`, balances stay unchanged and confirmation message gets reply containing `"Cannot undo: the group or one of the users no longer exists."`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_payment_pipeline.py -v`
Expected: FAIL (missing `SelectLedger`, `switch_ledger`, `undo_validator`, `log_channel_id` routing).

- [ ] **Step 3: Implement updates in `src/payment/payment_ui.py`, `src/payment/sources/text.py`, `src/payment/sources/ui.py`, and `src/payment/pipeline.py`**

Be sure `InputView.switch_ledger` handles `self.ppl_to_pay_menu` / `self.person_get_paid_menu` option replacement cleanly (`options`, `max_values = len(options)`), handles `> 24` groups in `SelectLedger` (first 24 + `"server"` with footer note), and keeps `AmountModal` placeholder synced to `self.base_currency`. In `PaymentPipeline.prepare_drafts`, inspect `self.exchange_fn` signature (or delegate to `process_amount(..., base_currency=base_currency)`) so 2-arg fakes work seamlessly. In `_watch_undo_view`, collect deduplicated usernames across `applied` before calling `undo_validator`, and check `undo_validator` before touching any balance.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_payment_pipeline.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/payment/payment_ui.py src/payment/sources/text.py src/payment/sources/ui.py src/payment/pipeline.py tests/test_payment_pipeline.py
git commit -m "feat: add multi-scope PaymentPipeline, InputView ledger switcher, and undo guards"
```

---

### Task 6: Server Onboarding UI (`src/payment/setup_ui.py`) & Group Management UI (`src/payment/group_ui.py`)

**Files:**
- Create: `src/payment/setup_ui.py`
- Create: `src/payment/group_ui.py`
- Create: `tests/test_setup_and_group_ui.py`

**Interfaces:**
- Consumes: Task 1 (`constants.SUPPORTED_CURRENCY`, `constants.UNIFIED_CURRENCY`, `utils.channel_to_text`, `utils.sanitize_bot_username`), Task 4 (`GuildRuntimeManager`, `GuildState`, `_UNSET`), `firebase_manager.write_guild_log` (via passed `firebase_mgr`)
- Produces (`src/payment/setup_ui.py`):
  - `parse_setup_shorthand(content: str, guild: Any) -> tuple[int, int, str | None] | str | None` — returns `None` if no args (triggers `SetupView`), error `str` if invalid, or `(payment_ch_id, log_ch_id, currency_or_none)`
  - `BaseCurrencyModal(current_currency: str, *, locked: bool = False)`
  - `SetupView(owner_id: int, runtime_manager: GuildRuntimeManager, firebase_mgr: Any, guild_state: GuildState, *, guild: Any)` — Row 0 `ChannelSelect` (payment, required), Row 1 `ChannelSelect` (log, optional), Row 2 `UserSelect` (`min_values=0`, `max_values=25`, quick-add), Row 3 buttons (`Base Currency`, `Same as Payment Ch`, `Save`, `Cancel`)
  - `async def handle_setup_command(ctx: Any, runtime_manager: GuildRuntimeManager, firebase_mgr: Any) -> None` — runs shorthand or `SetupView`, logs under `ledger_id="main"`
- Produces (`src/payment/group_ui.py`):
  - `GroupMetaModal(name: str = "", currency: str = UNIFIED_CURRENCY, *, currency_locked: bool = False, title: str = "Group details")`
  - `GroupCreateView(owner_id: int, creator_username: str, guild_state: GuildState, runtime_manager: GuildRuntimeManager, *, existing_users: list[str])` — Row 0 member `Select` (only when `len(existing_users) <= 25`), Row 1 optional payment `ChannelSelect`, Row 2 optional log `ChannelSelect`, Row 3 buttons (`Name & Currency`, `Clear Channels`, `Create`, `Cancel`)
  - `GroupEditView(owner_id: int, group: PaymentLedger, guild_state: GuildState, runtime_manager: GuildRuntimeManager)` — Row 0 member `Select` pre-selected (only when `len(guild_state.users) <= 25`), Row 1 optional payment `ChannelSelect`, Row 2 optional log `ChannelSelect`, Row 3 buttons (`Rename / Currency`, `Clear Channels`, `Save`, `Cancel`)
  - `async def handle_groups_command(ctx: Any, runtime_manager: GuildRuntimeManager, firebase_mgr: Any) -> None` — lists caller's groups (name, `baseCurrency`, member count, linked channels, caller's balance); logs under `ledger_id="main"`
  - `async def handle_group_command(bot: Any, ctx: Any, runtime_manager: GuildRuntimeManager, firebase_mgr: Any) -> None` — dispatches `list`, `create`, `info`, `edit`, `add`, `remove`, `rename`, `currency`, `channel`, `leave`/`quit`, `delete`; requires linked caller; logs every resolved group-scoped action under `ledger_id=group.ledger_id` & `ledger_name=group.name` (**Review Focus #2**), NEVER under `ledger_id="main"`.

- [ ] **Step 1: Write failing tests in `tests/test_setup_and_group_ui.py`**

Test:
- `parse_setup_shorthand`: bare `!setup` → `None`, `!setup <#111> <#222> -JPY` → `(111, 222, "JPY")`, `!setup 111` → `(111, 111, None)`, invalid currency → error string.
- `handle_setup_command` shorthand first-time & reconfigure (currency locked when non-zero balance exists) and quick-add username sanitization on `SetupView`.
- `handle_groups_command` blocks unlinked callers and lists only groups containing the caller with caller's balance and channel links.
- `handle_group_command` text subcommands: `create japan jaga,larry -JPY` auto-includes creator, `info`, `add`, `remove` (blocks non-zero), `rename` (preserves `ledger_id`), `currency` (blocks non-zero), `channel <name> payment <#ch|clear>`, `channel <name> log <#ch|clear>`, `leave` (blocks non-zero & last member), `delete` (blocks non-zero, deletes when all zero).
- Non-member calling `info`/`edit`/`add`/`remove`/`rename`/`currency`/`channel`/`leave`/`delete` receives `"You are not a member of group 'japan'."` and writes zero mutations.
- **Review Focus #2:** every resolved group-scoped `read`/`manage` log written by `handle_group_command` has `ledger_id == group.ledger_id` (not `"main"`), including `delete` (snapshot `ledger_name == "japan"`).
- `GroupCreateView` / `GroupEditView` omit the member `Select` cleanly when a server has 26 users and display guidance pointing to `!group create` / `!group add` / `!group remove`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_setup_and_group_ui.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'payment.setup_ui'`).

- [ ] **Step 3: Implement `src/payment/setup_ui.py` and `src/payment/group_ui.py`**

Ensure `SetupView` quick-add skips Discord user IDs already linked in `guild_state.users` and sanitizes new names against both existing guild usernames and names already allocated in the same batch. In `group_ui.py`, write audit notices for `create`/`edit`/`leave`/`delete` to the effective log channel (`group.log_channel_id or main.log_channel_id`), fault-isolated so Discord channel failures never roll back completed Firestore mutations. Keep `GroupMetaModal` inputs crisp (`name` required, `currency` optional defaulting to `main.base_currency`).

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_setup_and_group_ui.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/payment/setup_ui.py src/payment/group_ui.py tests/test_setup_and_group_ui.py
git commit -m "feat: add interactive !setup onboarding and !group management UIs"
```

---

### Task 7: Multi-Guild Web Receipt Sessions (`session_store.py`, `session_service.py`, `backend.py`, `frontend/`)

**Files:**
- Modify: `src/session_store.py`
- Modify: `src/session_service.py`
- Modify: `src/backend.py`
- Modify: `frontend/math.js`
- Modify: `frontend/index.html`
- Modify: `frontend/app.js`
- Modify: `frontend/styles.css`
- Modify: `tests/test_session_store.py`
- Modify: `tests/test_backend_sessions.py`
- Modify: `tests/test_frontend_math.mjs`

**Interfaces:**
- Consumes: Task 1 (`currency.exchange_currency(..., to_cur=...)`, `models.BatchMetadata`), Task 4 (`GuildRuntimeManager`, `GuildState`, `LedgerScope`), Task 5 (`PaymentPipeline`)
- Produces:
  - `src/session_store.py`: `create_session(..., guild_id: str | None = None, default_ledger_id: str | None = None, scopes: list[dict] | None = None)` — writes optional `guildId`, `defaultLedgerId`, `scopes` when supplied
  - `src/session_service.py`:
    - `create_receipt_session(..., guild_id: str | None = None, default_ledger_id: str | None = None, scopes: list[dict] | None = None) -> dict`
    - `process_receipt_session(..., fallback_currency: str | None = None) -> None` — resolves fallback currency from `fallback_currency` or default scope's `baseCurrency` in `store.get_session(session_id)` (or `UNIFIED_CURRENCY` for legacy docs)
    - `submit_session(body, bot, store, event_bus, *, payment_ops=None, payment_pipeline=None, runtime_manager=None) -> dict` — when `runtime_manager` is provided: validates `ledgerId` is in `session_doc["scopes"]` (`400`), resolves live `guild_state` & `ledger` (`400` if unregistered/deleted), checks `if not guild_state.active:` raising `SessionConflictError("This server's bot is currently paused. Re-enable it with !switch before submitting.")` (`409` + claim revert, **Review Focus #4**), verifies uploader (if mapped and non-main) is still in `ledger.users` (`400`), runs `compute_split(..., valid_users=list(ledger.users), unified_currency=ledger.base_currency)`, converts FX via `exchange_currency(preliminary.currency, 1.0, to_cur=ledger.base_currency)`, executes `PaymentPipeline(ledger, runtime_manager._get_repo(), task_tracker=track_background_task).execute_batch(..., undo_validator=runtime_manager.validate_undo_target)` with `BatchMetadata` carrying guild/ledger/channel/user-map fields, and writes `ledgerId`, `ledgerName`, `baseCurrency` into `submittedResult`. When `runtime_manager is None`, preserve legacy `payment_pipeline`/`payment_ops` path passing `log_channel_id=LOG_CHANNEL_ID` and `channel_id=PAYMENT_CHANNEL_ID` fallback so existing `test_backend_sessions.py` tests keep passing!
  - `src/backend.py`: `configure_app(..., runtime_manager=None)`, `start_fastapi(..., runtime_manager=None)`; `lifespan` stops `app.state.runtime_manager.stop_worker()` (and legacy `app.state.ledger.stop_worker()` if set); `submit_session_endpoint` forwards `runtime_manager`.
  - `frontend/math.js`: export `applyScopeChange({ scope, currentPayer, items }) -> { ledgerId, users, unifiedCurrency, payer, items }` (keeps `scope.defaultPayer` or `""` when `currentPayer` not in `scope.users`; prunes non-members from every item's `owners`).
  - `frontend/index.html`, `frontend/app.js`, `frontend/styles.css`: add `#scope-field` with `<select id="scope-select">` inside `.meta-card` (hidden when `scopes.length <= 1`), dynamic `state.unifiedCurrency` replacing hard-coded `HKD` copy across editor/FX note/footer/submitted view, `"ledgerId": state.ledgerId` in `/api/submit` body, and `Group: <ledgerName>` chip in submitted view when `ledgerId !== "main"`.

- [ ] **Step 1: Write failing tests in `tests/test_session_store.py`, `tests/test_backend_sessions.py`, and `tests/test_frontend_math.mjs`**

- `tests/test_session_store.py`: test `create_session` persists `guildId`, `defaultLedgerId`, and `scopes`.
- `tests/test_backend_sessions.py`: add tests verifying:
  - `process_receipt_session` falls back to default scope's `baseCurrency` (`"JPY"`) when LLM omits currency.
  - `POST /api/submit` with `runtime_manager`:
    - Tampered `ledgerId` not in `session["scopes"]` → HTTP `400`, session reverted to `READY`.
    - Deleted group ledger → HTTP `400`, session reverted to `READY`.
    - Uploader removed from custom group mid-session → HTTP `400`, session reverted to `READY`.
    - Paused guild (`guild_state.active == False`) → HTTP `409`, session reverted to `READY` so retrying after resume succeeds (**Review Focus #4**).
    - Valid group submission converts `HKD` receipt into `japan`'s `JPY` base currency, updates `japan` ledger only, posts `[japan] ...` audit line to `japan.log_channel_id`, writes `write_guild_log` with `ledger_id`, `ledger_name`, `currency`, `source_message_id`, and returns `submittedResult` containing `ledgerId`, `ledgerName`, and `baseCurrency == "JPY"`.
- `tests/test_frontend_math.mjs`: add tests for `applyScopeChange` verifying payer reset/fallback to `defaultPayer`, owner pruning across items, and `unifiedCurrency` update (**Review Focus #3**).

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_session_store.py tests/test_backend_sessions.py -v && node --test tests/test_frontend_math.mjs`
Expected: FAIL (`applyScopeChange` not exported, unexpected `runtime_manager` / `scopes` kwargs).

- [ ] **Step 3: Implement backend and frontend changes**

Keep `session_store.py`, `session_service.py`, and `backend.py` free of top-level `firebase_manager` and `payment.payment_logic` imports. In `frontend/app.js`, wire `#scope-select` `change` handler through `applyScopeChange`, re-render payer pills, item rows (`renderAllItems()`), `updateFxNote()`, and `recomputeAndRenderSummary()`. Match `.select-input` styling in `frontend/styles.css` for `#scope-field` / `#scope-select`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_session_store.py tests/test_backend_sessions.py -v && node --test tests/test_frontend_math.mjs`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/session_store.py src/session_service.py src/backend.py frontend/math.js frontend/index.html frontend/app.js frontend/styles.css tests/test_session_store.py tests/test_backend_sessions.py tests/test_frontend_math.mjs
git commit -m "feat: add multi-guild group scopes and dynamic base currency to receipt splitter"
```

---

### Task 8: Guild-Aware Command Layer, `src/main.py` Wiring & Remove `USER_MAPPING`

**Files:**
- Modify: `src/constants.py` (delete `USER_MAPPING`)
- Modify: `src/payment/payment_logic.py`
- Modify: `src/main.py`
- Modify: `tests/test_discord_image_trigger.py`
- Create: `tests/test_main_commands.py`

**Interfaces:**
- Consumes: Task 1–7 (`constants`, `utils`, `firebase_manager`, `GuildRuntimeManager`, `PaymentPipeline`, `setup_ui`, `group_ui`, `session_service`)
- Produces (`src/payment/payment_logic.py`):
  - `init_payment_runtime() -> GuildRuntimeManager` (creates `GuildRuntimeManager(get_firebase_manager())` and calls `start_worker()`)
  - `get_runtime_manager() -> GuildRuntimeManager` (raises `RuntimeError` if unset)
  - `set_runtime_manager(manager: GuildRuntimeManager | None) -> None`
  - `show_payment_record(guild_state: GuildState, channel_id: int, author_id: int, *, explicit_target: str | None = None) -> tuple[str, str | None, str | None]` — returns `(text, ledger_id, ledger_name)`
  - `refetch_payment_record(runtime_manager: GuildRuntimeManager, guild_id: int | str, ledger_id: str) -> None`
  - `show_logs(runtime_manager: GuildRuntimeManager, guild_state: GuildState, channel_id: int, author_id: int, tokens: list[str]) -> tuple[str, str | None, str | None]` — parses optional `-g <target>`, `[command_type]`, `[number]` (`1..49`), queries `get_guild_logs`, formats currency when present, returns `(text, ledger_id, ledger_name)`
  - `list_users(guild_state: GuildState) -> str`
  - `create_user(bot, ctx, runtime_manager: GuildRuntimeManager) -> str`
  - `delete_user(bot, ctx, runtime_manager: GuildRuntimeManager) -> str`
  - `link_user(bot, ctx, runtime_manager: GuildRuntimeManager) -> str`
  - `unlink_user(bot, ctx, runtime_manager: GuildRuntimeManager) -> str`
  - `start_receipt_image_flow(ctx, attachment, title_hint, *, guild_state: GuildState, default_ledger: PaymentLedger, users: list[str] | None = None) -> None` — builds `scopes` via `guild_state.build_scopes_for_discord_user(ctx.author.id)`, passes `guild_id`, `default_ledger_id`, `scopes` to `create_receipt_session`, passes `fallback_currency=default_ledger.base_currency` to `process_receipt_session`, mentions group name in reply when `not default_ledger.is_main`
  - `payment_system(bot, ctx, runtime_manager: GuildRuntimeManager | None = None, prev_input: PaymentDraft | None = None) -> None`
- Produces (`src/main.py`):
  - `command_wrapper(require_guild=True, require_setup=True, require_admin=False, bot_active=True, in_main_payment_channel=False, in_any_payment_channel=False, command_type=None, log_to_guild=True)` — handles DM rejection, unregistered guild prompt (`!setup`), admin check (`manage_guild` or `administrator` or `BOT_OWNER_ID`), per-server `guild_state.active`, channel gating, and skips writing a duplicate `"main"` log when `log_to_guild=False` (used by `!list`, `!history`, `!groups`, `!group`, `!pm` which write under their exact resolved `ledgerId`).
  - `notify_error(ctx, error)` uses `BOT_OWNER_ID` env var, falling back to cached `(await bot.application_info()).owner.id`, swallowing DM errors gracefully.
  - Commands: `!setup` (`!config`), `!switch`, `!status`, `!info` (Embed via `BOT_INFO_SECTIONS`), `!list` (`!l`, `!L`), `!history`, `!currencies` (DM-ok), `!users`, `!create`, `!delete`, `!link`, `!unlink`, `!groups`, `!group` (`!g`), `!pm`, `!encrypt` (`!enc`, DM-ok), `!decrypt` (`!dec`, DM-ok), `!emoji` (DM-ok), `!log` (DM-ok).
  - `start_background_tasks(bot, *, runtime_manager=None)` forwards `runtime_manager` to `start_fastapi`.
  - `start_bot()` calls `runtime_manager = init_payment_runtime()` before `bot.run(BOT_KEY)` and `runtime_manager.stop_worker()` in `finally`.

- [ ] **Step 1: Write failing tests in `tests/test_discord_image_trigger.py` and `tests/test_main_commands.py`**

- Update `tests/test_discord_image_trigger.py` to remove `USER_MAPPING`/`LOG_CHANNEL_ID`/`PAYMENT_CHANNEL_ID` imports from `constants`, wire a `GuildRuntimeManager` fake with local test IDs, assert `start_receipt_image_flow` passes `guild_id`, `default_ledger_id`, `scopes`, and `fallback_currency`, assert `!pm -g japan Ichiran` + image pre-picks `japan`, and assert clean subprocess import of `payment.payment_logic` and `main` with `PAYMENT_CHANNEL_ID`, `LOG_CHANNEL_ID`, `BOT_OWNER_ID` unset and `assert not hasattr(constants, 'USER_MAPPING')` (**Review Focus #5**).
- Create `tests/test_main_commands.py` testing:
  - Unregistered guild replies directing admin to `!setup` on `!pm`, `!list`, `!history`, `!create`, `!delete`, `!link`, `!unlink`, `!users`, `!groups`, `!group`, `!switch`.
  - DM calls reject server commands with `"This command can only be used inside a Discord server."`, while `!info`, `!currencies`, `!encrypt`, `!decrypt` still work.
  - Non-admin cannot run `!setup` or `!switch`; admin (or `BOT_OWNER_ID`) can run both.
  - Trusted-friends: regular member in main payment channel can run `!create`, `!link` (overwrite), `!unlink`, and `!delete`.
  - `!list -g japan` and `!history -g japan` log once under `ledger_id=japan.ledger_id` and zero times under `ledger_id="main"` (**Review Focus #2**); `!list` auto-defaulting in a uniquely linked channel appends the `-# Showing group 'japan' (linked here)` footer.
  - `!info` sends a Discord `Embed` with description `<= 4096` chars.
  - `notify_error` falls back to `application_info().owner.id` when `BOT_OWNER_ID` is `None` and survives DM failure.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_discord_image_trigger.py tests/test_main_commands.py -v`
Expected: FAIL (`USER_MAPPING` still present, missing `GuildRuntimeManager` wiring and new commands).

- [ ] **Step 3: Delete `USER_MAPPING` from `src/constants.py` and implement `src/payment/payment_logic.py` and `src/main.py`**

Keep `payment_logic.py` clean of `amt_parser`/`is_valid_amount` imports (preserving the existing AST guard test). In `src/main.py`, keep `start_background_tasks` idempotent on reconnect. Parse `@user` mentions or raw numeric Discord IDs cleanly inside `link_user` and `create_user`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_discord_image_trigger.py tests/test_main_commands.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/constants.py src/payment/payment_logic.py src/main.py tests/test_discord_image_trigger.py tests/test_main_commands.py
git commit -m "feat: wire multi-server commands, group routing, and GuildRuntimeManager into bot"
```

---

### Task 9: Non-Destructive Firestore Migration Script & Documentation

**Files:**
- Create: `scripts/migrate_firestore.py`
- Modify: `docs/database_structure.txt`
- Modify: `README.md`
- Create: `tests/test_migrate_firestore.py`

**Interfaces:**
- Consumes: Task 2 Firestore schema (`guilds/{guildId}`, `users/{username}`, `ledgers/main`, `logs/{logId}`), `constants.FIREBASE_KEY`, `constants.FIREBASE_KEY_PATH`, `constants.SUPPORTED_CURRENCY`, `constants.TIMEZONE`
- Produces (`scripts/migrate_firestore.py`):
  - `LEGACY_USER_MAPPING: dict[str, str]` — exact snapshot of the 10 original mappings (embedded here so Task 9 does not depend on `constants.USER_MAPPING` deleted in Task 8):
    `{"jaga": "635760265975169044", "larry": "641546398764105759", "741": "688994217745580067", "sdr": "616617935204777985", "tom": "707067744851329077", "hjl": "410441332012613634", "ryan": "619092133936365570", "6uo": "597352233490841601", "inevitable": "695475297675640882", "andes": "621959791698247680"}`
  - `migrate_legacy_firestore(db, *, guild_id: str, payment_channel_id: int, log_channel_id: int, base_currency: str = "HKD", user_mapping: Mapping[str, str] | None = None, apply: bool = False, force: bool = False, now: datetime | None = None) -> dict` — reads top-level `users` and `logs`; if `apply=False` performs **zero writes** and returns summary dict (`users_count`, `links_matched`, `balances_total`, `logs_count`, `applied=False`); if `apply=True`, refuses when `guilds/{guildId}` already exists and `not force`, writes `guilds/{guildId}` (`active=True`, `setupComplete=True`), `users/{username}` (`discordId` from `user_mapping` or `LEGACY_USER_MAPPING`), `ledgers/main` (`balances` map), and copies each legacy log preserving its original `logId` with added `ledgerId="main"`, `ledgerName="server"`, `channelId`, and `currency` (on payment logs when absent); NEVER deletes top-level `users` or `logs`
  - `main(argv: list[str] | None = None) -> int` CLI flags: `--guild-id` (required), `--payment-channel-id` (required), `--log-channel-id` (required), `--base-currency` (default `"HKD"`), `--user-mapping` (optional JSON file path override), `--apply` (default dry-run), `--force`.

- [ ] **Step 1: Write failing tests in `tests/test_migrate_firestore.py`**

Using an in-memory fake DB seeded with top-level `users` (`jaga: 50`, `larry: -50`, `guest: 0`) and `logs` (`log-1` payment, `log-2` manage), test:
- Default (`apply=False` / `--dry-run`) performs zero writes and returns accurate summary counts and `balances_total == 0.0`.
- `apply=True` writes `guilds/g1`, `users/{jaga,larry,guest}` (linking `jaga` and `larry` from `LEGACY_USER_MAPPING`, leaving `guest` with `discordId=None`), `ledgers/main` with exact balances, and `logs/log-1` + `logs/log-2` with preserved IDs, `ledgerId="main"`, `ledgerName="server"`, `channelId`, and `currency="HKD"` on `log-1`.
- Re-running with `apply=True` and `force=False` raises/refuses cleanly without overwriting.
- Re-running with `apply=True` and `force=True` is idempotent (still exactly 2 docs in `guilds/g1/logs`, original IDs preserved).
- Top-level `users` and `logs` remain completely untouched.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_migrate_firestore.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'scripts.migrate_firestore'` or file missing).

- [ ] **Step 3: Implement `scripts/migrate_firestore.py` and update `docs/database_structure.txt` & `README.md`**

- Implement `scripts/migrate_firestore.py` lazily initializing Firebase only inside `main()` when invoked as a CLI (importing the module for unit tests must touch zero files/credentials). Lowercase usernames from legacy `users` keys when building `users/{username}` and `balances`, warning if any legacy name fails `IDENTIFIER_RE` or if the sum of balances is non-zero.
- Update `docs/database_structure.txt` with the full guild-scoped schema from Spec §6.1 (correcting `bots` → `bot`).
- Update `README.md` with `!setup`/`!config`, user linking commands, `!groups`/`!group` commands, `-g <group>` receipt image syntax, updated env vars (`BOT_OWNER_ID`; `PAYMENT_CHANNEL_ID`/`LOG_CHANNEL_ID` no longer required), `firestore.indexes.json` deployment note, and `scripts/migrate_firestore.py` cutover steps.

- [ ] **Step 4: Run migration tests and full regression suite**

Run: `uv run pytest -q && node --test tests/test_frontend_math.mjs`
Expected: ALL Python tests and ALL Node.js tests PASS (baseline was 146 pytest + 9 node tests; new count strictly higher with 0 failures).

- [ ] **Step 5: Commit**

```bash
git add scripts/migrate_firestore.py docs/database_structure.txt README.md tests/test_migrate_firestore.py
git commit -m "feat: add non-destructive Firestore migration script and update docs"
```
