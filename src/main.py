import asyncio
from collections.abc import Mapping
from functools import wraps
import re
from typing import Any

import discord
from discord.ext import commands

from backend import start_fastapi
from bookkeeping import add_bookkeeping_record
from config_logger import get_logger
from constants import (
    BOT_KEY,
    BOT_OWNER_ID,
    BOT_STATUS,
    SUPPORTED_CURRENCY,
    TIMEZONE,
    build_help_embed_text,
)
from encryption import decrypt_command, encrypt_command
from firebase_manager import get_firebase_manager
from payment.group_ui import handle_group_command, handle_groups_command
from payment.guild_runtime import GuildRuntimeManager, GuildState
from payment.parsing import find_first_audio_attachment, find_first_image_attachment
from payment.payment_logic import (
    create_user,
    delete_user,
    get_runtime_manager,
    init_payment_runtime,
    link_user,
    list_users,
    natural_language_payment,
    payment_system,
    refetch_payment_record,
    show_logs,
    show_payment_record,
    start_quick_web_flow,
    start_receipt_image_flow,
    unlink_user,
)
from payment.setup_ui import handle_setup_command
from ping_worker import ping_bot
from session_service import get_default_store, session_cleanup_loop
from utils import B, channel_to_text, get_emoji

logger = get_logger(__name__)

_NOT_SET_UP_MSG = (
    "This server is not set up yet. A server admin (Manage Server or Administrator) "
    "should run !setup first."
)
_DM_REJECT_MSG = "This command can only be used inside a Discord server."
_ADMIN_REQUIRED_MSG = (
    "You need **Manage Server** or **Administrator** permission to run this command."
)
_PAUSED_MSG = (
    "Bot is currently paused in this server! "
    "A server admin can run !switch to start it."
)
_DISCORD_MENTION_RE = re.compile(r"<@!?(\d+)>")


class _MessageContextAdapter:
    """Lightweight context adapter wrapping discord.Message for on_message payment triggers."""

    def __init__(self, message: Any, *, command: str = "mention/voice") -> None:
        self.message = message
        self.author = message.author
        self.channel = message.channel
        self.guild = message.guild
        self.command = command

    async def reply(self, *args: Any, **kwargs: Any) -> Any:
        return await self.message.reply(*args, **kwargs)

    async def send(self, *args: Any, **kwargs: Any) -> Any:
        return await self.channel.send(*args, **kwargs)


def substitute_linked_mentions(
    text: str, user_discord_map: Mapping[str, str | None] | None
) -> str:
    """Replace linked Discord ``<@user>`` mentions with their registered bot usernames."""
    if not text or not user_discord_map:
        return text or ""
    id_to_username: dict[str, str] = {}
    for username, discord_id in user_discord_map.items():
        if discord_id is not None:
            uid_str = str(discord_id).strip()
            if uid_str and uid_str not in id_to_username:
                id_to_username[uid_str] = username
    if not id_to_username:
        return text

    def _replace(match: re.Match[str]) -> str:
        return id_to_username.get(match.group(1), match.group(0))

    return _DISCORD_MENTION_RE.sub(_replace, text)


def _is_resolved_message(obj: Any) -> bool:
    if obj is None or isinstance(obj, discord.DeletedReferencedMessage):
        return False
    if isinstance(obj, discord.Message):
        return True
    return hasattr(obj, "author") and (
        hasattr(obj, "content") or hasattr(obj, "attachments")
    )


def _guild_channel_label(channel: Any, guild_state: GuildState | None) -> str:
    if guild_state is None or guild_state.main_ledger is None:
        return channel_to_text(channel)
    group_pay_ids = tuple(
        g.payment_channel_id
        for g in guild_state.groups.values()
        if g.payment_channel_id is not None
    )
    return channel_to_text(
        channel,
        main_payment_channel_id=guild_state.main_ledger.payment_channel_id,
        group_payment_channel_ids=group_pay_ids,
    )


def _is_server_admin(ctx: Any) -> bool:
    author = getattr(ctx, "author", None)
    if author is None:
        return False
    if BOT_OWNER_ID is not None and getattr(author, "id", None) == BOT_OWNER_ID:
        return True
    perms = getattr(author, "guild_permissions", None)
    if perms is None:
        return False
    return bool(
        getattr(perms, "administrator", False)
        or getattr(perms, "manage_guild", False)
    )


async def start_background_tasks(
    bot: Any,
    *,
    runtime_manager: GuildRuntimeManager | None = None,
    ledger: Any = None,
    payment_pipeline: Any = None,
) -> None:
    """Start background tasks once per bot instance (idempotent on reconnect)."""
    if getattr(bot, "_background_tasks_started", False):
        return
    store = get_default_store()
    bot._background_tasks_started = True
    fastapi_kwargs: dict[str, Any] = {}
    if runtime_manager is not None:
        fastapi_kwargs["runtime_manager"] = runtime_manager
    if ledger is not None:
        fastapi_kwargs["ledger"] = ledger
    if payment_pipeline is not None:
        fastapi_kwargs["payment_pipeline"] = payment_pipeline
    fastapi_coro = (
        start_fastapi(bot, **fastapi_kwargs) if fastapi_kwargs else start_fastapi(bot)
    )
    bot._background_tasks = [
        bot.loop.create_task(ping_bot()),
        bot.loop.create_task(fastapi_coro),
        bot.loop.create_task(session_cleanup_loop(store)),
    ]


def create_bot(
    runtime_manager: GuildRuntimeManager | None = None,
    *,
    firebase_mgr: Any = None,
) -> commands.Bot:
    """Construct the Discord Bot with all guild-aware commands wired."""
    intents = discord.Intents.all()
    bot = commands.Bot(command_prefix="!", intents=intents)

    cached_owner_id: list[int | None] = [None]
    owner_resolved: list[bool] = [False]

    def _get_runtime() -> GuildRuntimeManager:
        return runtime_manager if runtime_manager is not None else get_runtime_manager()

    def _get_firebase() -> Any:
        return firebase_mgr if firebase_mgr is not None else get_firebase_manager()

    async def _resolve_owner_id() -> int | None:
        if BOT_OWNER_ID is not None:
            return BOT_OWNER_ID
        if not owner_resolved[0]:
            try:
                app_info = await bot.application_info()
                owner = getattr(app_info, "owner", None)
                cached_owner_id[0] = getattr(owner, "id", None)
                owner_resolved[0] = True
            except Exception:
                logger.warning(
                    "Failed to resolve bot owner via application_info()",
                    exc_info=True,
                )
                cached_owner_id[0] = None
        return cached_owner_id[0]

    async def notify_error(ctx: commands.Context, error: Exception) -> None:
        owner_id = await _resolve_owner_id()
        try:
            if owner_id is not None:
                await ctx.send(f"Hey <@{owner_id}>, your code bug zho")
            else:
                await ctx.send(
                    "An unexpected error occurred while running that command."
                )
        except Exception:
            logger.warning("Failed to send error notice in channel", exc_info=True)

        if owner_id is not None:
            try:
                user = await bot.fetch_user(owner_id)
                if user is not None:
                    await user.send(f"Error in command {ctx.command}: {error}")
            except Exception:
                logger.warning(
                    "Failed to DM bot owner %s about error in %s",
                    owner_id,
                    ctx.command,
                    exc_info=True,
                )

    async def _write_guild_log_safe(
        guild_state: GuildState,
        *,
        log_type: str,
        ctx: Any,
        ledger_id: str = "main",
        ledger_name: str = "server",
    ) -> None:
        try:
            label = _guild_channel_label(ctx.channel, guild_state)
            channel_id = int(getattr(ctx.channel, "id", 0))
            await asyncio.to_thread(
                _get_firebase().write_guild_log,
                guild_state.guild_id,
                log_type,
                label,
                channel_id,
                ctx.author.name,
                ctx.message.content,
                ctx.message.created_at.astimezone(TIMEZONE),
                ledger_id=ledger_id,
                ledger_name=ledger_name,
            )
        except Exception:
            logger.exception(
                "Failed to write guild log for guild=%s ledger=%s",
                guild_state.guild_id,
                ledger_id,
            )

    def command_wrapper(
        require_guild: bool = True,
        require_setup: bool = True,
        require_admin: bool = False,
        bot_active: bool = True,
        in_main_payment_channel: bool = False,
        in_any_payment_channel: bool = False,
        command_type: str | None = None,
        log_to_guild: bool = True,
    ):
        """Wrap commands with guild/setup/admin/active/channel gating and optional guild logging."""

        def decorator(func):
            @wraps(func)
            async def wrapper(ctx: commands.Context, *args, **kwargs):
                guild = getattr(ctx, "guild", None)
                if require_guild and guild is None:
                    await ctx.send(_DM_REJECT_MSG)
                    return

                guild_state: GuildState | None = None
                needs_guild_state = guild is not None and (
                    require_setup
                    or bot_active
                    or in_main_payment_channel
                    or in_any_payment_channel
                    or (command_type is not None and log_to_guild)
                )
                if needs_guild_state:
                    try:
                        guild_state = await asyncio.to_thread(
                            _get_runtime().get_guild, str(guild.id)
                        )
                    except Exception as e:
                        logger.exception(
                            "Failed to load guild state for command %s", ctx.command
                        )
                        await notify_error(ctx, e)
                        return

                if require_setup:
                    if (
                        guild_state is None
                        or not guild_state.setup_complete
                        or guild_state.main_ledger is None
                    ):
                        await ctx.send(_NOT_SET_UP_MSG)
                        return

                if require_admin and not _is_server_admin(ctx):
                    await ctx.send(_ADMIN_REQUIRED_MSG)
                    return

                if bot_active and guild is not None:
                    if (
                        guild_state is not None
                        and guild_state.setup_complete
                        and not guild_state.active
                    ):
                        await ctx.send(
                            "Bot is currently paused in this server! "
                            "A server admin can run !switch to start it."
                        )
                        return

                if in_main_payment_channel and guild_state is not None and guild_state.main_ledger is not None:
                    main_pay_ch = guild_state.main_ledger.payment_channel_id
                    if ctx.channel.id != main_pay_ch:
                        await ctx.send(
                            f"Please run this command in the main payment channel (<#{main_pay_ch}>)."
                        )
                        return

                if in_any_payment_channel and guild_state is not None and guild_state.main_ledger is not None:
                    allowed = guild_state.get_allowed_payment_channels()
                    if ctx.channel.id not in allowed:
                        main_pay_ch = guild_state.main_ledger.payment_channel_id
                        await ctx.send(
                            f"Please input the record in <#{main_pay_ch}> "
                            "or a group's linked payment channel."
                        )
                        return

                try:
                    await func(ctx, *args, **kwargs)
                    channel_name = getattr(
                        ctx.channel, "name", None
                    ) or _guild_channel_label(ctx.channel, guild_state)
                    logger.info(
                        "Command executed: %s by %s in %s",
                        ctx.message.content,
                        ctx.author.name,
                        channel_name,
                    )
                    if (
                        command_type
                        and log_to_guild
                        and guild is not None
                        and guild_state is not None
                        and guild_state.setup_complete
                    ):
                        await _write_guild_log_safe(
                            guild_state,
                            log_type=command_type,
                            ctx=ctx,
                            ledger_id="main",
                            ledger_name="server",
                        )
                except Exception as e:
                    logger.exception(f"Error in command {ctx.command}")
                    await notify_error(ctx, e)

            return wrapper

        return decorator

    bot.notify_error = notify_error
    bot.command_wrapper = command_wrapper
    bot.runtime_manager = runtime_manager

    @bot.event
    async def on_ready():
        logger.info(f"Bot started as {bot.user}")
        await bot.change_presence(activity=discord.Game(name=BOT_STATUS))
        await asyncio.to_thread(_get_firebase().write_bot_log)
        await start_background_tasks(bot, runtime_manager=_get_runtime())

    @bot.listen("on_message")
    async def on_nl_payment_message(message: discord.Message) -> None:
        if getattr(getattr(message, "author", None), "bot", False):
            return
        if getattr(message, "guild", None) is None:
            return
        raw_content = getattr(message, "content", None) or ""
        if raw_content.strip().startswith("!"):
            return

        bot_user = getattr(bot, "user", None)
        bot_user_id = getattr(bot_user, "id", None)
        mention_re = (
            re.compile(rf"<@!?{re.escape(str(bot_user_id))}>")
            if bot_user_id is not None
            else None
        )
        is_bot_mention = bool(mention_re is not None and mention_re.search(raw_content))

        flags = getattr(message, "flags", None)
        is_voice_flag = bool(getattr(flags, "voice", False))
        msg_audio = find_first_audio_attachment(getattr(message, "attachments", None))
        is_native_voice = is_voice_flag and msg_audio is not None

        if not is_bot_mention and not is_native_voice:
            return

        ctx = _MessageContextAdapter(message)
        try:
            guild_state = await asyncio.to_thread(
                _get_runtime().get_guild, str(message.guild.id)
            )
        except Exception as e:
            logger.exception("Failed to load guild state for on_message trigger")
            if is_bot_mention:
                await notify_error(ctx, e)
            return

        if not is_bot_mention:
            # Native Voice Message: silently ignore outside configured/active payment channels.
            if (
                not guild_state.setup_complete
                or guild_state.main_ledger is None
                or not guild_state.active
                or message.channel.id not in guild_state.get_allowed_payment_channels()
            ):
                return

            caller_username = guild_state.get_username_by_discord_id(message.author.id)
            try:
                await natural_language_payment(
                    bot,
                    ctx,
                    _get_runtime(),
                    text=None,
                    audio_attachment=msg_audio,
                    audio_speaker=caller_username,
                    referenced_text=None,
                    referenced_speaker=None,
                    trigger_kind="voice",
                )
            except Exception as e:
                logger.exception("Error in on_message voice payment trigger")
                await notify_error(ctx, e)
            return

        # Explicit @bot mention gating (matches !pm command_wrapper verbatim).
        if not guild_state.setup_complete or guild_state.main_ledger is None:
            await message.reply(_NOT_SET_UP_MSG)
            return
        if not guild_state.active:
            await message.reply(_PAUSED_MSG)
            return
        allowed = guild_state.get_allowed_payment_channels()
        if message.channel.id not in allowed:
            main_pay_ch = guild_state.main_ledger.payment_channel_id
            await message.reply(
                f"Please input the record in <#{main_pay_ch}> "
                "or a group's linked payment channel."
            )
            return

        assert mention_re is not None
        cleaned_text = substitute_linked_mentions(
            mention_re.sub("", raw_content).strip(), guild_state.users
        )
        caller_username = guild_state.get_username_by_discord_id(message.author.id)

        audio_att = msg_audio
        audio_speaker: str | None = caller_username if audio_att is not None else None
        referenced_text: str | None = None
        referenced_speaker: str | None = None

        ref = getattr(message, "reference", None)
        if ref is not None:
            ref_msg = getattr(ref, "resolved", None)
            if isinstance(ref_msg, discord.DeletedReferencedMessage):
                ref_msg = None
            elif not _is_resolved_message(ref_msg):
                ref_msg_id = getattr(ref, "message_id", None)
                if ref_msg_id is not None and hasattr(message.channel, "fetch_message"):
                    try:
                        ref_msg = await message.channel.fetch_message(ref_msg_id)
                    except (discord.NotFound, discord.HTTPException):
                        ref_msg = None
                else:
                    ref_msg = None

            if ref_msg is not None:
                ref_author = getattr(ref_msg, "author", None)
                ref_author_id = getattr(ref_author, "id", None)
                is_cross_user_ref = (
                    ref_author_id is not None and ref_author_id != message.author.id
                )
                ref_speaker = (
                    guild_state.get_username_by_discord_id(ref_author_id)
                    if ref_author_id is not None
                    else None
                )

                ref_raw_content = getattr(ref_msg, "content", None) or ""
                ref_stripped = mention_re.sub("", ref_raw_content).strip()
                ref_clean_text = substitute_linked_mentions(
                    ref_stripped, guild_state.users
                )

                if audio_att is None:
                    ref_audio = find_first_audio_attachment(
                        getattr(ref_msg, "attachments", None)
                    )
                    if ref_audio is not None:
                        audio_att = ref_audio
                        if is_cross_user_ref:
                            audio_speaker = (
                                ref_speaker if ref_speaker is not None else ""
                            )
                            referenced_speaker = ref_speaker
                        else:
                            audio_speaker = caller_username

                if ref_clean_text:
                    referenced_text = ref_clean_text
                    referenced_speaker = (
                        ref_speaker if is_cross_user_ref else caller_username
                    )

        if not cleaned_text and not referenced_text and audio_att is None:
            try:
                default_ledger, err, _ = guild_state.resolve_target_ledger(
                    message.channel.id, message.author.id
                )
                if err is not None or default_ledger is None:
                    await message.reply(B(err or "Target ledger could not be resolved."))
                    return
                msg_image = find_first_image_attachment(
                    getattr(message, "attachments", None)
                )
                if msg_image is not None:
                    await start_receipt_image_flow(
                        ctx,
                        msg_image,
                        "",
                        guild_state=guild_state,
                        default_ledger=default_ledger,
                    )
                else:
                    await start_quick_web_flow(
                        ctx,
                        guild_state=guild_state,
                        default_ledger=default_ledger,
                    )
            except Exception as e:
                logger.exception("Error in on_message mention quick-web/receipt trigger")
                await notify_error(ctx, e)
            return

        try:
            await natural_language_payment(
                bot,
                ctx,
                _get_runtime(),
                text=cleaned_text or None,
                audio_attachment=audio_att,
                audio_speaker=audio_speaker,
                referenced_text=referenced_text,
                referenced_speaker=referenced_speaker,
                trigger_kind="mention",
            )
        except Exception as e:
            logger.exception("Error in on_message mention payment trigger")
            await notify_error(ctx, e)

    @bot.command(
        name="setup",
        aliases=["config"],
        help="Configure this server's payment/log channels, currency, and users",
        brief="Configure server settings (admin)",
    )
    @command_wrapper(
        require_guild=True,
        require_setup=False,
        require_admin=True,
        bot_active=False,
        log_to_guild=False,
    )
    async def setup_cmd(ctx: commands.Context):
        await handle_setup_command(ctx, _get_runtime(), _get_firebase())

    @bot.command(hidden=True)
    @command_wrapper(
        require_guild=True,
        require_setup=True,
        require_admin=True,
        bot_active=False,
        command_type="manage",
        log_to_guild=True,
    )
    async def switch(ctx: commands.Context):
        new_active = await asyncio.to_thread(
            _get_runtime().toggle_active,
            str(ctx.guild.id),
            ctx.message.created_at.astimezone(TIMEZONE),
        )
        await ctx.send(
            B(f"Bot {'started' if new_active else 'stopped'} for this server!")
        )

    @bot.command(hidden=True)
    @command_wrapper(
        require_guild=False,
        require_setup=False,
        bot_active=False,
        command_type="read",
        log_to_guild=True,
    )
    async def status(ctx: commands.Context):
        if ctx.guild is None:
            await ctx.send("Bot is online!")
            return
        guild_state = await asyncio.to_thread(
            _get_runtime().get_guild, str(ctx.guild.id)
        )
        if not guild_state.setup_complete or guild_state.main_ledger is None:
            await ctx.send(_NOT_SET_UP_MSG)
            return
        state_text = "active" if guild_state.active else "stopped"
        main = guild_state.main_ledger
        await ctx.send(
            f"Bot is **{state_text}** in this server! "
            f"Payment channel: <#{main.payment_channel_id}>, "
            f"Base currency: **{main.base_currency}**."
        )

    @bot.command(help="Show the bot information", brief="Bot information")
    @command_wrapper(
        require_guild=False,
        require_setup=False,
        bot_active=False,
        command_type="read",
        log_to_guild=True,
    )
    async def info(ctx: commands.Context):
        embed = discord.Embed(
            title="Discord Payment Bot — Help",
            description=build_help_embed_text(),
            colour=0xC57CEE,
        )
        await ctx.send(embed=embed)

    @bot.command(
        name="list",
        aliases=["l", "L"],
        help="List out all payment records stored in the bot",
        brief="List all payment records",
    )
    @command_wrapper(
        require_guild=True,
        require_setup=True,
        bot_active=True,
        command_type="read",
        log_to_guild=False,
    )
    async def show(ctx: commands.Context):
        tokens = ctx.message.content.strip().split()
        args = tokens[1:]
        explicit_target: str | None = None
        if args:
            if args[0].lower() == "-g":
                explicit_target = args[1].lower() if len(args) >= 2 else ""
            else:
                explicit_target = args[0].lower()

        mgr = _get_runtime()
        guild_state = await asyncio.to_thread(mgr.get_guild, str(ctx.guild.id))
        text, ledger_id, ledger_name = show_payment_record(
            guild_state,
            ctx.channel.id,
            ctx.author.id,
            explicit_target=explicit_target,
        )
        await ctx.send(text)
        if ledger_id is not None:
            await _write_guild_log_safe(
                guild_state,
                log_type="read",
                ctx=ctx,
                ledger_id=ledger_id,
                ledger_name=ledger_name or "server",
            )
            await asyncio.to_thread(
                refetch_payment_record, mgr, str(ctx.guild.id), ledger_id
            )

    @bot.command(
        help="Show the history of command inputs", brief="Latest command inputs"
    )
    @command_wrapper(
        require_guild=True,
        require_setup=True,
        bot_active=True,
        command_type="read",
        log_to_guild=False,
    )
    async def history(ctx: commands.Context):
        response = await ctx.send("loading...")
        mgr = _get_runtime()
        guild_state = await asyncio.to_thread(mgr.get_guild, str(ctx.guild.id))
        text, ledger_id, ledger_name = await asyncio.to_thread(
            show_logs,
            mgr,
            guild_state,
            ctx.channel.id,
            ctx.author.id,
            ctx.message.content.split(),
        )
        await response.edit(content=text)
        if ledger_id is not None:
            await _write_guild_log_safe(
                guild_state,
                log_type="read",
                ctx=ctx,
                ledger_id=ledger_id,
                ledger_name=ledger_name or "server",
            )

    @bot.command(
        name="currencies",
        help="Show all the supported currencies",
        brief="All supported currencies",
    )
    @command_wrapper(
        require_guild=False,
        require_setup=False,
        bot_active=False,
        command_type="read",
        log_to_guild=True,
    )
    async def show_all_currencies(ctx: commands.Context):
        response_text = (
            "### Supported currencies ([Details](https://www.iban.com/currency-codes)):\n"
            + f"```\n{', '.join([key for key in SUPPORTED_CURRENCY.keys()])}\n```"
        )
        await ctx.send(response_text)

    @bot.command(
        name="users",
        help="List all registered bot users and their linked Discord accounts",
        brief="List registered bot users",
    )
    @command_wrapper(
        require_guild=True,
        require_setup=True,
        bot_active=True,
        command_type="read",
        log_to_guild=True,
    )
    async def users_cmd(ctx: commands.Context):
        guild_state = await asyncio.to_thread(
            _get_runtime().get_guild, str(ctx.guild.id)
        )
        await ctx.send(list_users(guild_state))

    @bot.command(help="Create a new user with a name", brief="Create a new user")
    @command_wrapper(
        require_guild=True,
        require_setup=True,
        bot_active=True,
        in_main_payment_channel=True,
        command_type="manage",
        log_to_guild=True,
    )
    async def create(ctx: commands.Context):
        response = await ctx.send("loading...")
        result = await create_user(bot, ctx, _get_runtime())
        await response.edit(content=result)

    @bot.command(help="Delete a user if they have no debts", brief="Delete a user")
    @command_wrapper(
        require_guild=True,
        require_setup=True,
        bot_active=True,
        in_main_payment_channel=True,
        command_type="manage",
        log_to_guild=True,
    )
    async def delete(ctx: commands.Context):
        response = await ctx.send("loading...")
        result = await delete_user(bot, ctx, _get_runtime())
        await response.edit(content=result)

    @bot.command(
        name="link",
        help="Link a bot user to a Discord account",
        brief="Link bot user to Discord",
    )
    @command_wrapper(
        require_guild=True,
        require_setup=True,
        bot_active=True,
        in_main_payment_channel=True,
        command_type="manage",
        log_to_guild=True,
    )
    async def link_cmd(ctx: commands.Context):
        response = await ctx.send("loading...")
        result = await link_user(bot, ctx, _get_runtime())
        await response.edit(content=result)

    @bot.command(
        name="unlink",
        help="Unlink a Discord account from a bot user",
        brief="Unlink Discord from bot user",
    )
    @command_wrapper(
        require_guild=True,
        require_setup=True,
        bot_active=True,
        in_main_payment_channel=True,
        command_type="manage",
        log_to_guild=True,
    )
    async def unlink_cmd(ctx: commands.Context):
        response = await ctx.send("loading...")
        result = await unlink_user(bot, ctx, _get_runtime())
        await response.edit(content=result)

    @bot.command(
        name="groups",
        help="List custom groups you belong to",
        brief="List your custom groups",
    )
    @command_wrapper(
        require_guild=True,
        require_setup=True,
        bot_active=True,
        log_to_guild=False,
    )
    async def groups_cmd(ctx: commands.Context):
        await handle_groups_command(ctx, _get_runtime(), _get_firebase())

    @bot.command(
        name="group",
        aliases=["g"],
        help="Create, view, edit, leave, or delete custom groups",
        brief="Manage custom groups",
    )
    @command_wrapper(
        require_guild=True,
        require_setup=True,
        bot_active=True,
        log_to_guild=False,
    )
    async def group_cmd(ctx: commands.Context):
        await handle_group_command(bot, ctx, _get_runtime(), _get_firebase())

    @bot.command(help="Enters a payment record", brief="Enters a payment record")
    @command_wrapper(
        require_guild=True,
        require_setup=True,
        bot_active=True,
        in_any_payment_channel=True,
        log_to_guild=False,
    )
    async def pm(ctx: commands.Context):
        await payment_system(bot, ctx, _get_runtime())

    @bot.command(
        aliases=["enc"], help="Encrypt a string with a key", brief="Encrypt a string"
    )
    @command_wrapper(
        require_guild=False,
        require_setup=False,
        bot_active=False,
        command_type="others",
        log_to_guild=True,
    )
    async def encrypt(ctx: commands.Context):
        await encrypt_command(ctx)

    @bot.command(
        aliases=["dec"], help="Decrypt a string with a key", brief="Decrypt a string"
    )
    @command_wrapper(
        require_guild=False,
        require_setup=False,
        bot_active=False,
        command_type="others",
        log_to_guild=True,
    )
    async def decrypt(ctx: commands.Context):
        await decrypt_command(ctx)

    @bot.command(hidden=True)
    @command_wrapper(
        require_guild=False,
        require_setup=False,
        bot_active=False,
        command_type="others",
        log_to_guild=True,
    )
    async def emoji(ctx: commands.Context):
        emoji_token = str(ctx.message.content.upper().split()[-1])
        await ctx.message.add_reaction(get_emoji(emoji_token))

    @bot.command(hidden=True)
    @command_wrapper(
        require_guild=False,
        require_setup=False,
        bot_active=False,
        command_type="others",
        log_to_guild=True,
    )
    async def log(ctx: commands.Context):
        result = await asyncio.to_thread(add_bookkeeping_record, ctx)
        await ctx.send(result)

    return bot


def start_bot():
    runtime_manager = init_payment_runtime()
    bot = create_bot(runtime_manager)
    try:
        bot.run(BOT_KEY)
    finally:
        runtime_manager.stop_worker()


if __name__ == "__main__":
    start_bot()
