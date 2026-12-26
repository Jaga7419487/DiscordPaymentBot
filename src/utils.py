from collections.abc import Collection, Mapping
import re

import discord

from constants import EMOJI_MAPPING, IDENTIFIER_RE, RESERVED_GROUP_NAMES, VALID_CHARS_SET

_IDENTIFIER_PATTERN = re.compile(IDENTIFIER_RE)


def B(text: str) -> str:
    """Return the input in bold text"""
    return f"**{text}**"


def I(text: str) -> str:
    """Return the input in italic text"""
    return f"*{text}*"


def U(text: str) -> str:
    """Return the input in underline text"""
    return f"__{text}__"


def channel_to_text(
    channel,
    *,
    main_payment_channel_id: int | None = None,
    group_payment_channel_ids: Collection[int] = (),
) -> str:
    """Return the channel label from the channel object and configured payment channel IDs."""
    try:
        channel_id = getattr(channel, "id", None)
        if channel_id is not None and (
            channel_id == main_payment_channel_id
            or channel_id in group_payment_channel_ids
        ):
            return "payment"
        # DMChannel objects represent private (direct message) channels
        if isinstance(channel, discord.DMChannel):
            return "private"
        # Fallback classifications
        return "others"
    except Exception:
        # In edge cases where channel inspection fails, return a generic label
        return "unknown"


def is_valid_amount(amt: str) -> bool:
    return VALID_CHARS_SET.issuperset(amt)


def amt_parser(amt: str) -> str:
    return amt.replace("^", "**").replace("（", "(").replace("）", ")")


def get_emoji(emoji_name: str) -> str:
    """
    Return the emoji for the given name.

    Args:
        emoji_name: The name of the emoji.

    Returns:
        str: The emoji character or a question mark if not found.
    """
    return EMOJI_MAPPING.get(emoji_name.upper(), EMOJI_MAPPING["?"])


def get_mapped_name(
    user_id: int | str | None,
    user_discord_map: Mapping[str, str | None] | None = None,
) -> str | None:
    """
    Return the mapped name for the given user ID.

    Args:
        user_id: The Discord user ID.
        user_discord_map: Mapping of bot username to Discord user ID (or None).

    Returns:
        str | None: The mapped name or None if not found.
    """
    if user_id is None or not user_discord_map:
        return None
    target_id = str(user_id)
    return next(
        (
            name
            for name, uid in user_discord_map.items()
            if uid is not None and str(uid) == target_id
        ),
        None,
    )


def is_valid_identifier(value: str) -> bool:
    """Return True if value is a valid lowercase identifier matching IDENTIFIER_RE."""
    return isinstance(value, str) and bool(_IDENTIFIER_PATTERN.fullmatch(value))


def is_valid_group_name(value: str) -> bool:
    """Return True if value is a valid, non-reserved lowercase group name."""
    return is_valid_identifier(value) and value not in RESERVED_GROUP_NAMES


def sanitize_bot_username(
    raw: str,
    existing: Collection[str],
    *,
    fallback_suffix: str = "0000",
) -> str:
    """Sanitize a raw Discord display name into a unique lowercase bot username <= 32 chars."""
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", (raw or "").lower()).strip("_")
    if not cleaned:
        suffix_tail = re.sub(r"[^a-z0-9_-]+", "", str(fallback_suffix).lower())[-4:] or "0000"
        cleaned = f"user_{suffix_tail}"
    base = cleaned[:32]
    existing_lower = {name.lower() for name in existing}
    if base not in existing_lower:
        return base
    counter = 2
    while True:
        suffix = f"_{counter}"
        candidate = f"{base[: 32 - len(suffix)]}{suffix}"
        if candidate not in existing_lower:
            return candidate
        counter += 1
