# Discord Payment Bot

## Overview

The **Discord Payment Bot** is a multi-server Discord bot for tracking shared expenses, debts, and repayments among friends. Any Discord server can onboard itself with `!setup`, register short bot usernames optionally linked 1:1 to Discord accounts, create isolated custom groups (e.g., for trips or sub-groups with their own base currency and optional channels), and split itemized receipts via a Vision LLM web UI.

## Features

- **Multi-Server Isolation & Self-Service Setup**: Every server has isolated users, balances, logs, payment/log channels, and base currency under `guilds/{guildId}` in Firestore, configured via `!setup`.
- **Dynamic User-to-Discord Linking**: Register short lowercase bot usernames (supporting both linked Discord members and unlinked guest friends) with `!create`, `!link`, `!unlink`, `!users`, and `!delete`.
- **Custom Per-Server Groups**: Create member-gated group ledgers (`!group`) with independent balance sheets, independent base currencies, and optional per-group payment/log channel linkage.
- **Payment Management with Undo & Edit**: Record single-line, multi-line, or interactive Discord UI payments (`!pm`) with live group switching, currency conversion, optional 10% service charge, and Undo/Edit buttons.
- **Receipt Image Splitting (Vision LLM)**: Attach a receipt photo to `!pm [-g <group>] [title]` to extract line items with a Vision LLM and split the bill in a mobile-friendly web UI with dynamic group/currency switching.
- **Natural-Language & Voice Payment Parsing (LLM)**: Mention `@bot` with casual Cantonese/English text (or reply `@bot` to an earlier message/voice note), send a Discord Voice Message directly in a payment channel, or attach an audio file to `!pm` to parse payments into a pre-filled confirmation UI before recording.
- **Currency Conversion**: Automatically convert between any supported currencies into the active server or group base currency using live exchange rates.
- **Utilities**: Symmetric message encryption/decryption (`!encrypt`/`!decrypt`), personal bookkeeping (`!log`), and regional-indicator reactions (`!emoji`).

## Commands

### General

- `!info`: Display an embed with all bot commands and usage instructions (works in servers and DMs).
- `!status`: Show whether the bot is configured and active in this server (or global online status in DMs).
- `!switch`: Pause or resume the bot for this server *(requires Manage Server or Administrator permission, or `BOT_OWNER_ID`)*.
- `!list [group]` or `!l [group]`: Show balances for the server or a custom group (supports `-g <group>` or positional name, e.g., `!list japan` or `!l -g server`; auto-defaults to a uniquely linked group channel).
- `!history [-g group] [type] [n]`: Show recent logs filtered by optional group (`-g <group>`), log type (`payment`, `manage`, `read`, `others`, `all`), and count `n` (default `10`).
- `!currencies`: Show all supported currency codes.

### Server Setup & User Management

- `!setup` or `!config`: Open the interactive server configuration menu (payment channel, log channel, base currency, and optional quick-add Discord members) *(requires Manage Server or Administrator permission, or `BOT_OWNER_ID`)*.
  - **Text shorthand**: `!setup <#payment> [#log] [-CUR]` (e.g., `!setup #payments #payment-logs -HKD`). Log channel defaults to payment channel; currency changes on re-run require all main balances to be `0`.
- `!users`: List all registered bot users in this server and their linked Discord accounts.
- `!create <name> [@user]`: Register a new lowercase bot user (`^[a-z0-9_-]{1,32}$`), optionally linking a Discord account *(run in main payment channel)*.
- `!link <name> @user`: Link (or re-link) a bot user to a Discord account (enforces 1:1 uniqueness per server) *(run in main payment channel)*.
- `!unlink <name>`: Remove the Discord link from a bot user while keeping their balances and memberships *(run in main payment channel)*.
- `!delete <name>`: Delete a user whose balance is `0` across the main ledger and all custom groups (blocks if they are the sole remaining member of any group) *(run in main payment channel)*.

### Custom Groups

Custom group commands require your Discord account to be linked to a bot user (`!link`), and group operations are restricted to members of that group. `!group` also supports the shorthand alias `!g`.

- `!groups` or `!group list`: List all custom groups you belong to with currency, member count, linked channels, and your balance.
- `!group create [name] [u1,u2,...] [-CUR]`: Create a custom group via interactive UI (no args) or text command (e.g., `!group create japan jaga,larry,tom -JPY`). The creator is always included automatically.
- `!group info <name>`: View group settings, linked channels, members, and balances.
- `!group edit <name>`: Open the interactive group editor (members, channels, rename, base currency).
- `!group add <name> <u1,u2,...>`: Add existing server users to a group.
- `!group remove <name> <u1,u2,...>`: Remove members with `$0` balance (cannot remove the last member).
- `!group rename <old> <new>`: Rename a group (preserves historical logs).
- `!group currency <name> <CUR>`: Change the group's base currency (requires all group balances to be `0`).
- `!group channel <name> <payment|log> <#channel|clear>`: Link or clear an extra group payment channel or dedicated log channel.
- `!group leave <name>` or `!group quit <name>`: Leave a group if your balance is `0` and you are not the last member.
- `!group delete <name>`: Delete a group when every member's balance is `0`.

### Payment Management

- `!pm [-g <group>]`: Open the interactive payment UI (includes a group switcher dropdown when you belong to custom groups).
- `!pm [-g <group>] [payers] [operation] [payees] [amount] [-cur] [sc] [reason]`: Record a payment directly (single-line or multi-line).
  - **Examples**:
    - `!pm personA owe personB 100 -CNY sc dinner`
    - `!pm -g japan larry owe jaga 5000 ramen`
- `!pm [-g <group>] [title hint]` *(with an image attachment)*: Upload a receipt photo (with optional `-g <group>` pre-selection and short title hint, e.g., `!pm -g japan Ichiran`) in the server payment channel or a linked group payment channel to start an interactive receipt-splitting session.
  - Triggers when an image is attached and fewer than 4 arguments follow `!pm` (after stripping `-g <group>`; full CLI syntax takes precedence).
  - The bot immediately replies with a web link (`{APP_PUBLIC_URL}/session/{session_id}`, valid for 2 hours) while a Vision LLM extracts line items in the background.
  - Open the link to switch between authorized groups/server scopes, review or edit items (including discounts/negative amounts), assign people per item, select the payer, currency, and optional 10% service charge, and submit. Submitted records are converted into the chosen ledger's base currency, applied to balances, and posted back to Discord with an Undo button.
- `!pm [-g <group>] [note]` *(with an audio attachment)*: Attach an audio clip (`.ogg`, `.opus`, `.mp3`, `.m4a`, `.wav`, `.webm`, `.flac`, `.aac`; max 15 MB) to parse spoken payment instructions into a pre-filled payment confirmation UI.
- `@bot <free text>` *(or reply `@bot` to an earlier text/voice message)*: Parse natural-language Cantonese/English payment text (or referenced audio) in an allowed payment channel into a pre-filled payment UI (1 payment) or batch confirmation preview (2+ payments).
- **Discord Voice Message**: Send a native Discord Voice Message directly in an allowed payment channel to transcribe and parse payments automatically without an extra `@bot` mention *(voice messages outside payment channels are silently ignored)*.

### Encryption & Utilities

- `!encrypt` or `!enc`: Encrypt a message with a secret key.
- `!decrypt` or `!dec`: Decrypt a message with a secret key.
- `!log`: Record a personal bookkeeping entry.
- `!emoji <text>`: Convert text into regional-indicator emoji reactions.

## Environment Variables

### Core Bot & Firebase

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `BOT_KEY` | Yes | *(empty)* | Discord bot token. |
| `BOT_OWNER_ID` | No | *(resolved via Discord app owner)* | Discord user ID of the bot owner for unexpected error DMs and admin fallback. |
| `PROJECT_ID`, `PRIVATE_KEY_ID`, `PRIVATE_KEY`, `CLIENT_EMAIL`, `CLIENT_ID`, `CLIENT_X509_CERT_URL` | Yes | *(empty)* | Firebase Admin SDK service account credentials. |
| `OPEN_EXCHANGE_RATE_API_KEY` | Yes (for FX) | *(empty)* | Open Exchange Rates API key for live currency conversions. |
| `KOYEB_PUBLIC_LINK` | No | *(empty)* | Optional public healthcheck URL for keep-alive pings. |
| `LOG_LEVEL` | No | `INFO` | Python logging level. |

> **Note:** Legacy `PAYMENT_CHANNEL_ID` and `LOG_CHANNEL_ID` environment variables are **no longer required** — each server configures its own channels and base currency via `!setup`.

### LLM & Receipt Splitting Configuration

The `sessions` collection auto-creates in Firestore on the first receipt upload (no manual Firestore setup is required), and expired sessions are automatically cleaned up after their 2-hour TTL.

Shared `LLM_*` variables set the default provider, model, and reasoning effort across all modalities. You can optionally override **image** (`LLM_IMAGE_*`), **audio** (`LLM_AUDIO_*`), and **text** (`LLM_TEXT_*`) independently — when a modality switches providers without setting its own `LLM_<MODALITY>_MODEL`, it uses that provider's default model rather than inheriting a mismatched `LLM_MODEL`.

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `APP_PUBLIC_URL` | Yes (for image `!pm`) | *(empty)* | Public base URL of the bot's FastAPI web server (without trailing slash, e.g., `https://your-app.koyeb.app`). |
| `LLM_PROVIDER` | No | `gemini` | Shared default LLM provider: `gemini`, `openai`, or `deepseek`. |
| `LLM_MODEL` | No | Provider default | Optional shared model ID override (applies when the active provider matches `LLM_PROVIDER`). Defaults: `gemini-3.5-flash-lite` (`gemini`), `gpt-5-mini` (`openai`), `deepseek-flash` (`deepseek`). |
| `LLM_REASONING_EFFORT` | No | *(provider default)* | Optional shared reasoning/thinking effort: `none` (or `off`), `minimal`, `low`, `medium`, `high`, `xhigh`, `max`. |
| `LLM_TIMEOUT_SECONDS` | No | `45.0` | Shared timeout in seconds for downloading media (image/audio) and calling the LLM. |
| `LLM_IMAGE_PROVIDER` | No | `LLM_PROVIDER` | Provider override for receipt image parsing (`!pm` + image). |
| `LLM_IMAGE_MODEL` | No | `LLM_MODEL` / provider default | Model ID override for receipt image parsing. |
| `LLM_IMAGE_REASONING_EFFORT` | No | `LLM_REASONING_EFFORT` | Reasoning effort override for receipt image parsing. |
| `LLM_AUDIO_PROVIDER` | No | `LLM_PROVIDER` | Provider override for audio/voice payment parsing (`!pm` + audio, Voice Messages, `@bot` + audio). Use `gemini` (single-step native audio) or `openai` (transcribe → parse); `deepseek` does not support audio. |
| `LLM_AUDIO_MODEL` | No | `LLM_MODEL` / provider default | Model ID override for audio/voice payment parsing. |
| `LLM_AUDIO_REASONING_EFFORT` | No | `LLM_REASONING_EFFORT` | Reasoning effort override for audio/voice payment parsing. |
| `LLM_TEXT_PROVIDER` | No | `LLM_PROVIDER` | Provider override for free-text natural-language payment parsing (`@bot <text>`). |
| `LLM_TEXT_MODEL` | No | `LLM_MODEL` / provider default | Model ID override for free-text payment parsing. |
| `LLM_TEXT_REASONING_EFFORT` | No | `LLM_REASONING_EFFORT` | Reasoning effort override for free-text payment parsing. |
| `OPENAI_TRANSCRIBE_MODEL` | No | `gpt-4o-mini-transcribe` | OpenAI audio transcription model used when `openai` handles audio input. |
| `GEMINI_API_KEY` | When using `gemini` | *(empty)* | Google Gemini API key. |
| `OPENAI_API_KEY` | When using `openai` | *(empty)* | OpenAI API key. |
| `DEEPSEEK_API_KEY` | When using `deepseek` | *(empty)* | DeepSeek API key. |
| `DEEPSEEK_BASE_URL` | No | `https://api.deepseek.com` | Base URL for DeepSeek's OpenAI-compatible API. |

## Firestore Indexes & Migration (Legacy Single-Server Cutover)

### 1. Deploy Firestore Composite Indexes

Guild-scoped `!history` queries on `guilds/{guildId}/logs` require two composite indexes defined in [`firestore.indexes.json`](firestore.indexes.json):

- `collectionGroup: "logs"` (`COLLECTION` scope): `(ledgerId ASC, type ASC, timestamp DESC)`
- `collectionGroup: "logs"` (`COLLECTION` scope): `(ledgerId ASC, timestamp DESC)`

Deploy them with the Firebase CLI (or create them manually in the Firebase Console):

```bash
firebase deploy --only firestore:indexes
```

### 2. Run the Non-Destructive Migration Script

If upgrading from the legacy single-server Firestore schema (top-level `users` and `logs`), pause the live bot briefly and run [`scripts/migrate_firestore.py`](scripts/migrate_firestore.py). The script **defaults to `--dry-run`** (zero writes) and **never deletes** legacy top-level `users` or `logs`.

1. **Dry run first** to inspect counts, Discord links, balance total, and warnings:

   ```bash
   uv run python scripts/migrate_firestore.py \
     --guild-id <GUILD_ID> \
     --payment-channel-id <PAYMENT_CHANNEL_ID> \
     --log-channel-id <LOG_CHANNEL_ID>
   ```

2. **Apply the migration** once the dry-run summary looks right:

   ```bash
   uv run python scripts/migrate_firestore.py \
     --guild-id <GUILD_ID> \
     --payment-channel-id <PAYMENT_CHANNEL_ID> \
     --log-channel-id <LOG_CHANNEL_ID> \
     --apply
   ```

   Optional flags:
   - `--base-currency <CUR>`: Base currency for `ledgers/main` (default `HKD`).
   - `--user-mapping <path/to/mapping.json>`: Custom JSON object (`{"username": "discord_id"}`) overriding the embedded legacy 10-user mapping.
   - `--force`: Re-run idempotently if `guilds/{guildId}` already exists (original `logId`s are preserved without duplicating logs).

3. **Update deployment settings & verify**:
   - Set `BOT_OWNER_ID` in your deployment environment; once verified, legacy `PAYMENT_CHANNEL_ID` and `LOG_CHANNEL_ID` env vars can be removed.
   - In the Discord Developer Portal, enable **Public Bot** and **Message Content Intent**, and invite the bot to additional servers with `View Channels`, `Send Messages`, `Read Message History`, `Add Reactions`, and `Embed Links`.
   - Smoke-test `!status`, `!users`, `!list`, and `!history` in your migrated server. Legacy top-level `users` and `logs` remain intact as a backup until you decide to remove them manually.

## Testing LLM Extraction & Parsing Locally

Both CLI scripts load API keys from `.env` automatically and run standalone without Discord or Firebase credentials.

### Receipt Image Extraction (`scripts/test_llm.py`)

```bash
uv run python scripts/test_llm.py <image> --provider gemini --provider openai --provider deepseek --reasoning-effort low
```

- `--provider`: Provider to test (`gemini`, `openai`, `deepseek`). Repeatable; defaults to `LLM_IMAGE_PROVIDER`, then `LLM_PROVIDER`, then `gemini`.
- `--model`: Optional model ID override applied to the requested provider(s).
- `--reasoning-effort`: Optional reasoning effort (`none`/`off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`). Defaults to `LLM_IMAGE_REASONING_EFFORT` / `LLM_REASONING_EFFORT` or the provider's default.

### Speech & Text Payment Parsing (`scripts/test_payment_llm.py`)

```bash
# Free text
uv run python scripts/test_payment_llm.py --text "我同sdr食飯300蚊加一，我俾先" --users jaga,sdr,larry --speaker jaga

# Audio / voice clip
uv run python scripts/test_payment_llm.py --audio voice.ogg --users jaga,sdr,larry --speaker jaga --provider gemini --provider openai
```

- `--text` / `--audio`: Free-text input and/or local audio file (max 15 MB).
- `--users`: Comma-separated list of registered payment usernames *(required)*.
- `--speaker`: Optional speaker username for first-person (`I`/`me`/`我`) resolution.
- `--base-currency`: Default ledger base currency (default `HKD`).
- `--group`: Optional repeatable group spec in `name:CUR:u1,u2` format (e.g., `--group japan:JPY:jaga,sdr`).
- `--provider`, `--model`, `--reasoning-effort`: Optional overrides (defaults to `LLM_AUDIO_*` when `--audio` is given, else `LLM_TEXT_*`, falling back to `LLM_*`).
