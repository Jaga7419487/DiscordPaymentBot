from __future__ import annotations

import asyncio
from datetime import datetime
import re
from typing import Any

import discord

from config_logger import get_logger
from constants import MENU_TIMEOUT, SUPPORTED_CURRENCY, TIMEZONE, UNIFIED_CURRENCY
from payment.guild_runtime import GuildRuntimeManager, GuildState
from utils import channel_to_text, sanitize_bot_username

logger = get_logger(__name__)

_CHANNEL_MENTION_RE = re.compile(r"^<#(\d+)>$")
_NUMERIC_ID_RE = re.compile(r"^\d+$")
_ASCII_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")


def _make_channel_default_values(channel_id: int | None) -> list[Any]:
    if channel_id is None:
        return []
    default_cls = getattr(discord, "SelectDefaultValue", None)
    default_type = getattr(discord, "SelectDefaultValueType", None)
    if default_cls is not None and default_type is not None:
        return [default_cls(id=int(channel_id), type=default_type.channel)]
    return []


def _parse_channel_arg(raw: str, guild: Any) -> tuple[int | None, str | None]:
    token = (raw or "").strip()
    match = _CHANNEL_MENTION_RE.fullmatch(token)
    if match:
        channel_id = int(match.group(1))
    elif _NUMERIC_ID_RE.fullmatch(token):
        channel_id = int(token)
    else:
        return (
            None,
            f"Invalid channel '{raw}'. Pass a text channel mention like `#payments` or a numeric channel ID.",
        )

    if guild is not None and callable(getattr(guild, "get_channel", None)):
        channel = guild.get_channel(channel_id)
        if channel is None:
            return None, f"Channel '{raw}' was not found in this server."
        ch_type = getattr(channel, "type", None)
        if (
            isinstance(ch_type, discord.ChannelType)
            and ch_type != discord.ChannelType.text
        ):
            return None, f"Channel <#{channel_id}> must be a text channel."

    return channel_id, None


def parse_setup_shorthand(
    content: str, guild: Any
) -> tuple[int, int, str | None] | str | None:
    """Parse `!setup <#payment> [#log] [-CUR]` shorthand arguments.

    Returns:
        - ``None`` when no arguments were provided (triggers interactive ``SetupView``).
        - ``str`` error message when arguments are invalid.
        - ``(payment_channel_id, log_channel_id, currency_or_none)`` when valid.
    """
    tokens = (content or "").strip().split()
    args = tokens[1:] if tokens else []
    if not args:
        return None

    channel_tokens: list[str] = []
    currency: str | None = None

    for tok in args:
        if tok.startswith("-"):
            if currency is not None:
                return "Multiple currency flags specified. Usage: `!setup <#payment> [#log] [-CUR]`"
            code = tok[1:].strip().upper()
            if not code or code not in SUPPORTED_CURRENCY:
                return (
                    f"Unsupported currency '{code or tok}'. "
                    "Use `!currencies` to see valid codes."
                )
            currency = code
        else:
            channel_tokens.append(tok)

    if len(channel_tokens) == 0 or len(channel_tokens) > 2:
        return "Usage: `!setup <#payment> [#log] [-CUR]`"

    payment_ch_id, err = _parse_channel_arg(channel_tokens[0], guild)
    if err is not None or payment_ch_id is None:
        return err or "Invalid payment channel."

    if len(channel_tokens) == 2:
        log_ch_id, log_err = _parse_channel_arg(channel_tokens[1], guild)
        if log_err is not None or log_ch_id is None:
            return log_err or "Invalid log channel."
    else:
        log_ch_id = payment_ch_id

    return payment_ch_id, log_ch_id, currency


class BaseCurrencyModal(discord.ui.Modal):
    """Modal for selecting a server's base currency during `!setup`."""

    currency_input = discord.ui.TextInput(
        label="Base Currency (e.g. HKD, JPY, USD)",
        placeholder=UNIFIED_CURRENCY,
        required=True,
        max_length=10,
    )

    def __init__(self, current_currency: str, *, locked: bool = False) -> None:
        super().__init__(title="Base Currency")
        self.currency: str = (current_currency or UNIFIED_CURRENCY).strip().upper()
        self.locked: bool = locked
        self.submitted: bool = False
        self.error: str | None = None
        self.currency_input.default = self.currency
        self.currency_input.placeholder = self.currency

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = (self.currency_input.value or "").strip().upper()
        if self.locked and raw != self.currency:
            self.error = (
                "Base currency cannot be changed while any server balance is non-zero."
            )
            await interaction.response.send_message(self.error, ephemeral=True)
            self.stop()
            return

        if raw not in SUPPORTED_CURRENCY:
            self.error = (
                f"Unsupported currency '{raw}'. Use `!currencies` to see valid codes."
            )
            await interaction.response.send_message(self.error, ephemeral=True)
            self.stop()
            return

        self.currency = raw
        self.submitted = True
        self.error = None
        if not interaction.response.is_done():
            await interaction.response.defer()
        self.stop()


def _set_channel_select_default(select: Any, channel_id: int | None) -> None:
    if hasattr(select, "default_values"):
        select.default_values = _make_channel_default_values(channel_id)


async def _defer_if_busy(view: Any, interaction: discord.Interaction) -> bool:
    if (
        getattr(view, "_submitting", False)
        or getattr(view, "saved", False)
        or getattr(view, "cancelled", False)
    ):
        if not interaction.response.is_done():
            try:
                await interaction.response.defer()
            except Exception:
                logger.exception("Failed to defer interaction while SetupView is busy")
        return True
    return False


class _PaymentChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, default_channel_id: int | None = None) -> None:
        kwargs: dict[str, Any] = {
            "channel_types": [discord.ChannelType.text],
            "placeholder": "Select Payment channel (required)",
            "min_values": 1,
            "max_values": 1,
            "row": 0,
        }
        defaults = _make_channel_default_values(default_channel_id)
        if defaults:
            kwargs["default_values"] = defaults
        super().__init__(**kwargs)

    async def callback(self, interaction: discord.Interaction) -> None:
        if await _defer_if_busy(self.view, interaction):
            return
        if self.values:
            self.view.payment_channel_id = int(self.values[0].id)
            _set_channel_select_default(self, self.view.payment_channel_id)
            if self.view.log_channel_id is None:
                self.view.log_channel_id = self.view.payment_channel_id
                _set_channel_select_default(
                    self.view.log_select, self.view.log_channel_id
                )
        self.view.update_embed()
        await interaction.response.defer()
        if interaction.message is not None:
            await interaction.message.edit(embed=self.view.embed, view=self.view)


class _LogChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, default_channel_id: int | None = None) -> None:
        kwargs: dict[str, Any] = {
            "channel_types": [discord.ChannelType.text],
            "placeholder": "Select Log channel (optional; defaults to Payment channel)",
            "min_values": 0,
            "max_values": 1,
            "row": 1,
        }
        defaults = _make_channel_default_values(default_channel_id)
        if defaults:
            kwargs["default_values"] = defaults
        super().__init__(**kwargs)

    async def callback(self, interaction: discord.Interaction) -> None:
        if await _defer_if_busy(self.view, interaction):
            return
        if self.values:
            self.view.log_channel_id = int(self.values[0].id)
        else:
            self.view.log_channel_id = self.view.payment_channel_id
        _set_channel_select_default(self, self.view.log_channel_id)
        self.view.update_embed()
        await interaction.response.defer()
        if interaction.message is not None:
            await interaction.message.edit(embed=self.view.embed, view=self.view)


class _QuickAddUserSelect(discord.ui.UserSelect):
    def __init__(self) -> None:
        super().__init__(
            placeholder="Optional: quick-add Discord members as bot users",
            min_values=0,
            max_values=25,
            row=2,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if await _defer_if_busy(self.view, interaction):
            return
        self.view.selected_members = list(self.values)
        self.view.update_embed()
        await interaction.response.defer()
        if interaction.message is not None:
            await interaction.message.edit(embed=self.view.embed, view=self.view)


class _BaseCurrencyButton(discord.ui.Button):
    def __init__(self) -> None:
        super().__init__(label="Base Currency", row=3)

    async def callback(self, interaction: discord.Interaction) -> None:
        if await _defer_if_busy(self.view, interaction):
            return
        if self.view.currency_locked:
            await interaction.response.send_message(
                "Base currency cannot be changed while any server balance is non-zero.",
                ephemeral=True,
            )
            return

        modal = BaseCurrencyModal(self.view.base_currency, locked=False)
        await interaction.response.send_modal(modal)
        await modal.wait()
        if modal.submitted:
            self.view.base_currency = modal.currency
            self.view.update_embed()
            if interaction.message is not None:
                await interaction.message.edit(embed=self.view.embed, view=self.view)


class _SameAsPaymentButton(discord.ui.Button):
    def __init__(self) -> None:
        super().__init__(label="Same as Payment Ch", row=3)

    async def callback(self, interaction: discord.Interaction) -> None:
        if await _defer_if_busy(self.view, interaction):
            return
        self.view.log_channel_id = self.view.payment_channel_id
        _set_channel_select_default(self.view.log_select, self.view.log_channel_id)
        self.view.update_embed()
        await interaction.response.defer()
        if interaction.message is not None:
            await interaction.message.edit(embed=self.view.embed, view=self.view)


class _SaveSetupButton(discord.ui.Button):
    def __init__(self, *, disabled: bool) -> None:
        super().__init__(
            label="Save",
            style=discord.ButtonStyle.primary,
            disabled=disabled,
            row=3,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view._submitting or self.view.saved or self.view.cancelled:
            if not interaction.response.is_done():
                try:
                    await interaction.response.defer()
                except Exception:
                    logger.exception("Failed to defer duplicate setup save click")
            return

        if self.view.payment_channel_id is None:
            await interaction.response.send_message(
                "Please select a Payment channel before saving.", ephemeral=True
            )
            return

        self.view._submitting = True
        try:
            if not interaction.response.is_done():
                await interaction.response.defer()

            now = datetime.now(TIMEZONE)
            quick_add = self.view.build_quick_add_users()
            resolved_log = (
                self.view.log_channel_id
                if self.view.log_channel_id is not None
                else self.view.payment_channel_id
            )

            ok, msg, updated_state = await asyncio.to_thread(
                self.view.runtime_manager.save_setup,
                self.view.guild_state.guild_id,
                payment_channel_id=self.view.payment_channel_id,
                log_channel_id=resolved_log,
                base_currency=self.view.base_currency,
                timestamp=now,
                initial_users=quick_add or None,
            )
            if not ok:
                try:
                    await interaction.followup.send(msg, ephemeral=True)
                except Exception:
                    logger.exception("Failed to send setup error followup")
                return

            self.view.guild_state = updated_state
            self.view.saved = True
            self.view.added_users = dict(quick_add)
            self.view.result_message = msg

            for child in self.view.children:
                child.disabled = True

            extra = ""
            if quick_add:
                added_list = ", ".join(f"`{u}`" for u in quick_add)
                extra = f"\nQuick-added user(s): {added_list}"
            self.view.update_embed(status_note=f"{msg}{extra}")
            self.view.stop()

            target_msg = interaction.message or self.view.message
            if target_msg is not None:
                try:
                    await target_msg.edit(embed=self.view.embed, view=self.view)
                except Exception:
                    logger.exception("Failed to edit SetupView message after save")

            await _write_setup_guild_log(
                self.view.firebase_mgr,
                updated_state,
                channel=interaction.channel,
                entered_by=interaction.user.name,
                cmd=self.view.command_text,
                timestamp=now,
            )
        finally:
            self.view._submitting = False


class _CancelSetupButton(discord.ui.Button):
    def __init__(self) -> None:
        super().__init__(
            label="Cancel",
            style=discord.ButtonStyle.danger,
            row=3,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if await _defer_if_busy(self.view, interaction):
            return
        self.view.cancelled = True
        for child in self.view.children:
            child.disabled = True
        self.view.update_embed(status_note="Setup cancelled.")
        await interaction.response.defer()
        if interaction.message is not None:
            await interaction.message.edit(embed=self.view.embed, view=self.view)
        self.view.stop()


class SetupView(discord.ui.View):
    """Interactive Discord onboarding & reconfiguration view for `!setup` / `!config`."""

    def __init__(
        self,
        owner_id: int,
        runtime_manager: GuildRuntimeManager,
        firebase_mgr: Any,
        guild_state: GuildState,
        *,
        guild: Any,
        command_text: str = "!setup",
    ) -> None:
        super().__init__(timeout=MENU_TIMEOUT)
        self.owner_id = owner_id
        self.runtime_manager = runtime_manager
        self.firebase_mgr = firebase_mgr
        self.guild_state = guild_state
        self.guild = guild
        self.command_text = command_text

        main = guild_state.main_ledger
        self.is_reconfigure: bool = bool(guild_state.setup_complete and main is not None)
        self.payment_channel_id: int | None = (
            main.payment_channel_id if main is not None else None
        )
        self.log_channel_id: int | None = (
            main.log_channel_id if main is not None else None
        )
        self.base_currency: str = (
            main.base_currency if main is not None else UNIFIED_CURRENCY
        )
        self.currency_locked: bool = bool(
            self.is_reconfigure and main is not None and not main.all_balances_zero()
        )
        self.selected_members: list[Any] = []
        self._submitting: bool = False
        self.saved: bool = False
        self.cancelled: bool = False
        self.added_users: dict[str, str] = {}
        self.result_message: str | None = None
        self.message: Any = None

        self.payment_select = _PaymentChannelSelect(self.payment_channel_id)
        self.log_select = _LogChannelSelect(self.log_channel_id)
        self.user_select = _QuickAddUserSelect()
        self.currency_btn = _BaseCurrencyButton()
        self.same_channel_btn = _SameAsPaymentButton()
        self.save_btn = _SaveSetupButton(disabled=self.payment_channel_id is None)
        self.cancel_btn = _CancelSetupButton()

        self.add_item(self.payment_select)
        self.add_item(self.log_select)
        self.add_item(self.user_select)
        self.add_item(self.currency_btn)
        self.add_item(self.same_channel_btn)
        self.add_item(self.save_btn)
        self.add_item(self.cancel_btn)

        self.embed = discord.Embed(
            title="Server Setup (Reconfigure)" if self.is_reconfigure else "Server Setup",
            colour=0xC57CEE,
        )
        self.update_embed()

    def build_quick_add_users(self) -> dict[str, str]:
        """Convert selected Discord members into sanitized unique ``{username: discord_id}``."""
        existing_discord_ids = {
            str(uid) for uid in self.guild_state.users.values() if uid is not None
        }
        allocated_names = set(self.guild_state.users.keys())
        quick_add: dict[str, str] = {}

        for member in self.selected_members:
            uid = str(member.id)
            if uid in existing_discord_ids:
                continue

            display_name = getattr(member, "display_name", None) or ""
            account_name = getattr(member, "name", None) or ""
            cleaned_display = _ASCII_CLEAN_RE.sub("_", display_name.lower()).strip("_")
            raw_source = display_name if cleaned_display else account_name

            username = sanitize_bot_username(
                raw_source,
                allocated_names,
                fallback_suffix=uid[-4:],
            )
            allocated_names.add(username)
            existing_discord_ids.add(uid)
            quick_add[username] = uid

        return quick_add

    def update_embed(self, *, status_note: str | None = None) -> None:
        pay_text = (
            f"<#{self.payment_channel_id}>"
            if self.payment_channel_id is not None
            else "*(not selected — required)*"
        )
        resolved_log = (
            self.log_channel_id
            if self.log_channel_id is not None
            else self.payment_channel_id
        )
        if resolved_log is None:
            log_text = "*(defaults to payment channel)*"
        elif resolved_log == self.payment_channel_id:
            log_text = f"<#{resolved_log}> *(same as payment channel)*"
        else:
            log_text = f"<#{resolved_log}>"

        cur_text = self.base_currency
        if self.currency_locked:
            cur_text += " *(locked — settle all server balances to $0 to change)*"

        lines = [
            f"**Payment channel:** {pay_text}",
            f"**Log channel:** {log_text}",
            f"**Base currency:** {cur_text}",
        ]
        if self.selected_members:
            lines.append(
                f"**Quick-add members selected:** {len(self.selected_members)} "
                "(already-linked users will be skipped)"
            )
        if status_note:
            lines.append("")
            lines.append(status_note)

        self.embed.description = "\n".join(lines)
        if not self.saved and not self.cancelled:
            self.save_btn.disabled = self.payment_channel_id is None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "You can't interrupt other users!", ephemeral=True
            )
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                logger.exception("Failed to disable SetupView on timeout")
        self.stop()


def _channel_label(channel: Any, guild_state: GuildState) -> str:
    main_pay_id = (
        guild_state.main_ledger.payment_channel_id
        if guild_state.main_ledger is not None
        else None
    )
    group_pay_ids = tuple(
        g.payment_channel_id
        for g in guild_state.groups.values()
        if g.payment_channel_id is not None
    )
    return channel_to_text(
        channel,
        main_payment_channel_id=main_pay_id,
        group_payment_channel_ids=group_pay_ids,
    )


async def _write_setup_guild_log(
    firebase_mgr: Any,
    guild_state: GuildState,
    *,
    channel: Any,
    entered_by: str,
    cmd: str,
    timestamp: datetime,
) -> None:
    if firebase_mgr is None:
        return
    try:
        label = _channel_label(channel, guild_state)
        channel_id = int(getattr(channel, "id", 0))
        await asyncio.to_thread(
            firebase_mgr.write_guild_log,
            guild_state.guild_id,
            "manage",
            label,
            channel_id,
            entered_by,
            cmd,
            timestamp,
            ledger_id="main",
            ledger_name="server",
        )
    except Exception:
        logger.exception("Failed to write setup guild log for guild %s", guild_state.guild_id)


async def handle_setup_command(
    ctx: Any,
    runtime_manager: GuildRuntimeManager,
    firebase_mgr: Any,
) -> None:
    """Handle `!setup` / `!config` via shorthand arguments or interactive ``SetupView``."""
    guild_id = str(ctx.guild.id)
    guild_state = await asyncio.to_thread(runtime_manager.get_guild, guild_id)
    parsed = parse_setup_shorthand(ctx.message.content, ctx.guild)

    if isinstance(parsed, str):
        await ctx.send(parsed)
        return

    if parsed is not None:
        pay_ch_id, log_ch_id, cur_or_none = parsed
        if cur_or_none is not None:
            base_currency = cur_or_none
        elif guild_state.setup_complete and guild_state.main_ledger is not None:
            base_currency = guild_state.main_ledger.base_currency
        else:
            base_currency = UNIFIED_CURRENCY

        now = datetime.now(TIMEZONE)
        ok, msg, updated_state = await asyncio.to_thread(
            runtime_manager.save_setup,
            guild_id,
            payment_channel_id=pay_ch_id,
            log_channel_id=log_ch_id,
            base_currency=base_currency,
            timestamp=now,
        )
        await ctx.send(msg)
        if ok:
            await _write_setup_guild_log(
                firebase_mgr,
                updated_state,
                channel=ctx.channel,
                entered_by=ctx.author.name,
                cmd=ctx.message.content,
                timestamp=now,
            )
        return

    view = SetupView(
        ctx.author.id,
        runtime_manager,
        firebase_mgr,
        guild_state,
        guild=ctx.guild,
        command_text=ctx.message.content,
    )
    msg = await ctx.send(embed=view.embed, view=view)
    view.message = msg
