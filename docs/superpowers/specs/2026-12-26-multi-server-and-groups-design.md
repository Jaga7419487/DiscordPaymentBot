# Multi-Server Support & Custom Groups — Design Spec

**Date:** 2026-12-26
**Status:** Draft (Pending User Approval)
**Builds on:** [2026-12-26-payment-refactor-design.md](2026-12-26-payment-refactor-design.md) (unified `PaymentPipeline`, lazy `FirebaseManager`, `PaymentLedger`)

---

## 1. Intent & Why

Today `DiscordPaymentBot` is hard-coded for a single personal Discord server:

- `PAYMENT_CHANNEL_ID` and `LOG_CHANNEL_ID` are single required global integers loaded from environment variables in `src/constants.py` (crashing at import if omitted).
- `USER_MAPPING` is a hard-coded 10-user dictionary in `src/constants.py` used for mentions (`src/payment/formatting.py`), `!list` highlighting and `InputView` dropdown ordering (`src/utils.py`, `src/payment/payment_ui.py`), receipt default payer (`src/payment/payment_logic.py`), and error DMs (`src/main.py:notify_error`).
- `BotState` (`!switch`) is a single global boolean shared across the entire bot process.
- `UNIFIED_CURRENCY = "HKD"` is a global constant assumed across currency conversion, `!pm` parsing, `PaymentPipeline`, `session_service.py`, and `frontend/`.
- `PaymentLedger` and `PaymentPipeline` are process-wide singletons backed by a single balance sheet and a dedicated background worker thread.
- Firestore stores `users` and `logs` as flat top-level collections with no guild or group boundary.

Two user goals drive this design:

1. **Multi-server isolation & self-service onboarding:** Any Discord server can invite the bot, register its own payment channel, log channel (which can be the same channel), base currency, and bot users with optional 1:1 Discord account links (for mentions, `!list` highlighting, default payer, and group identity), backed by a refactored per-server Firestore schema.
2. **Custom groups inside a server:** A subset of server members (e.g., 4 of 8 friends going on a trip) can create an isolated group ledger with its own independent balance sheet, its own base currency (defaulting to the server's base currency), and optional extra payment/log channel linkage. Members can view and add both server and group records, list their groups and group members, edit/leave/delete groups with strict `$0` balance safeguards, and pre-pick or switch the group on receipt image uploads (`!pm` + image -> web receipt splitter) so only that group's members are selectable.

Because custom groups sit directly on top of the per-server Firestore layout, both features are designed together so Firestore is refactored once.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- **Isolate all server data under `guilds/{guildId}`** in Firestore using **Uniform Ledgers** (`ledgers/main` for the server's main ledger and `ledgers/{groupId}` for each custom group).
- **Remove hard-coded `USER_MAPPING` from runtime** and stop requiring `PAYMENT_CHANNEL_ID`/`LOG_CHANNEL_ID` at startup; route unexpected error DMs to an optional `BOT_OWNER_ID` env var (falling back to `(await bot.application_info()).owner.id`).
- **Provide self-service server onboarding (`!setup` / `!config`)** via an interactive Discord menu (plus text shorthand) and gate server-scoped commands until setup completes.
- **Support short lowercase bot usernames with optional 1:1 linked Discord accounts** (`!create`, `!delete`, `!link`, `!unlink`, `!users`), keeping guest/non-Discord friends supported.
- **Support the full custom group lifecycle** (`!groups` / `!group list`, `!group create`, `!group info`, `!group edit`, `!group leave` / `!group quit`, `!group delete`, plus text-subcommand fallbacks for fast use and >25-user servers) with member-gated, flat permissions, per-group base currency, and optional per-group payment/log channel linkage.
- **Support `-g <group>` targeting** across `!pm` (single-line, multi-line, Discord UI with a Row-4 group selector, and image receipt upload), `!list` / `!l`, and `!history`.
- **Update the web receipt splitter** (`sessions`, `src/session_store.py`, `src/session_service.py`, `src/backend.py`, `frontend/`) to carry authorized scopes, pre-select and switch groups in the UI, filter selectable members dynamically, update the target base currency and FX preview dynamically, and validate the chosen scope against live guild state on `POST /api/submit`.
- **Provide a non-destructive, idempotent migration script** (`scripts/migrate_firestore.py`, defaulting to `--dry-run`, with `--apply` to write) and `firestore.indexes.json` for `guilds/{guildId}/logs`.

### Non-Goals
- Migrating personal bookkeeping (`!log` / `bookkeeping` collection) or global bot startup logs (`bot` collection) into per-guild subcollections.
- Supporting payment, group, user-management, or history commands inside Discord DMs (DMs have no server context; `!info`, `!currencies`, `!encrypt`/`!enc`, `!decrypt`/`!dec`, `!log`, and `!emoji` continue working in DMs).
- Cross-server groups, cross-ledger balance merging or settlement transfers, or Discord OAuth login on the web receipt splitter.
- Rewriting `src/main.py` commands into `discord.ext.commands.Cog` classes or replacing `eval(amt_parser(...))`.

### Anti-Goals
- Never reintroduce import-time Firestore I/O, disk writes, env-var crashes, or background thread startup (preserve all lazy-init guarantees from the 2026-12-26 payment refactor).
- Never spawn a background Firestore sync thread per guild or per group (use **one** shared `SyncWorker` thread across the entire process).
- Never insert an `await` between individual `PaymentLedger.apply_transfer(...)` calls within a single batch or undo, and never block Discord's `asyncio` event loop on Firestore I/O or Open Exchange Rates HTTP requests.
- Never leak balances, users, groups, or logs across servers, or expose a custom group's records/members to non-members via Discord commands, `!history` queries on the main ledger, or tampered `POST /api/submit` payloads. *(When a group does not link its own `logChannelId`, audit lines fall back to `main.logChannelId` as chosen; servers needing channel-level privacy should link a private group log/payment channel.)*
- Never allow deleting a user, removing/leaving a group member, or deleting a group when any relevant balance is non-zero; never allow changing a ledger's `baseCurrency` while any balance in that ledger is non-zero.
- Never delete legacy top-level `users` or `logs` automatically during migration.

---

## 3. Constraints

- **Runtime & deployment:** Python `>=3.11.11`, managed by `uv`, `discord.py ~= 2.3.2`, FastAPI/Uvicorn sharing one `asyncio` event loop on Koyeb (`Procfile: web: python src/main.py`).
- **Discord API limits:**
  - Plain text messages are capped at **2000 characters** (`!info` will render as a Discord Embed, which allows a 4096-character description).
  - `discord.ui.View` allows at most **5 ActionRows** (rows `0..4`); each `Select`, `ChannelSelect`, or `UserSelect` occupies a full row.
  - `discord.ui.Select` allows at most **25 options** (graceful text-command fallbacks handle servers with >25 users or users in >24 custom groups).
- **Firestore constraints:**
  - Deleting a Firestore document does **not** delete nested subcollections. Storing ledger balances as a map inside `ledgers/{ledgerId}` avoids nested subcollections, enabling 1-read ledger loads and atomic 1-write group deletes.
  - Firestore dot-notation field updates (`balances.<username>`) treat `.` as a path separator and `/` is disallowed in document IDs. Restricting bot usernames and group names to `^[a-z0-9_-]{1,32}$` eliminates Firestore path collisions as well as `!pm` comma/space parsing collisions.
  - Composite indexes are required on collection group `logs` (`queryScope: "COLLECTION"`) for `(ledgerId ASC, type ASC, timestamp DESC)` and `(ledgerId ASC, timestamp DESC)`.
- **Open Exchange Rates:** `latest.json` returns USD-based rates, so `rates[to_cur] / rates[from_cur]` converts cleanly between any two `SUPPORTED_CURRENCY` codes (not only into `HKD`), provided both rates are present and strictly positive.
- **Backward compatibility for existing tests:** Keep `PaymentPipeline.from_payment_ops` and legacy `payment_ops` / `payment_pipeline` injection support in `src/backend.py` and `src/session_service.py` so existing unit tests can keep exercising pipeline semantics cleanly (updating tests only where global constants/schemas change).

---

## 4. Approaches Considered

| Approach | Summary | Trade-offs |
|---|---|---|
| 1. Per-server subcollections, split storage | `guilds/{guildId}/users/{name}` holds `discordId` + main balance; `guilds/{guildId}/groups/{groupId}` holds `balances: {name: amount}` map. | **Pros:** Closest to old `users/{name}` doc model; 1-doc `!create`. **Cons:** `PaymentLedger` and sync worker must support two completely different storage layouts (per-user docs vs. map fields). |
| **2. Per-server subcollections, uniform ledgers *(Chosen)*** | `guilds/{guildId}/users/{name}` holds identity only (`discordId`); `guilds/{guildId}/ledgers/{ledgerId}` stores **both** `ledgers/main` and every custom group identically with a `balances` map. One lazy `GuildRuntimeManager` + one shared `SyncWorker` thread across all guilds. | **Pros:** Zero branching between server and group across balance math, currency conversion, channel gating, and `PaymentPipeline`; 1 Firestore read per ledger; clean server isolation; single background thread regardless of server count. **Cons:** `!create`/`!delete` writes `users/{name}` and `ledgers/main` (plus `$0` group cleanups) in an atomic Firestore batch; usernames must avoid `.`/`/`/`,`/whitespace. |
| 3. Flat top-level collections with `guildId`/`groupId` filters | Keep top-level `users`, `logs`, `sessions`, plus top-level `groups`, filtering by `guildId` everywhere. | **Pros:** Appears closer to existing collection paths. **Cons:** `users/{name}` doc IDs collide across servers (so migration is still required); any missing `guildId` filter risks cross-server data leaks; requires broader composite indexes. |

**Decision:** The user selected **Approach 2**.

---

## 5. Glossary

Use these terms consistently across code, docs, and tests:

- **`Bot User`**: A short lowercase identifier (`^[a-z0-9_-]{1,32}$`) registered in a server (`guilds/{guildId}/users/{username}`), optionally linked 1:1 to a Discord user ID in that server.
- **`Main Ledger`**: The server's primary balance sheet stored at `guilds/{guildId}/ledgers/main` (`isMain: true`, display/target name `"server"`).
- **`Custom Group`**: A server-scoped subset ledger stored at `guilds/{guildId}/ledgers/{groupId}` (`isMain: false`, immutable UUID `groupId`, mutable unique lowercase `name`, independent `baseCurrency`, optional `paymentChannelId` and `logChannelId`).
- **`PaymentLedger`**: Stateful in-memory ledger representing one `Main Ledger` or `Custom Group`, owning its metadata (`guild_id`, `ledger_id`, `name`, `is_main`, `base_currency`, `payment_channel_id`, `log_channel_id`), its `balances` map, transfer math, and enqueueing persistence tasks to the shared `SyncWorker`.
- **`GuildState`**: In-memory runtime snapshot for one Discord server, holding `guild_id`, `active`, `setup_complete`, `users: dict[str, str | None]` (`username -> discordId`), `main_ledger: PaymentLedger`, and `groups: dict[str, PaymentLedger]` (keyed by `ledger_id`).
- **`LedgerScope`**: Lightweight runtime bundle passed to `PaymentPipeline` carrying the target `PaymentLedger`, resolved `log_channel_id`, guild `user_discord_map`, and channel classification metadata (`main_payment_channel_id`, `group_payment_channel_ids`).
- **`SyncWorker`**: Single process-wide FIFO background worker thread (`daemon=False`) persisting queued balance updates to Firestore across all guilds and ledgers, with a `flush()` barrier for structural mutations.
- **`GuildRuntimeManager`**: Lazy, thread-safe coordinator caching `GuildState` instances per `guild_id`, owning the shared `SyncWorker`, resolving target ledgers/channels, and coordinating atomic user/group/setup mutations.
- **`Receipt Scope`**: A serialized entry in `sessions/{sessionId}.scopes` describing one ledger (`main` or a custom group the uploader belongs to) available in the web receipt splitter.

---

## 6. Firestore Schema & Indexes

### 6.1 Collection Tree

```text
guilds (collection)
└── {guildId} (document, doc ID = str(guild.id))
    ├── active: <bool>
    ├── setupComplete: <bool>
    ├── createdAt: <timestamp>
    ├── updatedAt: <timestamp>
    │
    ├── users (subcollection)
    │   └── {username} (document, lowercase ^[a-z0-9_-]{1,32}$)
    │       ├── discordId: <str | null>          # unique per guild when non-null
    │       ├── createdAt: <timestamp>
    │       └── updatedAt: <timestamp>
    │
    ├── ledgers (subcollection)
    │   ├── main (document, isMain = true)
    │   │   ├── name: "server"
    │   │   ├── isMain: true
    │   │   ├── baseCurrency: <str>              # e.g. "HKD"
    │   │   ├── paymentChannelId: <int>
    │   │   ├── logChannelId: <int>
    │   │   ├── balances: <map<str, float>>      # {username: balance}
    │   │   ├── createdAt: <timestamp>
    │   │   └── updatedAt: <timestamp>
    │   │
    │   └── {groupId} (document, doc ID = uuid4 string, isMain = false)
    │       ├── name: <str>                      # unique lowercase per guild
    │       ├── isMain: false
    │       ├── baseCurrency: <str>              # defaults to main.baseCurrency
    │       ├── paymentChannelId: <int | null>   # optional extra allowed !pm channel
    │       ├── logChannelId: <int | null>       # optional override; else main.logChannelId
    │       ├── balances: <map<str, float>>      # {member_username: balance}
    │       ├── createdBy: <str | null>          # creator bot username
    │       ├── createdAt: <timestamp>
    │       └── updatedAt: <timestamp>
    │
    └── logs (subcollection)
        └── {logId} (document)
            ├── type: <payment | read | manage | others>
            ├── timestamp: <timestamp>
            ├── channel: <payment | private | others | unknown>
            ├── channelId: <int>
            ├── ledgerId: <str>                  # "main" or {groupId}
            ├── ledgerName: <str>                # snapshot at write time ("server" or group name)
            ├── enteredBy: <str>
            ├── command: <str>
            ├── payers (payment): <str>
            ├── operation (payment): <owe | pay back>
            ├── payees (payment): <str>
            ├── amount (payment): <float>        # converted to ledger baseCurrency
            ├── currency (payment): <str>        # ledger baseCurrency at write time
            ├── reason (payment): <str>
            ├── cancelled (payment): <bool>
            ├── cancelledRecord (manage/undo, optional): <str>
            ├── sessionId (payment, optional): <uuid str>
            └── source_message_id (payment, optional): <int>

sessions (top-level collection — keeps /session/{sessionId} URLs direct)
└── {sessionId} (document)
    ├── sessionId: <uuid str>
    ├── guildId: <str>
    ├── defaultLedgerId: <str>                   # "main" or {groupId}
    ├── scopes: <list<map>>
    │   └── {
    │         ledgerId: <str>,
    │         name: <str>,                       # "server" or group name
    │         isMain: <bool>,
    │         baseCurrency: <str>,
    │         users: <list<str>>,
    │         defaultPayer: <str | null>
    │       }
    ├── status: <PROCESSING | READY | ERROR | SUBMITTING | SUBMITTED>
    ├── createdAt: <timestamp>
    ├── expiresAt: <timestamp>
    ├── discordInfo: <map> {userId, userName, channelId, messageId}  # stringified IDs
    ├── imageUrl: <str>
    ├── users: <list<str>>                       # matches default scope
    ├── defaultPayer: <str | null>               # matches default scope
    ├── titleHint: <str>
    ├── payload: <map | null> {title, currency, serviceChargeDetected, items: [{id, name, price}]}
    ├── llmMeta: <map | null> {provider, model, reasoningEffort, latencyMs}
    ├── error: <str | null>
    ├── submittedAt: <timestamp | null>
    ├── submittedResult: <map | null> {
    │     ledgerId, ledgerName, baseCurrency,
    │     payer, title, currency, serviceCharge, exchangeRate,
    │     records: [{debtor, amount}]
    │   }
    └── warning (optional): <str>

bot (top-level collection — unchanged; note code writes "bot", docs previously said "bots")
bookkeeping (top-level collection — unchanged)
```

### 6.2 Validation Rules
- **`username`:** lowercased, matches `^[a-z0-9_-]{1,32}$`. Unique within `guilds/{guildId}/users`.
- **`group.name`:** lowercased, matches `^[a-z0-9_-]{1,32}$`, and **not** in `RESERVED_GROUP_NAMES`:
  `{"server", "main", "all", "none", "list", "create", "edit", "info", "leave", "quit", "delete", "add", "remove", "rename", "currency", "channel", "help"}`. Unique across custom groups within the guild.
- **`discordId`:** when non-null, unique across `guilds/{guildId}/users` (1:1 per server). Same Discord user may link different bot names in different servers.
- **`baseCurrency`:** uppercase ISO code in `SUPPORTED_CURRENCY`.
- **Balance map updates:** Partial updates to `ledgers/{ledgerId}` update individual members via `FieldPath("balances", username)` (or dot-notation, both safe under `^[a-z0-9_-]{1,32}$`) and `updatedAt` so concurrent updates to disjoint users never clobber each other; removals use `firestore.DELETE_FIELD`.

### 6.3 Composite Indexes (`firestore.indexes.json`)

```json
{
  "indexes": [
    {
      "collectionGroup": "logs",
      "queryScope": "COLLECTION",
      "fields": [
        { "fieldPath": "ledgerId", "order": "ASCENDING" },
        { "fieldPath": "type", "order": "ASCENDING" },
        { "fieldPath": "timestamp", "order": "DESCENDING" }
      ]
    },
    {
      "collectionGroup": "logs",
      "queryScope": "COLLECTION",
      "fields": [
        { "fieldPath": "ledgerId", "order": "ASCENDING" },
        { "fieldPath": "timestamp", "order": "DESCENDING" }
      ]
    }
  ],
  "fieldOverrides": []
}
```

---

## 7. User-Facing Behavior, Commands, Permissions & Edge Cases

### 7.1 Server Onboarding (`!setup` / `!config`)
- **Unregistered gate:** When a guild has not completed setup (`not guild_state.setup_complete`), calling any server-scoped command (`!pm`, `!list`/`!l`, `!history`, `!create`, `!delete`, `!link`, `!unlink`, `!users`, `!groups`, `!group`, `!switch`) replies:
  `This server is not set up yet. A server admin (Manage Server or Administrator) should run !setup first.`
- **Permission check:** `!setup` (alias `!config`) requires Discord `manage_guild` or `administrator` permission (or `ctx.author.id == BOT_OWNER_ID`). Regular members receive a permission error.
- **Interactive `SetupView` (default when called without args):**
  - Row 0: `ChannelSelect` (text channels only) — **Payment channel** (required; pre-selected if re-running setup).
  - Row 1: `ChannelSelect` (text channels only) — **Log channel** (optional; defaults to Payment channel).
  - Row 2: `UserSelect` (`min_values=0`, `max_values=25`) — optional quick-add Discord members. On save, each selected member not already linked in this guild gets a sanitized lowercase bot name derived from `display_name` (falling back to `name`, then `user_<last4_of_id>`), truncated to 32 chars and suffixed (`_2`, `_3`, ...) on collision, linked to their `discordId`.
  - Row 3: Buttons — **Base Currency** (opens modal; defaults to `HKD`; locked with an ephemeral warning if re-running setup while any main-ledger balance `!= 0.0`), **Same as Payment Ch** (resets log channel to match payment channel), **Save**, **Cancel**.
- **Text shorthand:** `!setup <#payment> [#log] [-CUR]` (accepts channel mentions or numeric IDs; log defaults to payment; `-CUR` defaults to `HKD` on first setup or current base currency on re-run; validates currency change `$0` rule on re-run).
- **Persistence:** First setup creates `guilds/{guildId}` (`setupComplete: true`, `active: true`) and `ledgers/main` (`name: "server"`, `isMain: true`, `balances: {}` plus any quick-added users). Re-running `!setup` updates channels (and `baseCurrency` if all main balances are `0.0`) while preserving all existing balances and users.

### 7.2 Server User Management
- **Authorization (trusted-friends model):** Matching today's `!create` / `!delete`, any server member in the main payment channel can run `!create`, `!link` (including replacing an existing link on `<name>`, while still enforcing 1:1 Discord ID uniqueness across users), `!unlink`, and `!delete` without requiring Discord admin permissions.
- **`!users`** (any guild channel): Lists all registered bot names sorted alphabetically with their linked `<@discordId>` or `*(unlinked)*`.
- **`!create <name> [@user]`** (must run in main payment channel):
  - Validates `<name>` against `^[a-z0-9_-]{1,32}$` and checks uniqueness in `guild_state.users`.
  - If `@user` is provided (mention or numeric Discord ID), rejects if already linked to another bot name in this guild.
  - Calls `sync_worker.flush()`, executes an atomic Firestore batch creating `users/{name}` and setting `ledgers/main.balances[name] = 0.0`, updates in-memory `GuildState`, and posts an audit line to `main.logChannelId`.
- **`!link <name> @user`** (must run in main payment channel):
  - Verifies `<name>` exists in `guild_state.users`.
  - Rejects if `@user` is already linked to a *different* bot name in this guild (1:1 rule).
  - Updates `users/{name}.discordId` (replacing any prior link on `<name>`) and updates `GuildState.users`.
- **`!unlink <name>`** (must run in main payment channel):
  - Verifies `<name>` exists and sets `users/{name}.discordId = None` (preserves balances and group memberships).
- **`!delete <name>`** (must run in main payment channel):
  - Verifies `<name>` exists.
  - Checks `main_ledger.balances[name] == 0.0`.
  - Checks every custom group containing `<name>`:
    - Blocks if `<name>`'s balance in that group `!= 0.0` (names the group).
    - Blocks if `<name>` is the **sole remaining member** of that group (instructs caller to run `!group delete <group>` first).
  - Calls `sync_worker.flush()`, executes an atomic Firestore batch deleting `users/{name}` and deleting `balances[name]` from `ledgers/main` and every custom group where `<name>` was a `$0.0` member, updates `GuildState`, and posts an audit line to `main.logChannelId`.

### 7.3 Custom Groups (`!groups` / `!group`)
- **Identity requirement:** Any command reading or modifying a custom group (`!groups`, `!group ...`, or `-g <group>` on `!pm`/`!list`/`!history`) requires `ctx.author.id` to be linked to a bot user in this server. Unlinked callers receive: `Your Discord account is not linked to a bot user yet. Ask or run !link <name> @yourself in <#main_payment_channel_id>.`
- **Flat, member-gated permissions:** Only members of a group can view (`!list`, `!history`, `!group info`), record payments into (`!pm`), edit (`!group edit` / text edit subcommands), leave (`!group leave`), or delete (`!group delete`) that group. Any member has equal rights; non-members receive `You are not a member of group '<name>'.`
- **Group creation rules:** Requires `>= 1` member; the creator's bot username is automatically added if omitted from the selection. Initial `baseCurrency` defaults to `main.baseCurrency`.
- **Commands:**
  - **`!groups`** (aliases: `!group` with no subcommand, `!group list`): Lists all custom groups the caller belongs to, showing group name, `baseCurrency`, member count, optional linked channels (`pay: <#id>`, `log: <#id>`), and the caller's current balance in each group.
  - **`!group create [name] [u1,u2,...] [-CUR]`**:
    - Without `<name>` (interactive): opens `GroupCreateView`:
      - Row 0: Member multi-`Select` from `guild_state.users` (if `<= 25` server users; otherwise replaced by a note directing users to `!group create <name> <u1,u2,...> [-CUR]` or `!group add`).
      - Row 1: Optional Payment `ChannelSelect` (text channels only).
      - Row 2: Optional Log `ChannelSelect` (text channels only).
      - Row 3: Buttons — **Name & Currency** (modal: `name` required, `baseCurrency` optional defaulting to `main.baseCurrency`), **Clear Channels**, **Create**, **Cancel**.
    - With text args (e.g. `!group create japan jaga,larry,tom,ryan -JPY`): validates name, members (all must exist in `guild_state.users`), and currency, auto-includes creator, creates `ledgers/{uuid4}` immediately. Works even when server has >25 users.
  - **`!group info <name>`**: Member-only. Displays group name, `baseCurrency`, payment channel (or `(inherits server payment channel)`), log channel (or `(inherits server log channel)`), member list with Discord link status, and the formatted balance summary.
  - **`!group edit <name>`**: Member-only. Opens `GroupEditView`:
    - Row 0: Member multi-`Select` pre-selected with current members (if `<= 25` server users; otherwise note pointing to `!group add` / `!group remove`).
    - Row 1: Optional Payment `ChannelSelect`.
    - Row 2: Optional Log `ChannelSelect`.
    - Row 3: Buttons — **Rename / Currency** (modal; pre-filled; currency change rejected unless all balances in the group are `0.0`), **Clear Channels**, **Save**, **Cancel**.
    - Validation on save: cannot remove a member whose balance `!= 0.0`; cannot leave the group with 0 members; rename must pass identifier/reserved/uniqueness checks (`groupId` stays immutable so historical logs remain linked); currency change requires all group balances `== 0.0`.
  - **Text edit subcommands** (member-only; work for fast CLI usage and >25-user servers):
    - `!group add <name> <u1,u2,...>`
    - `!group remove <name> <u1,u2,...>` (each removed member must have `$0.0`; cannot remove last member)
    - `!group rename <old> <new>`
    - `!group currency <name> <CUR>` (all group balances must be `0.0`)
    - `!group channel <name> <payment|log> <#channel|clear>`
  - **`!group leave <name>`** (alias `!group quit <name>`): Member-only. Blocks if caller's balance `!= 0.0`; blocks if caller is the last remaining member (instructing them to run `!group delete <name>`); otherwise calls `sync_worker.flush()`, removes caller from `balances`, updates `GuildState`, and logs to the effective log channel.
  - **`!group delete <name>`**: Member-only. Blocks if **any** member's balance `!= 0.0` (listing all members with non-zero balances); otherwise calls `sync_worker.flush()`, deletes `guilds/{guildId}/ledgers/{groupId}` from Firestore, removes it from `GuildState.groups`, and writes an audit log (keeping all prior logs for `ledgerId` intact in `guilds/{guildId}/logs`).

### 7.4 Channel Gating & Target Ledger Resolution
- **Allowed payment channels for `!pm`:**
  `{main.paymentChannelId} ∪ {g.paymentChannelId for g in custom_groups if g.paymentChannelId is not None}`.
  Calling `!pm` outside these channels replies pointing to `<#main.paymentChannelId>` (e.g. `Please input the record in <#main_payment_channel_id> or a group's linked payment channel.`).
- **Target ledger resolution (shared by `!pm`, `!list`/`!l`, `!history`):**
  1. **Explicit target** (`-g <target>` flag on `!pm`/`!list`/`!history`, or positional `<target>` on `!list <target>` when it is not empty):
     - `-g` with no following token → immediate error: `Please specify a group name after -g (e.g. -g japan or -g server).`
     - `server` or `main` → `main_ledger`.
     - `<group_name>` → look up custom group by lowercased name; require caller linked and a member of that group (error otherwise).
  2. **Implicit target (no flag given):**
     - Find custom groups with `paymentChannelId == ctx.channel.id` (when `ctx.channel.id != main.paymentChannelId`).
     - If **exactly 1** such group exists AND the caller is linked AND a member of it → default target is that group.
     - Otherwise → default target is `main_ledger` (so a non-member in a linked channel, or a channel linked to 2+ groups, safely defaults to `main_ledger` without exposing group data).
     - When `!list` or `!history` auto-defaults to a linked group, append a footer note: `-# Showing group '<name>' (linked here). Use !list server for server balances.` (or `!history -g server` for `!history`).
- **Note on `!list` and `!history` channel access:** Like today, `!list` and `!history` work in any channel inside the registered server (membership check still gates custom group views).

### 7.5 `!pm` Routing, Discord `InputView`, Formatting & Undo Safety
- **`extract_group_flag(content)`:** Inspects line 1 immediately after `!pm` (before `classify()`, `extract_title_hint()`, and `TextSource`). Strips `-g <target>` (preserving newlines and remaining tokens on line 1), returning `(group_target | None, stripped_content, error | None)`. All 13 existing `classify()` cases keep working unchanged:
  - `!pm -g japan Ichiran` + image → `group_target="japan"`, `kind="image"`, `title_hint="Ichiran"`.
  - `!pm -g japan\njaga owe larry 500` → `group_target="japan"`, `kind="text"`, 1 draft, no Line 1 error.
  - `!pm -g japan larry owe jaga 500 ramen` → `group_target="japan"`, `kind="text"`.
  - `!pm -g japan` → `group_target="japan"`, `kind="ui"`.
  - `!pm -g` → immediate error reply before classification.
- **Currency default per ledger:** `parse_optional_args(args, *, base_currency=ledger.base_currency)` defaults to the target ledger's `baseCurrency` (not global `"HKD"`).
- **Discord `InputView` Row-4 ledger switcher:**
  - Row 0: `OweButton` + `ServiceChargeButton`
  - Row 1: `SelectPplToPay`
  - Row 2: `SelectPersonGetPaid`
  - Row 3: `ModalTrigger` + `EnterButton` + `CancelButton`
  - Row 4: `SelectLedger` dropdown — shown whenever the caller is linked and belongs to `>= 1` custom group (if caller belongs to `> 24` groups, show first 24 groups + `server` and include a footer note to use `-g <group>` for others).
  - Switching `SelectLedger` swaps `SelectPplToPay` and `SelectPersonGetPaid` options to the newly selected ledger's members, clears incompatible `pay_text`/`paid_text` selections, resets `currency` to the new ledger's `base_currency` (if unchanged or previously matching old base currency), updates the embed title/description showing `[<scope> · <CUR>]`, and refreshes `EnterButton` disabled state.
  - `AmountModal` placeholder displays the active ledger's `base_currency` (not hard-coded `"HKD"`).
- **Edit after Undo:** `PaymentDraft` carries `ledger_id: str` (default `"main"`). Clicking **Edit** reverses the payment on that exact ledger and reopens `InputView` pre-selected on that ledger with the as-entered `prev_draft`.
- **Audit log routing:** `group.logChannelId if (not is_main and group.logChannelId is not None) else main.logChannelId`. *(If a server wants private group activity hidden from non-members in Discord channels, link a private `group.logChannelId`.)*
- **Non-payment `guilds/{guildId}/logs` `ledgerId` routing:**
  - Group-scoped commands (`!list -g <group>`, `!history -g <group>`, `!group info/create/edit/add/remove/rename/currency/channel/leave/delete` once resolved to a group) record their `read`/`manage` log under `ledgerId=groupId` (with `ledgerName` snapshot) instead of `ledgerId="main"`, keeping group names, members, and activity out of main-ledger `!history` queries.
  - Handlers resolve the target ledger before writing the log (never double-logging raw `-g` / `!group` command strings under `ledgerId="main"` in `command_wrapper`).
  - Multi-group or server-level commands (`!groups` listing, `!setup`, `!switch`, `!create`, `!delete`, `!link`, `!unlink`, `!users`, and server-scoped `!list`/`!history`) log under `ledgerId="main"`.
  - A deleted group's deletion log stays in `guilds/{guildId}/logs` under its immutable `ledgerId=groupId` for permanent audit (unreachable via `!history -g <deleted_name>`, inspectable in Firestore).
- **Display & audit formatting:**
  - `log_content`: `f"{scope_prefix}{author}: {orig_payers} {operation_text} {orig_payees} ${actual_amount}{base_cur_suffix}{reason_text}{currency_text}"`, where `scope_prefix` is `f"[{ledger_name}] "` for custom groups (empty for `main`) and `base_cur_suffix` is `f" {base_currency}"` for custom groups or whenever `base_currency != "HKD"` (e.g., `[japan] jaga: larry owe jaga $500 JPY (Ichiran)`).
  - Confirmation embed title: `Payment record updated! [Server · HKD]` or `Payment record updated! [japan · JPY]`.
  - `!list` header: `### Server (<baseCurrency>)` or `### Group: <name> (<baseCurrency>)`.
  - `!history`: shows `### History — Server` or `### History — Group: <name>` header; payment log entries display recorded currency when stored (`log.get("currency")`, falling back to `""` for pre-migration logs).
  - Mentions & `!list` highlighting resolve dynamically from `guild_state.users` (never global `USER_MAPPING`).
- **Undo safety guard:** Before reversing inside `PaymentPipeline._watch_undo_view()`, verify:
  1. Target `ledger_id` still exists in the guild (`guild_state.get_ledger(ledger_id)` is not `None`).
  2. Every username in `payers` and `payees` across all reversed items still exists in `ledger.records`.
  If either check fails, do **not** mutate balances and reply: `Cannot undo: the group or one of the users no longer exists.`

### 7.6 Per-Server `!switch`, `!status`, `!info`, DMs, and `notify_error`
- **`!switch`:** Requires `manage_guild` or `administrator` (or `BOT_OWNER_ID`). Toggles `guilds/{guildId}.active` in Firestore and memory (other servers are unaffected). When `active` is `False`, both server commands **and** `POST /api/submit` for already-open web receipt sessions are blocked (returning HTTP `409` and reverting the submit claim so the session remains retryable once resumed).
- **`!status`:** Inside a guild, reports whether the server is unregistered, active, or stopped (plus payment channel mention and base currency when registered). In DMs, reports global bot online status.
- **`!info`:** Renders a Discord **Embed** (4096-char limit) organized into General, Setup & Users, Groups, Payment, and Utilities sections. Works in both guilds and DMs.
- **DM handling:** `!info`, `!currencies`, `!encrypt`/`!enc`, `!decrypt`/`!dec`, `!log`, and `!emoji` continue working in DMs. Server-scoped commands (`!setup`, `!switch`, `!list`, `!history`, `!create`, `!delete`, `!link`, `!unlink`, `!users`, `!groups`, `!group`, `!pm`) reply: `This command can only be used inside a Discord server.`
- **`notify_error`:** Reads optional `BOT_OWNER_ID` from `src/constants.py`; if `None`, caches and uses `(await bot.application_info()).owner.id`. Sends a friendly error notice in channel (mentioning the owner only if resolved) and attempts a DM to the owner, swallowing DM failures gracefully.

---

## 8. Web Receipt Splitter (`sessions`, Backend & Frontend)

### 8.1 Session Creation (`start_receipt_image_flow`)
1. Requires registered guild context; resolves caller's `mapped_name = guild_state.get_username_by_discord_id(ctx.author.id)`.
2. If `-g <group>` was specified, validates target ledger exists and caller is a member **before** creating the Firestore session.
3. Builds `scopes`:
   - Always includes `main` scope: `{ledgerId: "main", name: "server", isMain: true, baseCurrency: main.base_currency, users: main.users, defaultPayer: mapped_name if mapped_name in main.users else None}`.
   - If `mapped_name` is set, appends one entry per custom group containing `mapped_name` (sorted alphabetically by `group.name`).
4. Resolves `defaultLedgerId` via the same rules as §7.4 (explicit `-g`, else uniquely linked channel if caller is a member, else `"main"`).
5. Persists `guildId`, `defaultLedgerId`, `scopes`, plus top-level `users` and `defaultPayer` copied from the default scope (maintaining backward-compatible shape).
6. Replies with `{APP_PUBLIC_URL}/session/{session_id}` (mentioning the pre-selected group if non-main) and schedules `process_receipt_session`.

### 8.2 LLM Processing (`process_receipt_session`)
- Determines `fallback_currency` from the default scope's `baseCurrency` in `session_doc["scopes"]` (falling back to `UNIFIED_CURRENCY` only if `scopes` is absent on legacy docs).
- When the Vision LLM omits currency or returns an unsupported code, falls back to `fallback_currency` instead of hard-coded `"HKD"`.

### 8.3 Frontend (`frontend/index.html`, `frontend/app.js`, `frontend/styles.css`)
- **State:** Tracks `state.scopes`, `state.ledgerId`, `state.users`, `state.unifiedCurrency` (replacing hard-coded `const UNIFIED_CURRENCY = "HKD"` as the active target currency, keeping `"HKD"` only as fallback when legacy session JSON omits `scopes`/`baseCurrency`).
- **Group selector:** Inside the Receipt Details card, render a `<select id="scope-select">` labeled `Group` when `scopes.length > 1` (hidden when only `Server` is available). Option text: `Server (<CUR>)` for main, `<name> (<CUR>)` for custom groups.
- **Switching groups:**
  - Updates `state.ledgerId`, `state.users`, and `state.unifiedCurrency` from the chosen scope.
  - If `state.payer` is not in the new `state.users`, switches `state.payer` to `scope.defaultPayer` (if valid) or `""`.
  - Prunes every item row's `owners` array to remove anyone not in the new `state.users`.
  - Re-renders payer pills, all item rows' owner pills, FX note (`Preview shown in <CUR> — converted to <unifiedCurrency> using live rates on submit.`), summary footer copy (`Converts <CUR> → <unifiedCurrency> on submit`), and live breakdown.
- **Submit payload:** Adds `"ledgerId": state.ledgerId` to `POST /api/submit`.
- **Submitted view:**
  - Shows a `Group: <ledgerName>` meta chip when `submittedResult.ledgerId && submittedResult.ledgerId !== "main"`.
  - Displays `Recorded amounts (<baseCurrency>)` and FX note using `submittedResult.baseCurrency` instead of hard-coded `HKD`.

### 8.4 Backend Submission (`src/backend.py`, `src/session_service.py`)
- `configure_app` and `start_fastapi` accept `runtime_manager=None` (stored on `app.state.runtime_manager`), alongside existing `payment_pipeline` / `payment_ops` injection for backward-compatible unit tests.
- When `runtime_manager` is active (production path and multi-guild tests):
  1. Validates requested `ledgerId` (defaults to `session_doc.get("defaultLedgerId") or "main"`):
     - If `scopes` is present on `session_doc`, verifies `ledgerId` is in `{s["ledgerId"] for s in session_doc["scopes"]}` (otherwise raises `SplitValidationError` → HTTP `400`).
  2. Resolves live `(guild_state, ledger)` from `runtime_manager.get_guild(guild_id)` and `guild_state.get_ledger(ledger_id)`:
     - Raises `SplitValidationError` (HTTP `400`) if the guild is unregistered or the group was deleted since session creation (reverting the submit claim).
     - Raises `SessionConflictError` (HTTP `409`, `"This server's bot is currently paused. Re-enable it with !switch before submitting."`) if `not guild_state.active`, reverting the submit claim so the session stays retryable once resumed.
     - Note on mid-session membership removal: if `session_doc["discordInfo"]["userId"]` maps to a user no longer in `ledger.users` (for a custom group), raises `SplitValidationError` (HTTP `400`).
  3. Runs `compute_split(..., valid_users=list(ledger.users), unified_currency=ledger.base_currency, ...)` using live members and live `baseCurrency`.
  4. If `preliminary.currency != ledger.base_currency`, fetches FX rate via `exchange_currency(preliminary.currency, 1.0, to_cur=ledger.base_currency)` and recomputes `compute_split`.
  5. Builds `LedgerScope` for that ledger and executes `pipeline.execute_batch(...)` with `reply_to=(orig_channel_id, source_message_id)`, `wait_for_undo=False`, and `on_applied=mark_applied`.
  6. Persists `ledgerId`, `ledgerName`, and `baseCurrency` inside `submittedResult` and returns them in the HTTP JSON response.

---

## 9. Target File Map & Component Design

| Path | Action | Role |
|---|---|---|
| `src/constants.py` | Update | Remove `USER_MAPPING`; parse `PAYMENT_CHANNEL_ID`, `LOG_CHANNEL_ID`, and new `BOT_OWNER_ID` safely as `int \| None` (no import crash when unset); keep `UNIFIED_CURRENCY = "HKD"` as default base currency; add `IDENTIFIER_RE`, `RESERVED_GROUP_NAMES`, and `build_help_embed_text()` / `BOT_INFO_SECTIONS`. |
| `src/utils.py` | Update | Remove `PAYMENT_CHANNEL_ID` / `USER_MAPPING` imports; update `channel_to_text(channel, *, main_payment_channel_id=None, group_payment_channel_ids=())` and `get_mapped_name(user_id, user_discord_map=None)`; add `is_valid_identifier`, `is_valid_group_name`, `sanitize_bot_username`. |
| `src/firebase_manager.py` | Update | Preserve lazy init and existing legacy facades if needed by migration/tests; add guild-scoped methods: `load_guild`, `save_guild_config`, `set_guild_active`, `create_guild_user_batch`, `delete_guild_user_batch`, `update_guild_user_link`, `create_guild_ledger`, `update_guild_ledger`, `delete_guild_ledger`, `update_ledger_balance`, `write_guild_log`, `get_guild_logs`. |
| `src/payment/sync_worker.py` | Add | Process-wide `SyncWorker` (single `daemon=False` thread, FIFO queue, `start()`, `stop(timeout=...)`, `enqueue(task)`, `flush()` barrier via sentinel `threading.Event`). |
| `src/payment/ledger.py` | Update | Generalize `PaymentLedger` with metadata (`guild_id`, `ledger_id`, `name`, `is_main`, `base_currency`, `payment_channel_id`, `log_channel_id`), optional injected `sync_worker` (preserving standalone per-ledger worker fallback only when constructed without `sync_worker` for existing unit tests). |
| `src/payment/guild_runtime.py` | Add | `GuildState`, `LedgerScope`, `GuildRuntimeManager` (thread-safe lazy per-guild Firestore cache, shared `SyncWorker` lifecycle, channel & `-g` target resolution, atomic setup/user/group CRUD calling `sync_worker.flush()` before structural writes, `build_scopes_for_discord_user`). |
| `src/payment/currency.py` | Update | Add `to_cur: str = UNIFIED_CURRENCY` to `exchange_currency` and `base_currency: str = UNIFIED_CURRENCY` to `process_amount`; validate both `rates[to_cur]` and `rates[from_cur]` are positive finite numbers. |
| `src/payment/formatting.py` | Update | Parameterize `build_currency_text(..., base_currency=UNIFIED_CURRENCY)`, `format_balance_summary(..., user_discord_map=None, title=None, base_currency=UNIFIED_CURRENCY)`, `format_confirmation(..., user_discord_map=None, scope_prefix="")`. |
| `src/payment/models.py` | Update | Add `ledger_id: str = "main"` to `PaymentDraft`; add `ledger_id`, `ledger_name`, `is_main`, `base_currency`, `log_channel_id`, `channel_id`, `user_discord_map`, `main_payment_channel_id`, `group_payment_channel_ids` to `BatchMetadata`. |
| `src/payment/parsing.py` | Update | Add `base_currency: str = UNIFIED_CURRENCY` to `parse_optional_args` and `parse_payment_cmd`. |
| `src/payment/router.py` | Update | Add pure `extract_group_flag(content) -> tuple[str \| None, str, str \| None]`. |
| `src/payment/sources/text.py` & `ui.py` | Update | Pass active ledger, `base_currency`, `user_discord_map`, and optional `available_scopes` + `on_ledger_change` support for `UISource` / `InputView`. |
| `src/payment/payment_ui.py` | Update | Add Row-4 `SelectLedger` to `InputView`, dynamic `user_discord_map` sorting in `list_to_options`, dynamic `base_currency` in `AmountModal` and embed description/title. |
| `src/payment/setup_ui.py` | Add | `SetupView`, `BaseCurrencyModal`, quick-add username sanitization, text shorthand parser, and `!setup` handler. |
| `src/payment/group_ui.py` | Add | `GroupCreateView`, `GroupEditView`, `GroupMetaModal`, text subcommand handlers (`list`, `create`, `info`, `edit`, `add`, `remove`, `rename`, `currency`, `channel`, `leave`/`quit`, `delete`), and `!groups` / `!group` entrypoint. |
| `src/payment/pipeline.py` | Update | Remove global `LOG_CHANNEL_ID` / `USER_MAPPING` / `UNIFIED_CURRENCY` references; use `LedgerScope` / `BatchMetadata` for `log_channel_id`, `user_discord_map`, `base_currency`, `[group_name]` audit prefix, `ledgerId`/`ledgerName`/`currency`/`channelId` log fields, and Undo deleted-ledger/deleted-member guard. |
| `src/payment/payment_logic.py` | Update | Replace single-guild runtime globals with `GuildRuntimeManager` (`init_payment_runtime`, `get_runtime_manager`, `set_runtime_manager`); update `show_payment_record`, `show_logs`, `create_user`, `delete_user`, `link_user`, `unlink_user`, `list_users`, `start_receipt_image_flow`, `payment_system` to accept guild context. |
| `src/session_store.py` | Update | Accept/store optional `guild_id`, `default_ledger_id`, and `scopes` in `create_session`. |
| `src/session_service.py` | Update | Support `runtime_manager` path in `submit_session` (plus fallback to `payment_pipeline`/`payment_ops`); dynamic `fallback_currency` in `process_receipt_session`; include `ledgerId`/`ledgerName`/`baseCurrency` in `submittedResult`. |
| `src/backend.py` | Update | Accept `runtime_manager` in `configure_app` / `start_fastapi`; stop `runtime_manager.stop_worker()` (and legacy `ledger.stop_worker()` if set) on shutdown; forward `runtime_manager` into `submit_session`. |
| `src/main.py` | Update | Guild-aware `command_wrapper` (`require_guild`, `require_setup`, `require_admin`, `log_to_guild`); add `!setup`/`!config`, `!link`, `!unlink`, `!users`, `!groups`, `!group`; update `!switch`, `!status`, `!info` (Embed), `!list`, `!history`, `!create`, `!delete`, `!pm`; update `notify_error` to use `BOT_OWNER_ID` / `application_info().owner`; wire `GuildRuntimeManager` lifecycle. |
| `frontend/index.html`, `frontend/app.js`, `frontend/styles.css` | Update | Add Group `<select>`, dynamic `state.unifiedCurrency`, scope-switch member pruning, `ledgerId` in submit body, and `Group:` chip on submitted view. |
| `scripts/migrate_firestore.py` | Add | Non-destructive, idempotent CLI (`--dry-run` default, `--apply`) migrating legacy top-level `users`, `logs`, and legacy Discord ID mapping into `guilds/{guildId}/...`. |
| `firestore.indexes.json` | Add | 2 composite indexes on `logs` collection group (`COLLECTION` scope). |
| `docs/database_structure.txt` & `README.md` | Update | Document new Firestore schema (fixing `bots` → `bot` note), multi-server commands, group commands, env vars, and migration workflow. |
| `tests/` | Update & add | Update tests referencing removed globals; add tests for `SyncWorker`, `GuildRuntimeManager`, `extract_group_flag`, `setup_ui`, `group_ui`, multi-currency `exchange_currency`/`process_amount`, multi-guild/group `PaymentPipeline` + Undo guards, multi-scope `session_service`/`backend` submission, and `scripts/migrate_firestore.py` (`--dry-run` and `--apply`). |

Unchanged modules: `src/split_math.py` (already accepts `valid_users` and `unified_currency` parameters), `src/bookkeeping.py`, `src/encryption.py`, `src/ping_worker.py`, `src/config_logger.py`, `src/llm/*`.

---

## 10. Engineering Calls Made in This Spec

These details were settled cleanly without needing extra user back-and-forth (please flag any you want changed):

1. **Identifier & reserved name rules:** Bot usernames and group names are lowercased and must match `^[a-z0-9_-]{1,32}$`; reserved group names (`server`, `main`, `all`, `none`, subcommand names, etc.) are disallowed so Firestore dot-paths and command parsing never collide.
2. **Admin gating on `!switch`:** Restricted to Discord `Manage Guild` / `Administrator` (or `BOT_OWNER_ID`) so one member cannot disable the bot for the entire server.
3. **Immutable base currency while non-zero:** Changing a server's or group's `baseCurrency` after creation is allowed only when every balance in that ledger is `0.0`.
4. **Cascading `$0` group cleanup on `!delete <name>`:** Deleting a server user automatically removes them from any custom group where their balance is `0.0`; blocks if they have a non-zero balance in main or any group, or if they are the sole remaining member of a group.
5. **Last-member leave guard:** `!group leave <name>` blocks when the caller is the sole remaining member, directing them to `!group delete <name>` instead.
6. **Minimum group size:** Creating a group allows `>= 1` member (auto-including the creator); `!pm` still enforces two distinct users.
7. **Text subcommand fallbacks:** Provided alongside interactive Discord UI Views (`!setup <#pay> [#log] [-CUR]`, `!group create/add/remove/rename/currency/channel`) so >25-user servers and fast CLI workflows work cleanly.
8. **Embed `!info`:** `!info` sends a Discord Embed (4096-char limit) instead of a plain text message (2000-char limit) to fit all new commands cleanly.
9. **Undo deleted-ledger / deleted-member guard:** If a group was deleted or an involved member was removed after a payment confirmation, Undo refuses cleanly instead of corrupting balances.
10. **Scope-labeled display & logs:** `!list` shows `### Server (<CUR>)` or `### Group: <name> (<CUR>)`, confirmation embeds show `[<scope> · <CUR>]`, group audit log lines are prefixed with `[<group_name>]`, and `logs` docs store `ledgerName` snapshots and `currency` so history stays readable after renames or deletes.
11. **Error DM owner resolution:** `notify_error` uses optional `BOT_OWNER_ID`, falling back to `bot.application_info().owner.id`, and skips DMing gracefully if unavailable.
12. **`SyncWorker.flush()` barrier:** Structural mutations (`!create`, `!delete`, `!group leave`, `!group delete`, member removals) flush all previously queued balance writes before executing atomic Firestore batches so delayed writes never resurrect deleted users or overwrite removals.
13. **Legacy `USER_MAPPING` embedded only in migration script:** `USER_MAPPING` is removed from `src/constants.py`, while `scripts/migrate_firestore.py` carries the legacy snapshot (plus an optional `--user-mapping <json-path>` override) so migrating the original server preserves all Discord account links cleanly.
14. **Group-scoped `ledgerId` for non-payment logs:** Group-targeted `read`/`manage` commands (`!list -g`, `!history -g`, `!group info/create/edit/.../leave/delete`) log under `ledgerId=groupId` instead of `"main"`, keeping raw group names and activity out of main-ledger `!history` queries; deleted groups' audit logs remain permanently in Firestore under their immutable `ledgerId`.

---

## 11. User Manual & Deployment Checklist (Before vs. After Implementation)

- **Before implementation:** Nothing required. *(Optional: run a Firestore export/backup in Google Cloud Console before cutting over later.)*
- **After implementation (at deploy / cutover time):**
  1. **Deploy Firestore composite indexes:** Apply `firestore.indexes.json` via `firebase deploy --only firestore:indexes` or create the two `logs` collection indexes manually in Firebase Console.
  2. **Pause the live Koyeb bot briefly and run the one-time migration script:**
     - Dry run first: `uv run python scripts/migrate_firestore.py --guild-id <GUILD_ID> --payment-channel-id <PAY_CH_ID> --log-channel-id <LOG_CH_ID>`
     - Review printed summary (users, balances, Discord links, log count), then rerun with `--apply`.
     - Existing top-level `users` and `logs` collections remain untouched as a backup.
  3. **Update Koyeb environment variables:**
     - Add `BOT_OWNER_ID=<your Discord user ID>` so unexpected error alerts still DM you.
     - After confirming the migrated bot works, `PAYMENT_CHANNEL_ID` and `LOG_CHANNEL_ID` are no longer required and can be removed.
  4. **Verify Discord Developer Portal settings** (to let other servers invite the bot):
     - Ensure **Public Bot** is ON.
     - Confirm **Message Content Intent** is ON.
     - Generate an OAuth2 invite URL with bot permissions: `View Channels`, `Send Messages`, `Read Message History`, `Add Reactions`, and `Embed Links`.
  5. **Smoke-test live in your original server:** Check `!status`, `!users`, `!list`, and `!history`; optionally delete legacy top-level `users` and `logs` collections later once satisfied.

---

## 12. Verification & Acceptance Criteria

Automated verification (`uv run pytest -q` and `node --test tests/test_frontend_math.mjs`):
- All existing test suites pass (updated only where hard-coded single-guild globals/schemas are intentionally replaced); baseline before this project is 146 pytest tests + 9 node tests.
- Importing `constants`, `utils`, `firebase_manager`, `payment.sync_worker`, `payment.ledger`, `payment.guild_runtime`, `payment.pipeline`, `payment.payment_logic`, and `main` performs zero disk writes, zero `firebase_admin` init, zero Firestore reads, spawns zero threads, and succeeds with `PAYMENT_CHANNEL_ID`, `LOG_CHANNEL_ID`, and `BOT_OWNER_ID` unset.
- `SyncWorker` unit tests verify FIFO ordering, transient error survival, `flush()` barrier completion, and idempotent `start()` / `stop(timeout=...)`.
- `GuildRuntimeManager` tests verify two guilds stay strictly isolated (same bot username and group name in Guild A vs Guild B never collide), `baseCurrency` changes are blocked when any balance is non-zero, `!create`/`!delete` flush before writing, `!delete` cascades `$0` group memberships and blocks non-zero/last-member cases, and 1:1 `discordId` uniqueness is enforced per guild.
- Onboarding & command tests verify unregistered guilds are blocked on server commands and directed to `!setup`, non-admins cannot run `!setup` or `!switch`, `!setup` preserves existing balances on re-run, and DM commands handle server-only vs DM-allowed commands properly.
- Group & routing tests verify unlinked callers are blocked from group operations, non-members cannot view/add/edit/delete another group, `!group leave` enforces `$0` and last-member guard, `!group delete` enforces all-`$0`, channel gating permits main + group payment channels, `extract_group_flag` preserves all 13 `classify()` cases, and `InputView` Row-4 ledger switching updates member lists and `base_currency`.
- Currency & pipeline tests verify cross-currency conversion (`to_cur != "HKD"`), group audit log routing (`group.logChannelId or main.logChannelId`) with `[group_name]` prefix, `ledgerId`/`ledgerName`/`currency`/`channelId` written to guild logs, dynamic mentions from `user_discord_map`, and Undo safety guard when a group or user is deleted post-confirmation.
- Web receipt splitter tests verify `scopes` creation/serialization, `process_receipt_session` fallback to default scope `baseCurrency`, `POST /api/submit` rejecting unauthorized/deleted `ledgerId` (400), returning HTTP `409` and reverting the submit claim when `guild_state.active` is `False`, converting into live group `baseCurrency`, persisting `ledgerId`/`ledgerName`/`baseCurrency`, and frontend scope-switch pruning (if extracted/tested).
- Migration script tests verify `--dry-run` performs zero writes, `--apply` migrates users + links + main balances + logs into `guilds/{guildId}/...` idempotently (re-running does not duplicate logs), and leaves legacy collections untouched.

---

## 13. What's Left to the Builder

- Exact private helper decomposition inside `src/payment/guild_runtime.py`, `src/payment/setup_ui.py`, `src/payment/group_ui.py`, and `src/firebase_manager.py`.
- Exact CSS layout and visual polish for `#scope-select` inside `frontend/styles.css` (matching existing `meta-grid` form controls).
- Exact test file layout under `tests/` and commit/task breakdown (decided in the subsequent `writing-plans` step after this spec is approved).
