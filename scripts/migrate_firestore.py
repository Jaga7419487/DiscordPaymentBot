#!/usr/bin/env python3
"""Non-destructive, idempotent Firestore migration script.

Copies legacy top-level ``users`` and ``logs`` collections into the
guild-scoped Uniform Ledger layout under ``guilds/{guildId}/...`` without
deleting or modifying any legacy documents.

Defaults to ``--dry-run`` (zero writes). Pass ``--apply`` to write.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = str(REPO_ROOT / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from constants import (  # noqa: E402
    FIREBASE_KEY,
    FIREBASE_KEY_PATH,
    IDENTIFIER_RE,
    ROUND_OFF_DP,
    SUPPORTED_CURRENCY,
    TIMEZONE,
)

logger = logging.getLogger(__name__)

_IDENTIFIER_PATTERN = re.compile(IDENTIFIER_RE)
_FIRESTORE_BATCH_LIMIT = 400

# Exact snapshot of the 10 original user-to-Discord mappings preserved solely for
# migrating the original server (constants.USER_MAPPING was removed in Task 8).
LEGACY_USER_MAPPING: dict[str, str] = {
    "jaga": "635760265975169044",
    "larry": "641546398764105759",
    "741": "688994217745580067",
    "sdr": "616617935204777985",
    "tom": "707067744851329077",
    "hjl": "410441332012613634",
    "ryan": "619092133936365570",
    "6uo": "597352233490841601",
    "inevitable": "695475297675640882",
    "andes": "621959791698247680",
}


def _init_firestore_client():
    """Lazily initialize firebase_admin and return a Firestore client.

    Never called at module import time.
    """
    import firebase_admin
    from firebase_admin import credentials, firestore

    if not firebase_admin._apps:
        if FIREBASE_KEY.get("project_id") and FIREBASE_KEY.get("private_key"):
            with open(FIREBASE_KEY_PATH, "w", encoding="utf-8") as f:
                json.dump(FIREBASE_KEY, f, indent=2)
        cred = credentials.Certificate(FIREBASE_KEY_PATH)
        firebase_admin.initialize_app(cred)
    return firestore.client()


def _commit_writes(db: Any, writes: list[tuple[Any, dict[str, Any]]]) -> None:
    """Persist ``(doc_ref, data)`` pairs in Firestore-safe batch chunks."""
    if not writes:
        return
    if hasattr(db, "batch"):
        for start in range(0, len(writes), _FIRESTORE_BATCH_LIMIT):
            batch = db.batch()
            for doc_ref, data in writes[start : start + _FIRESTORE_BATCH_LIMIT]:
                batch.set(doc_ref, data)
            batch.commit()
    else:
        for doc_ref, data in writes:
            doc_ref.set(data)


def _normalize_timestamp(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(TIMEZONE)
    if now.tzinfo is None:
        return TIMEZONE.localize(now)
    return now.astimezone(TIMEZONE)


def migrate_legacy_firestore(
    db: Any,
    *,
    guild_id: str,
    payment_channel_id: int,
    log_channel_id: int,
    base_currency: str = "HKD",
    user_mapping: Mapping[str, str] | None = None,
    apply: bool = False,
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Migrate legacy top-level ``users`` and ``logs`` into ``guilds/{guild_id}``.

    Never deletes or modifies legacy top-level ``users`` or ``logs``.
    When ``apply=False`` (default), performs zero Firestore writes.
    """
    guild_id_str = str(guild_id).strip()
    if not guild_id_str:
        raise ValueError("guild_id must be a non-empty string.")

    currency = str(base_currency).strip().upper()
    if currency not in SUPPORTED_CURRENCY:
        raise ValueError(f"Unsupported base currency: {base_currency!r}")

    payment_ch = int(payment_channel_id)
    log_ch = int(log_channel_id)
    ts = _normalize_timestamp(now)

    raw_mapping = LEGACY_USER_MAPPING if user_mapping is None else user_mapping
    normalized_mapping: dict[str, str | None] = {}
    for k, v in raw_mapping.items():
        key = str(k).strip().lower()
        val = str(v).strip() if v is not None and str(v).strip() else None
        if key:
            normalized_mapping[key] = val

    warnings_list: list[str] = []

    # 1. Read legacy top-level users
    balances: dict[str, float] = {}
    user_links: dict[str, str | None] = {}
    seen_discord_ids: dict[str, str] = {}

    for snap in db.collection("users").stream():
        raw_name = str(snap.id)
        username = raw_name.strip().lower()
        if username in balances:
            raise ValueError(
                f"Duplicate legacy username after lowercasing: {raw_name!r} -> {username!r}"
            )
        if not _IDENTIFIER_PATTERN.fullmatch(username):
            msg = (
                f"Legacy username {raw_name!r} (normalized {username!r}) does not match "
                f"IDENTIFIER_RE ({IDENTIFIER_RE})."
            )
            warnings_list.append(msg)
            logger.warning(msg)

        data = snap.to_dict() or {}
        raw_balance = data.get("balance", 0.0)
        balance = float(0.0 if raw_balance is None else raw_balance)
        balances[username] = balance

        discord_id = normalized_mapping.get(username)
        if discord_id is not None:
            if discord_id in seen_discord_ids:
                msg = (
                    f"Duplicate Discord ID {discord_id!r} mapped to both "
                    f"{seen_discord_ids[discord_id]!r} and {username!r}."
                )
                warnings_list.append(msg)
                logger.warning(msg)
            else:
                seen_discord_ids[discord_id] = username
        user_links[username] = discord_id

    raw_total = sum(balances.values())
    balances_total = round(raw_total, ROUND_OFF_DP)
    if balances_total == 0.0:
        balances_total = 0.0
    if abs(raw_total) > 1e-6:
        msg = (
            f"Sum of legacy user balances is non-zero ({balances_total:+.{ROUND_OFF_DP}f} "
            f"{currency})."
        )
        warnings_list.append(msg)
        logger.warning(msg)

    links_matched = sum(1 for v in user_links.values() if v is not None)

    # 2. Read legacy top-level logs
    migrated_logs: list[tuple[str, dict[str, Any]]] = []
    for snap in db.collection("logs").stream():
        log_data = dict(snap.to_dict() or {})
        log_data["ledgerId"] = "main"
        log_data["ledgerName"] = "server"
        if log_data.get("channelId") is None:
            log_data["channelId"] = (
                payment_ch if log_data.get("channel") in (None, "payment") else 0
            )
        if log_data.get("type") == "payment" and not log_data.get("currency"):
            log_data["currency"] = currency
        migrated_logs.append((str(snap.id), log_data))

    guild_ref = db.collection("guilds").document(guild_id_str)
    guild_exists = bool(guild_ref.get().exists)

    summary: dict[str, Any] = {
        "guild_id": guild_id_str,
        "base_currency": currency,
        "users_count": len(balances),
        "links_matched": links_matched,
        "balances_total": balances_total,
        "logs_count": len(migrated_logs),
        "guild_exists": guild_exists,
        "warnings": warnings_list,
        "applied": False,
    }

    if not apply:
        return summary

    if guild_exists and not force:
        raise RuntimeError(
            f"Guild '{guild_id_str}' already exists in Firestore. "
            "Re-run with --force to overwrite."
        )

    writes: list[tuple[Any, dict[str, Any]]] = []

    # Guild config doc
    writes.append(
        (
            guild_ref,
            {
                "active": True,
                "setupComplete": True,
                "createdAt": ts,
                "updatedAt": ts,
            },
        )
    )

    # Guild users subcollection
    users_col = guild_ref.collection("users")
    for username, discord_id in user_links.items():
        writes.append(
            (
                users_col.document(username),
                {
                    "discordId": discord_id,
                    "createdAt": ts,
                    "updatedAt": ts,
                },
            )
        )

    # Main ledger doc
    writes.append(
        (
            guild_ref.collection("ledgers").document("main"),
            {
                "name": "server",
                "isMain": True,
                "baseCurrency": currency,
                "paymentChannelId": payment_ch,
                "logChannelId": log_ch,
                "balances": dict(balances),
                "createdAt": ts,
                "updatedAt": ts,
            },
        )
    )

    # Guild logs subcollection (preserving original logId for idempotency)
    logs_col = guild_ref.collection("logs")
    for log_id, log_data in migrated_logs:
        writes.append((logs_col.document(log_id), log_data))

    _commit_writes(db, writes)
    summary["applied"] = True
    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Non-destructively migrate legacy Firestore users/logs into "
            "guilds/{guildId}/... (defaults to dry-run)."
        )
    )
    parser.add_argument(
        "--guild-id",
        required=True,
        help="Target Discord guild (server) ID.",
    )
    parser.add_argument(
        "--payment-channel-id",
        required=True,
        type=int,
        help="Main payment Discord channel ID for this server.",
    )
    parser.add_argument(
        "--log-channel-id",
        required=True,
        type=int,
        help="Main audit log Discord channel ID for this server.",
    )
    parser.add_argument(
        "--base-currency",
        default="HKD",
        help="Base currency code for the main ledger (default: HKD).",
    )
    parser.add_argument(
        "--user-mapping",
        default=None,
        help="Optional path to a JSON file mapping lowercase usernames to Discord user IDs.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview migration summary without writing to Firestore (default).",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Write migrated documents to Firestore (omit for dry-run).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow overwriting when guilds/{guildId} already exists.",
    )
    return parser.parse_args(argv)


def _load_user_mapping_file(path_str: str) -> dict[str, str]:
    path = Path(path_str)
    if not path.is_file():
        raise FileNotFoundError(f"User mapping file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("User mapping JSON must be an object mapping username -> discordId.")
    return {str(k): str(v) for k, v in data.items() if v is not None}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        guild_id_str = str(args.guild_id).strip()
        if not guild_id_str:
            raise ValueError("guild_id must be a non-empty string.")
        currency = str(args.base_currency).strip().upper()
        if currency not in SUPPORTED_CURRENCY:
            raise ValueError(f"Unsupported base currency: {args.base_currency!r}")

        user_mapping = (
            _load_user_mapping_file(args.user_mapping)
            if args.user_mapping is not None
            else None
        )
        db = _init_firestore_client()
        summary = migrate_legacy_firestore(
            db,
            guild_id=guild_id_str,
            payment_channel_id=args.payment_channel_id,
            log_channel_id=args.log_channel_id,
            base_currency=currency,
            user_mapping=user_mapping,
            apply=args.apply,
            force=args.force,
        )
    except (FileNotFoundError, json.JSONDecodeError, ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    mode = "APPLIED" if summary["applied"] else "DRY RUN (no writes performed)"
    print(f"=== Firestore Migration Summary [{mode}] ===")
    print(f"Guild ID:        {summary['guild_id']}")
    print(f"Base currency:   {summary['base_currency']}")
    print(f"Guild exists:    {summary['guild_exists']}")
    print(f"Users migrated:  {summary['users_count']}")
    print(f"Links matched:   {summary['links_matched']}")
    print(f"Balances total:  {summary['balances_total']:.{ROUND_OFF_DP}f} {summary['base_currency']}")
    print(f"Logs migrated:   {summary['logs_count']}")
    if summary["warnings"]:
        print("Warnings:")
        for warning in summary["warnings"]:
            print(f"  - {warning}")
    if summary["applied"]:
        print("Legacy top-level 'users' and 'logs' collections were left untouched.")
    else:
        print("Re-run with --apply to commit these writes to Firestore.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
