from __future__ import annotations

import asyncio
import re
from typing import Any, Literal

from config_logger import get_logger
from constants import APP_PUBLIC_URL, LOG_SHOW_NUMBER, TIMEZONE
from firebase_manager import get_firebase_manager
from payment.currency import exchange_currency
from payment.formatting import record_to_text
from payment.guild_runtime import GuildRuntimeManager, GuildState
from payment.ledger import PaymentLedger
from payment.models import PaymentDraft
from payment.parsing import IMAGE_EXTENSIONS, find_first_image_attachment
from payment.pipeline import PaymentPipeline
from session_service import (
    create_quick_web_session,
    create_receipt_session,
    default_event_bus,
    get_default_store,
    process_receipt_session,
    track_background_task,
)
from utils import B, get_mapped_name

logger = get_logger(__name__)

__all__ = [
    "IMAGE_EXTENSIONS",
    "find_first_image_attachment",
    "exchange_currency",
    "init_payment_runtime",
    "get_runtime_manager",
    "set_runtime_manager",
    "show_payment_record",
    "refetch_payment_record",
    "show_logs",
    "list_users",
    "create_user",
    "delete_user",
    "link_user",
    "unlink_user",
    "start_receipt_image_flow",
    "start_quick_web_flow",
    "payment_system",
    "natural_language_payment",
]

_MAX_DISCORD_MSG_LEN = 2000
_USER_MENTION_RE = re.compile(r"^<@!?(\d+)>$")
_NUMERIC_ID_RE = re.compile(r"^\d+$")
_NOT_SET_UP_MSG = (
    "This server is not set up yet. A server admin (Manage Server or Administrator) "
    "should run !setup first."
)

_runtime_manager: GuildRuntimeManager | None = None


def _truncate_discord_msg(text: str, limit: int = _MAX_DISCORD_MSG_LEN) -> str:
    if len(text) <= limit:
        return text
    suffix = "\n...(truncated)"
    return text[: limit - len(suffix)] + suffix


def _parse_discord_user_id(raw: str) -> str | None:
    token = (raw or "").strip()
    match = _USER_MENTION_RE.fullmatch(token)
    if match:
        return match.group(1)
    if _NUMERIC_ID_RE.fullmatch(token):
        return token
    return None


async def _send_guild_audit_notice(
    bot: Any,
    guild_state: GuildState,
    text: str,
    *,
    ledger_id: str = "main",
) -> None:
    if bot is None:
        return
    log_channel_id = guild_state.get_log_channel_id(ledger_id)
    if log_channel_id is None:
        return
    try:
        channel = bot.get_channel(log_channel_id)
        if channel is None and hasattr(bot, "fetch_channel"):
            channel = await bot.fetch_channel(log_channel_id)
        if channel is not None:
            await channel.send(text)
    except Exception:
        logger.exception(
            "Failed to send audit notice to channel %s for guild %s",
            log_channel_id,
            guild_state.guild_id,
        )


def set_runtime_manager(manager: GuildRuntimeManager | None) -> None:
    """Register (or clear) the process-wide GuildRuntimeManager."""
    global _runtime_manager
    _runtime_manager = manager


def init_payment_runtime() -> GuildRuntimeManager:
    """Initialize Firestore-backed GuildRuntimeManager and start the shared SyncWorker."""
    firebase_mgr = get_firebase_manager()
    manager = GuildRuntimeManager(firebase_mgr)
    manager.start_worker()
    set_runtime_manager(manager)
    return manager


def get_runtime_manager() -> GuildRuntimeManager:
    """Return the configured GuildRuntimeManager or fail fast if uninitialized."""
    if _runtime_manager is None:
        raise RuntimeError(
            "Payment runtime manager is not initialized. "
            "Call init_payment_runtime() or set_runtime_manager() first."
        )
    return _runtime_manager


def show_payment_record(
    guild_state: GuildState,
    channel_id: int,
    author_id: int,
    *,
    explicit_target: str | None = None,
) -> tuple[str, str | None, str | None]:
    """Resolve target ledger and return ``(formatted_text, ledger_id, ledger_name)``."""
    ledger, err, auto_selected = guild_state.resolve_target_ledger(
        channel_id, author_id, explicit_target=explicit_target
    )
    if err is not None or ledger is None:
        return B(err or "Target ledger could not be resolved."), None, None

    text = ledger.format_records(author_id, user_discord_map=guild_state.users)
    if auto_selected and not ledger.is_main:
        text = (
            f"{text.rstrip()}\n"
            f"-# Showing group '{ledger.name}' (linked here). "
            "Use !list server for server balances."
        )
    return _truncate_discord_msg(text), ledger.ledger_id, ledger.name


def refetch_payment_record(
    runtime_manager: GuildRuntimeManager,
    guild_id: int | str,
    ledger_id: str,
) -> None:
    """Re-fetch a single guild ledger's balances from Firestore into memory."""
    runtime_manager.refetch_ledger(guild_id, ledger_id)


def show_logs(
    runtime_manager: GuildRuntimeManager,
    guild_state: GuildState,
    channel_id: int,
    author_id: int,
    tokens: list[str],
) -> tuple[str, str | None, str | None]:
    """Parse optional `-g <target>`, `[command_type]`, `[number]` (1..49) and format guild logs."""
    raw_tokens = list(tokens or [])
    args = raw_tokens[1:] if raw_tokens and raw_tokens[0].startswith("!") else raw_tokens

    explicit_target: str | None = None
    remaining: list[str] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok.lower() == "-g":
            if idx + 1 >= len(args):
                return (
                    B(
                        "Please specify a group name after -g (e.g. -g japan or -g server)."
                    ),
                    None,
                    None,
                )
            explicit_target = args[idx + 1].strip().lower()
            idx += 2
            continue
        remaining.append(tok.strip().lower())
        idx += 1

    ledger, err, auto_selected = guild_state.resolve_target_ledger(
        channel_id, author_id, explicit_target=explicit_target
    )
    if err is not None or ledger is None:
        return B(err or "Target ledger could not be resolved."), None, None

    command_type: str | None = "payment"
    n = LOG_SHOW_NUMBER

    try:
        if len(remaining) >= 2 and remaining[0].isalpha() and remaining[1].isdigit():
            command_type = remaining[0]
            parsed_n = int(remaining[1])
            n = parsed_n if 0 < parsed_n < 50 else LOG_SHOW_NUMBER
        elif len(remaining) >= 1 and remaining[0].isalpha():
            command_type = remaining[0]
        elif len(remaining) >= 1 and remaining[0].isdigit():
            parsed_n = int(remaining[0])
            n = parsed_n if 0 < parsed_n < 50 else LOG_SHOW_NUMBER
        elif len(remaining) >= 1:
            return (
                B(
                    "Please enter a valid number between 1 and 49. "
                    "Syntax: !history [-g group] [command_type] [number]"
                ),
                None,
                None,
            )
    except ValueError:
        return (
            B(
                "Please enter a valid number between 1 and 49. "
                "Syntax: !history [-g group] [command_type] [number]"
            ),
            None,
            None,
        )

    if command_type == "all":
        command_type = None

    logs = runtime_manager.repo.get_guild_logs(
        guild_state.guild_id,
        n,
        ledger_id=ledger.ledger_id,
        command_type=command_type,
    )
    log_list: list[str] = []
    for log in logs:
        if command_type == "payment":
            log_cur = str(log.get("currency") or "").strip().upper()
            currency_suffix = f" {log_cur}" if log_cur else ""
            log_list.append(
                record_to_text(
                    log["enteredBy"],
                    log["payers"],
                    log["operation"],
                    log["payees"],
                    log["amount"],
                    log["reason"],
                    timestamp=log["timestamp"],
                    currency=currency_suffix,
                    cancelled=log.get("cancelled", False),
                )
            )
        else:
            ts = log["timestamp"]
            ts_str = (
                ts.strftime("%Y-%m-%d %H:%M:%S")
                if hasattr(ts, "strftime")
                else str(ts)
            )
            log_list.append(
                f"[{ts_str}] {B(log['channel'])} {log['enteredBy']}: {log['command']}"
            )

    header = (
        "### History — Server"
        if ledger.is_main
        else f"### History — Group: {ledger.name}"
    )
    body = "\n".join(reversed(log_list)) or B("No logs found")
    text = f"{header}\n{body}"
    if auto_selected and not ledger.is_main:
        text += (
            f"\n-# Showing group '{ledger.name}' (linked here). "
            "Use !history -g server for server history."
        )
    return _truncate_discord_msg(text), ledger.ledger_id, ledger.name


def list_users(guild_state: GuildState) -> str:
    """Format all registered bot users in a guild sorted alphabetically with Discord link status."""
    if not guild_state.users:
        return (
            "No registered bot users yet. "
            "Use `!create <name> [@user]` in the main payment channel to add one."
        )
    names = sorted(guild_state.users.keys())
    lines = [f"### Registered Users ({len(names)})"]
    for name in names:
        did = guild_state.users[name]
        link_text = f"<@{did}>" if did else "*(unlinked)*"
        lines.append(f"- {B(name)}: {link_text}")
    return _truncate_discord_msg("\n".join(lines))


async def create_user(bot: Any, ctx: Any, runtime_manager: GuildRuntimeManager) -> str:
    """Create a new guild bot user with optional Discord account link."""
    tokens = ctx.message.content.strip().split()
    if len(tokens) < 2:
        return B("Please enter a name for the new user. Usage: !create <name> [@user]")

    name = tokens[1].lower()
    discord_id: str | None = None
    if len(tokens) >= 3:
        discord_id = _parse_discord_user_id(tokens[2])
        if discord_id is None:
            return B(
                f"Invalid Discord user '{tokens[2]}'. "
                "Mention a user like @alice or provide a numeric Discord ID."
            )

    guild_id = str(ctx.guild.id)
    timestamp = ctx.message.created_at.astimezone(TIMEZONE)
    ok, response = await asyncio.to_thread(
        runtime_manager.create_user, guild_id, name, discord_id, timestamp
    )
    if ok:
        guild_state = await asyncio.to_thread(runtime_manager.get_guild, guild_id)
        link_suffix = f" (linked to <@{discord_id}>)" if discord_id else ""
        await _send_guild_audit_notice(
            bot,
            guild_state,
            f"{ctx.author.name}: Created new person: {name}{link_suffix}",
        )
    return response


async def delete_user(bot: Any, ctx: Any, runtime_manager: GuildRuntimeManager) -> str:
    """Delete a guild bot user if they have zero balances across all ledgers."""
    tokens = ctx.message.content.strip().split()
    if len(tokens) < 2:
        return B("Please enter a name for the user to delete. Usage: !delete <name>")

    name = tokens[1].lower()
    guild_id = str(ctx.guild.id)
    timestamp = ctx.message.created_at.astimezone(TIMEZONE)
    ok, response = await asyncio.to_thread(
        runtime_manager.delete_user, guild_id, name, timestamp
    )
    if ok:
        guild_state = await asyncio.to_thread(runtime_manager.get_guild, guild_id)
        await _send_guild_audit_notice(
            bot,
            guild_state,
            f"{ctx.author.name}: Deleted person: {name}",
        )
    return response


async def link_user(bot: Any, ctx: Any, runtime_manager: GuildRuntimeManager) -> str:
    """Link (or overwrite link for) a guild bot user to a Discord user ID."""
    tokens = ctx.message.content.strip().split()
    if len(tokens) < 3:
        return B("Usage: !link <name> <@user|discord_id>")

    name = tokens[1].lower()
    discord_id = _parse_discord_user_id(tokens[2])
    if discord_id is None:
        return B(
            f"Invalid Discord user '{tokens[2]}'. "
            "Mention a user like @alice or provide a numeric Discord ID."
        )

    guild_id = str(ctx.guild.id)
    timestamp = ctx.message.created_at.astimezone(TIMEZONE)
    ok, response = await asyncio.to_thread(
        runtime_manager.link_user, guild_id, name, discord_id, timestamp
    )
    if ok:
        guild_state = await asyncio.to_thread(runtime_manager.get_guild, guild_id)
        await _send_guild_audit_notice(
            bot,
            guild_state,
            f"{ctx.author.name}: Linked '{name}' to <@{discord_id}>",
        )
    return response


async def unlink_user(bot: Any, ctx: Any, runtime_manager: GuildRuntimeManager) -> str:
    """Unlink a Discord account from a guild bot user while preserving balances."""
    tokens = ctx.message.content.strip().split()
    if len(tokens) < 2:
        return B("Usage: !unlink <name>")

    name = tokens[1].lower()
    guild_id = str(ctx.guild.id)
    timestamp = ctx.message.created_at.astimezone(TIMEZONE)
    ok, response = await asyncio.to_thread(
        runtime_manager.unlink_user, guild_id, name, timestamp
    )
    if ok:
        guild_state = await asyncio.to_thread(runtime_manager.get_guild, guild_id)
        await _send_guild_audit_notice(
            bot,
            guild_state,
            f"{ctx.author.name}: Unlinked Discord account from '{name}'",
        )
    return response


async def start_receipt_image_flow(
    ctx: Any,
    attachment: Any,
    title_hint: str,
    *,
    guild_state: GuildState,
    default_ledger: PaymentLedger,
    users: list[str] | None = None,
) -> None:
    """Create a scoped receipt splitting session, reply with its URL, and schedule extraction."""
    public_url = (APP_PUBLIC_URL or "").strip().rstrip("/")
    if not public_url:
        await ctx.reply(
            B("Receipt image splitting is not configured: APP_PUBLIC_URL is not set.")
        )
        return

    scopes = guild_state.build_scopes_for_discord_user(ctx.author.id)
    valid_users = list(users) if users is not None else list(default_ledger.users)
    mapped_name = get_mapped_name(ctx.author.id, guild_state.users)
    default_payer = mapped_name if mapped_name in valid_users else None

    discord_info = {
        "userId": str(ctx.author.id),
        "userName": ctx.author.name,
        "channelId": str(ctx.channel.id),
        "messageId": str(ctx.message.id),
    }

    store = get_default_store()
    doc = await create_receipt_session(
        store,
        default_event_bus,
        discord_info=discord_info,
        image_url=attachment.url,
        users=valid_users,
        default_payer=default_payer,
        title_hint=title_hint,
        guild_id=guild_state.guild_id,
        default_ledger_id=default_ledger.ledger_id,
        scopes=scopes,
    )
    session_id = doc["sessionId"]
    session_url = f"{public_url}/session/{session_id}"

    group_note = (
        f" (Group: **{default_ledger.name}** · {default_ledger.base_currency})"
        if not default_ledger.is_main
        else ""
    )
    await ctx.reply(
        f"🧾 Receipt received{group_note}! Open this link to review and split:\n"
        f"{session_url}\n"
        f"-# This link expires in 2 hours."
    )

    track_background_task(
        process_receipt_session(
            session_id=session_id,
            image_url=attachment.url,
            attachment_content_type=getattr(attachment, "content_type", None),
            title_hint=title_hint,
            store=store,
            event_bus=default_event_bus,
            fallback_currency=default_ledger.base_currency,
        )
    )


async def start_quick_web_flow(
    ctx: Any,
    *,
    guild_state: GuildState,
    default_ledger: PaymentLedger,
    users: list[str] | None = None,
) -> None:
    """Create a zero-wait READY quick-web payment session and reply immediately with its /pay URL."""
    public_url = (APP_PUBLIC_URL or "").strip().rstrip("/")
    if not public_url:
        await ctx.reply(
            B("Web payment UI is not configured: APP_PUBLIC_URL is not set.")
        )
        return

    valid_users = list(users) if users is not None else list(default_ledger.users)
    if not valid_users:
        await ctx.reply(
            B(
                "No registered users in this ledger yet. "
                "Run !create <name> [@user] in the main payment channel first."
            )
        )
        return

    scopes = guild_state.build_scopes_for_discord_user(ctx.author.id)
    mapped_name = get_mapped_name(ctx.author.id, guild_state.users)
    default_payer = mapped_name if mapped_name in valid_users else None

    discord_info = {
        "userId": str(ctx.author.id),
        "userName": ctx.author.name,
        "channelId": str(ctx.channel.id),
        "messageId": str(ctx.message.id),
    }

    store = get_default_store()
    doc = create_quick_web_session(
        store,
        discord_info=discord_info,
        users=valid_users,
        default_payer=default_payer,
        guild_id=guild_state.guild_id,
        default_ledger_id=default_ledger.ledger_id,
        scopes=scopes,
    )
    session_id = doc["sessionId"]
    session_url = f"{public_url}/pay/{session_id}"

    group_note = (
        f" (Group: **{default_ledger.name}** · {default_ledger.base_currency})"
        if not default_ledger.is_main
        else ""
    )
    await ctx.reply(
        f"💳 Payment form ready{group_note}! Open this link to enter:\n"
        f"{session_url}\n"
        f"-# This link expires in 2 hours."
    )


async def payment_system(
    bot: Any,
    ctx: Any,
    runtime_manager: GuildRuntimeManager | None = None,
    prev_input: PaymentDraft | None = None,
) -> None:
    """Process a guild-scoped payment command through PaymentPipeline."""
    mgr = runtime_manager if runtime_manager is not None else get_runtime_manager()
    guild_state = await asyncio.to_thread(mgr.get_guild, str(ctx.guild.id))
    if not guild_state.setup_complete or guild_state.main_ledger is None:
        await ctx.reply(B(_NOT_SET_UP_MSG))
        return

    prev_draft: PaymentDraft | None
    if prev_input is None or isinstance(prev_input, PaymentDraft):
        prev_draft = prev_input
    else:
        prev_draft = PaymentDraft(
            ppl_to_pay=prev_input["ppl_to_pay"],
            operation_owe=prev_input["operation_owe"],
            ppl_get_paid=prev_input["ppl_get_paid"],
            amount=float(prev_input["amount"]),
            service_charge=prev_input["service_charge"],
            currency=prev_input["currency"],
            reason=prev_input["reason"],
            ledger_id=prev_input.get("ledger_id", "main"),
        )

    scopes = guild_state.build_scopes_for_discord_user(ctx.author.id)
    pipeline = PaymentPipeline(
        guild_state.main_ledger,
        mgr.repo,
        task_tracker=track_background_task,
    )
    await pipeline.run_pm_command(
        bot,
        ctx,
        prev_draft=prev_draft,
        receipt_starter=start_receipt_image_flow,
        guild_state=guild_state,
        available_scopes=scopes,
        runtime_manager=mgr,
    )


async def natural_language_payment(
    bot: Any,
    ctx: Any,
    runtime_manager: GuildRuntimeManager | None = None,
    *,
    text: str | None = None,
    audio_attachment: Any = None,
    audio_speaker: str | None = None,
    referenced_text: str | None = None,
    referenced_speaker: str | None = None,
    trigger_kind: Literal["mention", "voice"] = "mention",
    llm_parser: Any = None,
) -> None:
    """Process a natural-language @bot mention or voice payment through PaymentPipeline."""
    mgr = runtime_manager if runtime_manager is not None else get_runtime_manager()
    guild_state = await asyncio.to_thread(mgr.get_guild, str(ctx.guild.id))
    if not guild_state.setup_complete or guild_state.main_ledger is None:
        await ctx.reply(B(_NOT_SET_UP_MSG))
        return

    scopes = guild_state.build_scopes_for_discord_user(ctx.author.id)
    pipeline = PaymentPipeline(
        guild_state.main_ledger,
        mgr.repo,
        task_tracker=track_background_task,
    )
    await pipeline.run_nl_payment(
        bot,
        ctx,
        text=text,
        audio_attachment=audio_attachment,
        audio_speaker=audio_speaker,
        referenced_text=referenced_text,
        referenced_speaker=referenced_speaker,
        trigger_kind=trigger_kind,
        guild_state=guild_state,
        available_scopes=scopes,
        runtime_manager=mgr,
        llm_parser=llm_parser,
    )
