# Discord Payment Bot

## Overview

The **Discord Payment Bot** is a tool designed to manage and record payments among a group of users. It provides a centralized system for tracking debts, repayments, and other financial interactions. Instead of wasting time paying your friends back and forth manually, you can simply enter a command in Discord to record payments.

## Features

- **Payment Management**: Record and manage debts and repayments among users.
- **Encryption and Decryption**: Securely encrypt and decrypt messages using a secret key.
- **Firebase Integration**: Store and retrieve user balances and logs from Firestore.
- **Undo and Edit**: Undo or edit payment records for flexibility.
- **Currency Conversion**: Automatically convert amounts to a unified currency.
- **Receipt Image Splitting (Vision LLM)**: Attach a receipt image to `!pm` to extract line items with a Vision LLM and split the bill in a mobile-friendly web UI.

## Commands

### General

- `!info`: Display bot information and usage instructions.
- `!list` or `!l`: List all payment records.
- `!history [type] [n]`: Show all logs, optionally filtered by type and limited to `n` entries.
- `!currencies`: Show all supported currencies.

### User Management

- `!create [name]`: Create a new user.
- `!delete [name]`: Delete a user if they have no debts.

### Payment Management

- `!pm`: Enter a payment record via a UI or command.
  - **Syntax**: `!pm [payee] [operation] [get paid] [amount] [-cur] [sc] [reason]`
  - **Example**: `!pm personA owe personB 100 -CNY sc dinner`
- `!pm [title hint]` *(with an image attachment)*: Upload a receipt photo (with an optional short title hint, e.g., `!pm dinner`) in the payment channel to start an interactive receipt-splitting session.
  - Triggers when an image is attached and fewer than 4 arguments follow `!pm` (full CLI syntax takes precedence).
  - The bot immediately replies with a web link (`{APP_PUBLIC_URL}/session/{session_id}`, valid for 2 hours) while a Vision LLM extracts line items in the background.
  - Open the link to review or edit items (including discounts/negative amounts), assign people per item, select the payer, currency, and optional 10% service charge, and submit. Submitted records are applied to balances and posted back to Discord with an Undo button.

### Encryption

- `!encrypt` or `!enc`: Encrypt a message with a secret key.
- `!decrypt` or `!dec`: Decrypt a message with a secret key.

## Receipt Splitting Configuration

The `sessions` collection auto-creates in Firestore on the first receipt upload (no manual Firestore setup is required), and expired sessions are automatically cleaned up after their 2-hour TTL.

Configure the following environment variables for receipt image splitting:

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `APP_PUBLIC_URL` | Yes (for image `!pm`) | *(empty)* | Public base URL of the bot's FastAPI web server (without trailing slash, e.g., `https://your-app.koyeb.app`). |
| `LLM_PROVIDER` | No | `gemini` | Vision LLM provider: `gemini`, `openai`, or `deepseek`. |
| `LLM_MODEL` | No | Provider default | Optional model ID override. Defaults: `gemini-3.5-flash-lite` (`gemini`), `gpt-5-mini` (`openai`), `deepseek-flash` (`deepseek`). |
| `LLM_REASONING_EFFORT` | No | *(provider default)* | Optional reasoning/thinking effort: `none` (or `off`), `minimal`, `low`, `medium`, `high`, `xhigh`, `max`. |
| `LLM_TIMEOUT_SECONDS` | No | `45.0` | Timeout in seconds for downloading the receipt image and calling the Vision LLM. |
| `GEMINI_API_KEY` | When `LLM_PROVIDER=gemini` | *(empty)* | Google Gemini API key. |
| `OPENAI_API_KEY` | When `LLM_PROVIDER=openai` | *(empty)* | OpenAI API key. |
| `DEEPSEEK_API_KEY` | When `LLM_PROVIDER=deepseek` | *(empty)* | DeepSeek API key. |
| `DEEPSEEK_BASE_URL` | No | `https://api.deepseek.com` | Base URL for DeepSeek's OpenAI-compatible API. |

## Testing Vision LLM Extraction Locally

Use `scripts/test_llm.py` to test and compare receipt extraction across providers on a local receipt image (it loads API keys from `.env` automatically):

```bash
uv run --python 3.12 python scripts/test_llm.py <image> --provider gemini --provider openai --provider deepseek --reasoning-effort low
```

Available flags:

- `--provider`: Provider to test (`gemini`, `openai`, `deepseek`). Repeatable; defaults to `LLM_PROVIDER` or `gemini`.
- `--model`: Optional model ID override applied to the requested provider(s).
- `--reasoning-effort`: Optional reasoning effort (`none`/`off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`). Defaults to `LLM_REASONING_EFFORT` or the provider's default.
