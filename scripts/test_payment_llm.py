#!/usr/bin/env python3
import argparse
import asyncio
import mimetypes
import os
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = str(REPO_ROOT / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from llm import LLMError, parse_payment_input  # noqa: E402

MAX_AUDIO_BYTES: int = 15 * 1024 * 1024

_AUDIO_EXT_MIME_TYPES: dict[str, str] = {
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/m4a",
    ".wav": "audio/wav",
    ".webm": "audio/webm",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
}

_AUDIO_MIME_ALIASES: dict[str, str] = {
    "application/ogg": "audio/ogg",
    "audio/x-wav": "audio/wav",
    "audio/x-m4a": "audio/m4a",
    "audio/mp4": "audio/m4a",
    "audio/x-flac": "audio/flac",
}


def resolve_audio_mime(path: Path) -> str:
    """Resolve and normalize an audio MIME type without importing bot/Firebase modules."""
    ext_mime = _AUDIO_EXT_MIME_TYPES.get(path.suffix.lower())
    if ext_mime:
        return ext_mime

    guessed, _ = mimetypes.guess_type(str(path))
    if isinstance(guessed, str) and guessed.strip():
        cleaned = guessed.split(";", 1)[0].strip().lower()
        if cleaned in _AUDIO_MIME_ALIASES:
            return _AUDIO_MIME_ALIASES[cleaned]
        if cleaned.startswith("audio/") and len(cleaned) > len("audio/"):
            return cleaned

    return "audio/ogg"


def parse_users(raw: str) -> list[str]:
    """Parse a comma-separated list of payment usernames, deduplicating while preserving order."""
    users: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        cleaned = part.strip().lower()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            users.append(cleaned)
    if not users:
        raise ValueError("--users must contain at least one non-empty username.")
    return users


def _validate_currency(raw: str, flag_name: str) -> str:
    currency = raw.strip().upper()
    if len(currency) != 3 or not (currency.isascii() and currency.isalpha()):
        raise ValueError(
            f"Invalid {flag_name} currency {raw!r}: expected a 3-letter ISO code (e.g. HKD, JPY)."
        )
    return currency


def parse_group_spec(spec: str) -> dict[str, Any]:
    """Parse a group spec of the form `name:CUR:u1,u2`."""
    parts = spec.split(":")
    if len(parts) != 3:
        raise ValueError(
            f"Invalid --group spec {spec!r}. Expected format 'name:CUR:u1,u2'."
        )
    name_raw, currency_raw, members_raw = parts
    name = name_raw.strip().lower()
    if not name:
        raise ValueError(
            f"Invalid --group spec {spec!r}: group name must not be empty."
        )
    base_currency = _validate_currency(currency_raw, "--group")
    members: list[str] = []
    seen: set[str] = set()
    for member in members_raw.split(","):
        cleaned = member.strip().lower()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            members.append(cleaned)
    if not members:
        raise ValueError(
            f"Invalid --group spec {spec!r}: group must include at least one member."
        )
    return {
        "name": name,
        "base_currency": base_currency,
        "members": members,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Test and compare natural-language text/audio payment LLM parsing across providers."
        )
    )
    parser.add_argument(
        "--text",
        default=None,
        help="Optional free-text payment input (or supplementary note accompanying --audio).",
    )
    parser.add_argument(
        "--audio",
        default=None,
        help="Optional path to a local audio file (.ogg, .opus, .mp3, .m4a, .wav, .webm, .flac, .aac).",
    )
    parser.add_argument(
        "--users",
        required=True,
        help="Required comma-separated registered payment usernames (e.g. 'jaga,sdr,larry').",
    )
    parser.add_argument(
        "--speaker",
        default=None,
        help="Optional speaker's linked payment username for first-person ('I'/'me'/'我') resolution.",
    )
    parser.add_argument(
        "--base-currency",
        dest="base_currency",
        default="HKD",
        help="Default ledger base currency (3-letter ISO code). Defaults to 'HKD'.",
    )
    parser.add_argument(
        "--group",
        action="append",
        dest="groups",
        default=None,
        metavar="NAME:CUR:U1,U2",
        help="Optional authorized group spec in 'name:CUR:u1,u2' format. Repeatable.",
    )
    parser.add_argument(
        "--provider",
        action="append",
        dest="provider",
        help=(
            "Provider to test (gemini, openai, deepseek). Repeatable. "
            "Defaults to LLM_AUDIO_PROVIDER (with --audio) or LLM_TEXT_PROVIDER (text-only), "
            "falling back to LLM_PROVIDER or 'gemini'."
        ),
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional model ID override applied to the requested provider(s).",
    )
    parser.add_argument(
        "--reasoning-effort",
        dest="reasoning_effort",
        default=None,
        help=(
            "Optional reasoning effort (none/off, minimal, low, medium, high, xhigh, max). "
            "Defaults to modality/shared LLM_*_REASONING_EFFORT env var or provider default."
        ),
    )

    args = parser.parse_args(argv)
    args.users = parse_users(args.users)
    args.speaker = (args.speaker or "").strip().lower() or None
    args.base_currency = _validate_currency(args.base_currency, "--base-currency")
    args.groups = [parse_group_spec(raw) for raw in (args.groups or [])]
    if args.audio is not None:
        args.audio = args.audio.strip() or None

    if not args.provider:
        modality_env = "LLM_AUDIO_PROVIDER" if args.audio else "LLM_TEXT_PROVIDER"
        default_provider = (
            (os.getenv(modality_env) or "").strip()
            or (os.getenv("LLM_PROVIDER") or "").strip()
            or "gemini"
        )
        args.provider = [default_provider]
    else:
        cleaned_providers: list[str] = []
        for raw_provider in args.provider:
            cleaned = raw_provider.strip()
            if not cleaned:
                raise ValueError("--provider value must not be empty.")
            cleaned_providers.append(cleaned)
        args.provider = cleaned_providers

    return args


def _load_audio_file(audio_path: Path) -> tuple[bytes, str, str]:
    if not audio_path.is_file():
        raise ValueError(f"Audio file not found: {audio_path}")
    try:
        file_size = audio_path.stat().st_size
    except OSError as exc:
        raise ValueError(f"Could not read audio file {audio_path}: {exc}") from exc

    if file_size == 0:
        raise ValueError(f"Audio file is empty: {audio_path}")
    if file_size > MAX_AUDIO_BYTES:
        raise ValueError(
            f"Audio file is too large ({file_size} bytes; max 15 MB / {MAX_AUDIO_BYTES} bytes): {audio_path}"
        )

    try:
        audio_bytes = audio_path.read_bytes()
    except OSError as exc:
        raise ValueError(f"Could not read audio file {audio_path}: {exc}") from exc

    if not audio_bytes:
        raise ValueError(f"Audio file is empty: {audio_path}")
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        raise ValueError(
            f"Audio file is too large ({len(audio_bytes)} bytes; max 15 MB / {MAX_AUDIO_BYTES} bytes): {audio_path}"
        )

    return audio_bytes, resolve_audio_mime(audio_path), audio_path.name


async def _run_providers(
    *,
    text: str | None,
    audio_bytes: bytes | None,
    audio_mime_type: str | None,
    audio_filename: str | None,
    valid_users: list[str],
    speaker: str | None,
    base_currency: str,
    available_groups: list[dict[str, Any]] | None,
    providers: list[str],
    model: str | None,
    reasoning_effort: str | None,
) -> int:
    succeeded = 0
    for idx, provider in enumerate(providers):
        if idx > 0:
            print()
        print(f"=== Provider: {provider} ===")
        try:
            result = await parse_payment_input(
                text=text,
                audio_bytes=audio_bytes,
                audio_mime_type=audio_mime_type,
                audio_filename=audio_filename,
                valid_users=valid_users,
                speaker=speaker,
                base_currency=base_currency,
                available_groups=available_groups,
                provider=provider,
                model=model,
                reasoning_effort=reasoning_effort,
            )
        except LLMError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            continue
        except Exception as exc:
            print(f"ERROR ({type(exc).__name__}): {exc}", file=sys.stderr)
            continue

        succeeded += 1
        print(f"provider:         {result.provider}")
        print(f"model:            {result.model}")
        print(f"reasoning_effort: {result.reasoning_effort}")
        print(f"latency_ms:       {result.latency_ms}")
        print("extraction:")
        print(result.extraction.model_dump_json(indent=2))

    return 0 if succeeded > 0 else 1


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    try:
        args = parse_args(argv)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    clean_text = (args.text or "").strip() or None
    if not clean_text and not args.audio:
        print(
            "ERROR: Provide at least one of --text or --audio.",
            file=sys.stderr,
        )
        return 1

    audio_bytes: bytes | None = None
    audio_mime_type: str | None = None
    audio_filename: str | None = None
    if args.audio:
        try:
            audio_bytes, audio_mime_type, audio_filename = _load_audio_file(
                Path(args.audio)
            )
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    return asyncio.run(
        _run_providers(
            text=clean_text,
            audio_bytes=audio_bytes,
            audio_mime_type=audio_mime_type,
            audio_filename=audio_filename,
            valid_users=args.users,
            speaker=args.speaker,
            base_currency=args.base_currency,
            available_groups=args.groups or None,
            providers=args.provider,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
