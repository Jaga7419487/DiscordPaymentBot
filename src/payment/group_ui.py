from __future__ import annotations

import asyncio
from datetime import datetime
import re
from typing import Any

import discord

from config_logger import get_logger
from constants import MENU_TIMEOUT, SUPPORTED_CURRENCY, TIMEZONE, UNIFIED_CURRENCY
from payment.guild_runtime import _UNSET, GuildRuntimeManager, GuildState
from payment.ledger import PaymentLedger
from utils import B, channel_to_text, is_valid_group_name

logger = get_logger(__name__)

_NOT_SET_UP_MSG = (
    "This server is not set up yet. A server admin (Manage Server or Administrator) "
    "should run !setup first."
)
_CHANNEL_MENTION_RE = re.compile(r"^<#(\d+)>$")
_NUMERIC_ID_RE = re.compile(r"^\d+$")
_MAX_DISCORD_MSG_LEN = 2000


def _truncate_discord_msg(text: str, limit: int = _MAX_DISCORD_MSG_LEN) -> str:
    if len(text) <= limit:
        return text
    suffix = "\n...(truncated)"
    return text[: limit - len(suffix)] + suffix


def _make_channel_default_values(channel_id: int | None) -> list[Any]:
    if channel_id is None:
        return []
    default_cls = getattr(discord, "SelectDefaultValue", None)
    default_type = getattr(discord, "SelectDefaultValueType", None)
    if default_cls is not None and default_type is not None:
        return [default_cls(id=int(channel_id), type=default_type.channel)]
    return []


def _unlinked_message(guild_state: GuildState) -> str:
    main_pay_id = (
        guild_state.main_ledger.payment_channel_id
        if guild_state.main_ledger is not None
        else None
    )
    channel_hint = (
        f"<#{main_pay_id}>" if main_pay_id is not None else "the main payment channel"
    )
    return (
        f"Your Discord account is not linked to a bot user yet. "
        f"Ask or run !link <name> @yourself in {channel_hint}."
    )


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
            f"Invalid channel '{raw}'. Pass a text channel mention like `#trip` or a numeric channel ID.",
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


def _parse_member_tokens(tokens: list[str]) -> list[str]:
    joined = ",".join(tokens)
    return list(
        dict.fromkeys(
            part.strip().lower()
            for part in re.split(r"[,\s]+", joined)
            if part.strip()
        )
    )


async def _write_guild_log_safe(
    firebase_mgr: Any,
    guild_state: GuildState,
    *,
    log_type: str,
    channel: Any,
    entered_by: str,
    cmd: str,
    timestamp: datetime,
    ledger_id: str,
    ledger_name: str,
) -> None:
    if firebase_mgr is None:
        return
    try:
        label = _channel_label(channel, guild_state)
        channel_id = int(getattr(channel, "id", 0))
        await asyncio.to_thread(
            firebase_mgr.write_guild_log,
            guild_state.guild_id,
            log_type,
            label,
            channel_id,
            entered_by,
            cmd,
            timestamp,
            ledger_id=ledger_id,
            ledger_name=ledger_name,
        )
    except Exception:
        logger.exception(
            "Failed to write guild log for guild=%s ledger=%s",
            guild_state.guild_id,
            ledger_id,
        )


async def _send_audit_notice(
    bot: Any, channel_id: int | None, text: str
) -> None:
    if bot is None or channel_id is None:
        return
    try:
        channel = bot.get_channel(channel_id)
        if channel is None and hasattr(bot, "fetch_channel"):
            channel = await bot.fetch_channel(channel_id)
        if channel is not None:
            await channel.send(text)
    except Exception:
        logger.exception(
            "Failed to send group audit notice to channel %s", channel_id
        )


class GroupMetaModal(discord.ui.Modal):
    """Modal for editing a custom group's name and base currency."""

    name_input = discord.ui.TextInput(
        label="Group Name",
        placeholder="e.g. japan (lowercase letters, numbers, _ or -)",
        required=True,
        max_length=32,
    )
    currency_input = discord.ui.TextInput(
        label="Base Currency (optional)",
        placeholder=UNIFIED_CURRENCY,
        required=False,
        max_length=10,
    )

    def __init__(
        self,
        name: str = "",
        currency: str = UNIFIED_CURRENCY,
        *,
        currency_locked: bool = False,
        title: str = "Group details",
    ) -> None:
        super().__init__(title=title)
        self.group_name: str = (name or "").strip().lower()
        self.default_currency: str = (currency or UNIFIED_CURRENCY).strip().upper()
        self.currency: str = self.default_currency
        self.currency_locked: bool = currency_locked
        self.submitted: bool = False
        self.error: str | None = None

        if self.group_name:
            self.name_input.default = self.group_name
        self.currency_input.placeholder = self.default_currency
        self.currency_input.default = self.default_currency

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_name = (self.name_input.value or "").strip().lower()
        if not is_valid_group_name(raw_name):
            self.error = (
                f"Invalid or reserved group name '{self.name_input.value}'. "
                "Use 1-32 lowercase letters, numbers, '_' or '-' (cannot be a reserved name)."
            )
            await interaction.response.send_message(self.error, ephemeral=True)
            self.stop()
            return

        raw_cur = (self.currency_input.value or "").strip().upper()
        resolved_cur = raw_cur if raw_cur else self.default_currency

        if self.currency_locked and resolved_cur != self.default_currency:
            self.error = (
                "Base currency cannot be changed while any balance in the group is non-zero."
            )
            await interaction.response.send_message(self.error, ephemeral=True)
            self.stop()
            return

        if resolved_cur not in SUPPORTED_CURRENCY:
            self.error = (
                f"Unsupported currency '{resolved_cur}'. "
                "Use `!currencies` to see valid codes."
            )
            await interaction.response.send_message(self.error, ephemeral=True)
            self.stop()
            return

        self.group_name = raw_name
        self.currency = resolved_cur
        self.submitted = True
        self.error = None
        if not interaction.response.is_done():
            await interaction.response.defer()
        self.stop()


async def _defer_if_busy(view: Any, interaction: discord.Interaction) -> bool:
    if (
        getattr(view, "_submitting", False)
        or getattr(view, "saved", False)
        or getattr(view, "created", False)
        or getattr(view, "cancelled", False)
    ):
        if not interaction.response.is_done():
            try:
                await interaction.response.defer()
            except Exception:
                logger.exception("Failed to defer interaction while group view is busy")
        return True
    return False


class _GroupMemberSelect(discord.ui.Select):
    def __init__(
        self,
        users: list[str],
        selected: set[str],
        *,
        placeholder: str,
    ) -> None:
        options = [
            discord.SelectOption(label=u, value=u, default=(u in selected))
            for u in users[:25]
        ]
        super().__init__(
            options=options,
            placeholder=placeholder,
            min_values=1,
            max_values=max(1, len(options)),
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if await _defer_if_busy(self.view, interaction):
            return
        self.view.selected_members = list(dict.fromkeys(self.values))
        for opt in self.options:
            opt.default = opt.value in self.view.selected_members
        self.view.update_embed()
        await interaction.response.defer()
        if interaction.message is not None:
            await interaction.message.edit(embed=self.view.embed, view=self.view)


def _set_channel_select_default(select: Any, channel_id: int | None) -> None:
    if hasattr(select, "default_values"):
        select.default_values = _make_channel_default_values(channel_id)


class _GroupPaymentChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, default_channel_id: int | None = None) -> None:
        kwargs: dict[str, Any] = {
            "channel_types": [discord.ChannelType.text],
            "placeholder": "Optional: linked payment channel",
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
        self.view.payment_channel_id = (
            int(self.values[0].id) if self.values else None
        )
        _set_channel_select_default(self, self.view.payment_channel_id)
        self.view.update_embed()
        await interaction.response.defer()
        if interaction.message is not None:
            await interaction.message.edit(embed=self.view.embed, view=self.view)


class _GroupLogChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, default_channel_id: int | None = None) -> None:
        kwargs: dict[str, Any] = {
            "channel_types": [discord.ChannelType.text],
            "placeholder": "Optional: linked log channel",
            "min_values": 0,
            "max_values": 1,
            "row": 2,
        }
        defaults = _make_channel_default_values(default_channel_id)
        if defaults:
            kwargs["default_values"] = defaults
        super().__init__(**kwargs)

    async def callback(self, interaction: discord.Interaction) -> None:
        if await _defer_if_busy(self.view, interaction):
            return
        self.view.log_channel_id = (
            int(self.values[0].id) if self.values else None
        )
        _set_channel_select_default(self, self.view.log_channel_id)
        self.view.update_embed()
        await interaction.response.defer()
        if interaction.message is not None:
            await interaction.message.edit(embed=self.view.embed, view=self.view)


class _GroupCreateMetaButton(discord.ui.Button):
    def __init__(self) -> None:
        super().__init__(label="Name & Currency", row=3)

    async def callback(self, interaction: discord.Interaction) -> None:
        if await _defer_if_busy(self.view, interaction):
            return
        modal = GroupMetaModal(
            name=self.view.group_name,
            currency=self.view.base_currency,
            currency_locked=False,
            title="Create group",
        )
        await interaction.response.send_modal(modal)
        await modal.wait()
        if modal.submitted:
            self.view.group_name = modal.group_name
            self.view.base_currency = modal.currency
            self.view.update_embed()
            if interaction.message is not None:
                await interaction.message.edit(embed=self.view.embed, view=self.view)


class _ClearChannelsButton(discord.ui.Button):
    def __init__(self) -> None:
        super().__init__(label="Clear Channels", row=3)

    async def callback(self, interaction: discord.Interaction) -> None:
        if await _defer_if_busy(self.view, interaction):
            return
        self.view.payment_channel_id = None
        self.view.log_channel_id = None
        _set_channel_select_default(self.view.payment_select, None)
        _set_channel_select_default(self.view.log_select, None)
        self.view.update_embed()
        await interaction.response.defer()
        if interaction.message is not None:
            await interaction.message.edit(embed=self.view.embed, view=self.view)


class _CreateGroupSubmitButton(discord.ui.Button):
    def __init__(self, *, disabled: bool) -> None:
        super().__init__(
            label="Create",
            style=discord.ButtonStyle.primary,
            disabled=disabled,
            row=3,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view._submitting or self.view.created or self.view.cancelled:
            if not interaction.response.is_done():
                try:
                    await interaction.response.defer()
                except Exception:
                    logger.exception("Failed to defer duplicate group create click")
            return

        if not self.view.group_name:
            await interaction.response.send_message(
                "Please set a group name first using **Name & Currency**.",
                ephemeral=True,
            )
            return

        self.view._submitting = True
        try:
            if not interaction.response.is_done():
                await interaction.response.defer()

            now = datetime.now(TIMEZONE)
            members = list(
                dict.fromkeys([*self.view.selected_members, self.view.creator_username])
            )
            ok, msg, ledger = await asyncio.to_thread(
                self.view.runtime_manager.create_group,
                self.view.guild_state.guild_id,
                creator_username=self.view.creator_username,
                name=self.view.group_name,
                members=members,
                base_currency=self.view.base_currency,
                payment_channel_id=self.view.payment_channel_id,
                log_channel_id=self.view.log_channel_id,
                timestamp=now,
            )
            if not ok or ledger is None:
                try:
                    await interaction.followup.send(msg, ephemeral=True)
                except Exception:
                    logger.exception("Failed to send group create error followup")
                return

            self.view.created = True
            self.view.created_group = ledger
            self.view.result_message = msg
            for child in self.view.children:
                child.disabled = True
            self.view.update_embed(status_note=msg)
            self.view.stop()

            target_msg = interaction.message or self.view.message
            if target_msg is not None:
                try:
                    await target_msg.edit(embed=self.view.embed, view=self.view)
                except Exception:
                    logger.exception("Failed to edit GroupCreateView message after create")

            await _write_guild_log_safe(
                self.view.firebase_mgr,
                self.view.guild_state,
                log_type="manage",
                channel=interaction.channel,
                entered_by=interaction.user.name,
                cmd=self.view.command_text,
                timestamp=now,
                ledger_id=ledger.ledger_id,
                ledger_name=ledger.name,
            )
            effective_log_ch = self.view.guild_state.get_log_channel_id(ledger.ledger_id)
            await _send_audit_notice(
                self.view.bot,
                effective_log_ch,
                f"[{ledger.name}] {interaction.user.name} created group '{ledger.name}' "
                f"({ledger.base_currency}) with members: {', '.join(ledger.users)}.",
            )
        finally:
            self.view._submitting = False


class _CancelGroupViewButton(discord.ui.Button):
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
        self.view.update_embed(status_note="Cancelled.")
        await interaction.response.defer()
        if interaction.message is not None:
            await interaction.message.edit(embed=self.view.embed, view=self.view)
        self.view.stop()


class GroupCreateView(discord.ui.View):
    """Interactive Discord view for `!group create`."""

    def __init__(
        self,
        owner_id: int,
        creator_username: str,
        guild_state: GuildState,
        runtime_manager: GuildRuntimeManager,
        *,
        existing_users: list[str],
        firebase_mgr: Any = None,
        bot: Any = None,
        command_text: str = "!group create",
    ) -> None:
        super().__init__(timeout=MENU_TIMEOUT)
        self.owner_id = owner_id
        self.creator_username = creator_username
        self.guild_state = guild_state
        self.runtime_manager = runtime_manager
        self.firebase_mgr = firebase_mgr
        self.bot = bot
        self.command_text = command_text

        self.existing_users: list[str] = list(dict.fromkeys(existing_users))
        self.members_overflow: bool = len(self.existing_users) > 25
        self.group_name: str = ""
        self.base_currency: str = (
            guild_state.main_ledger.base_currency
            if guild_state.main_ledger is not None
            else UNIFIED_CURRENCY
        )
        self.selected_members: list[str] = [creator_username]
        self.payment_channel_id: int | None = None
        self.log_channel_id: int | None = None

        self._submitting: bool = False
        self.created: bool = False
        self.cancelled: bool = False
        self.created_group: PaymentLedger | None = None
        self.result_message: str | None = None
        self.message: Any = None

        self.member_select: _GroupMemberSelect | None = None
        if 0 < len(self.existing_users) <= 25:
            self.member_select = _GroupMemberSelect(
                self.existing_users,
                {creator_username},
                placeholder="Select group members (creator auto-included)",
            )
            self.add_item(self.member_select)

        self.payment_select = _GroupPaymentChannelSelect()
        self.log_select = _GroupLogChannelSelect()
        self.meta_btn = _GroupCreateMetaButton()
        self.clear_channels_btn = _ClearChannelsButton()
        self.create_btn = _CreateGroupSubmitButton(disabled=True)
        self.cancel_btn = _CancelGroupViewButton()

        self.add_item(self.payment_select)
        self.add_item(self.log_select)
        self.add_item(self.meta_btn)
        self.add_item(self.clear_channels_btn)
        self.add_item(self.create_btn)
        self.add_item(self.cancel_btn)

        self.embed = discord.Embed(title="Create Custom Group", colour=0xC57CEE)
        self.update_embed()

    def update_embed(self, *, status_note: str | None = None) -> None:
        name_text = (
            B(self.group_name)
            if self.group_name
            else "*(not set — click Name & Currency)*"
        )
        pay_text = (
            f"<#{self.payment_channel_id}>"
            if self.payment_channel_id is not None
            else "*(inherits server payment channel)*"
        )
        log_text = (
            f"<#{self.log_channel_id}>"
            if self.log_channel_id is not None
            else "*(inherits server log channel)*"
        )
        effective_members = list(
            dict.fromkeys([*self.selected_members, self.creator_username])
        )
        lines = [
            f"**Name:** {name_text}",
            f"**Base currency:** {self.base_currency}",
            f"**Members ({len(effective_members)}):** {', '.join(effective_members)}",
            f"**Payment channel:** {pay_text}",
            f"**Log channel:** {log_text}",
        ]
        if self.members_overflow:
            lines.append("")
            lines.append(
                "This server has more than 25 users, so the member dropdown is omitted. "
                "Use `!group create <name> <u1,u2,...> [-CUR]` or add members afterward "
                "with `!group add <name> <u1,u2,...>`."
            )
        if status_note:
            lines.append("")
            lines.append(status_note)

        self.embed.description = "\n".join(lines)
        if not self.created and not self.cancelled:
            self.create_btn.disabled = not bool(self.group_name)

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
                logger.exception("Failed to disable GroupCreateView on timeout")
        self.stop()


class _GroupEditMetaButton(discord.ui.Button):
    def __init__(self) -> None:
        super().__init__(label="Rename / Currency", row=3)

    async def callback(self, interaction: discord.Interaction) -> None:
        if await _defer_if_busy(self.view, interaction):
            return
        modal = GroupMetaModal(
            name=self.view.group_name,
            currency=self.view.base_currency,
            currency_locked=self.view.currency_locked,
            title="Edit group details",
        )
        await interaction.response.send_modal(modal)
        await modal.wait()
        if modal.submitted:
            self.view.group_name = modal.group_name
            self.view.base_currency = modal.currency
            self.view.update_embed()
            if interaction.message is not None:
                await interaction.message.edit(embed=self.view.embed, view=self.view)


class _SaveGroupEditButton(discord.ui.Button):
    def __init__(self) -> None:
        super().__init__(
            label="Save",
            style=discord.ButtonStyle.primary,
            row=3,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view._submitting or self.view.saved or self.view.cancelled:
            if not interaction.response.is_done():
                try:
                    await interaction.response.defer()
                except Exception:
                    logger.exception("Failed to defer duplicate group edit click")
            return

        self.view._submitting = True
        try:
            if not interaction.response.is_done():
                await interaction.response.defer()

            live_group = self.view.guild_state.groups.get(self.view.group.ledger_id)
            caller_name = self.view.guild_state.get_username_by_discord_id(
                interaction.user.id
            )
            if (
                live_group is None
                or caller_name is None
                or not live_group.has_member(caller_name)
            ):
                refusal_msg = (
                    "This group no longer exists."
                    if live_group is None
                    else f"You are no longer a member of group '{live_group.name}'."
                )
                for child in self.view.children:
                    child.disabled = True
                self.view.update_embed(status_note=refusal_msg)
                self.view.stop()

                target_msg = interaction.message or self.view.message
                if target_msg is not None:
                    try:
                        await target_msg.edit(embed=self.view.embed, view=self.view)
                    except Exception:
                        logger.exception(
                            "Failed to edit GroupEditView message after authorization refusal"
                        )
                try:
                    await interaction.followup.send(refusal_msg, ephemeral=True)
                except Exception:
                    logger.exception(
                        "Failed to send group edit authorization refusal followup"
                    )
                return

            now = datetime.now(TIMEZONE)
            new_members = (
                None if self.view.members_overflow else list(self.view.selected_members)
            )
            ok, msg = await asyncio.to_thread(
                self.view.runtime_manager.edit_group,
                self.view.guild_state.guild_id,
                self.view.group.ledger_id,
                new_name=self.view.group_name,
                new_members=new_members,
                new_base_currency=self.view.base_currency,
                payment_channel_id=self.view.payment_channel_id,
                log_channel_id=self.view.log_channel_id,
                timestamp=now,
            )
            if not ok:
                try:
                    await interaction.followup.send(msg, ephemeral=True)
                except Exception:
                    logger.exception("Failed to send group edit error followup")
                return

            self.view.saved = True
            self.view.result_message = msg
            for child in self.view.children:
                child.disabled = True
            self.view.update_embed(status_note=msg)
            self.view.stop()

            target_msg = interaction.message or self.view.message
            if target_msg is not None:
                try:
                    await target_msg.edit(embed=self.view.embed, view=self.view)
                except Exception:
                    logger.exception("Failed to edit GroupEditView message after save")

            await _write_guild_log_safe(
                self.view.firebase_mgr,
                self.view.guild_state,
                log_type="manage",
                channel=interaction.channel,
                entered_by=interaction.user.name,
                cmd=self.view.command_text,
                timestamp=now,
                ledger_id=self.view.group.ledger_id,
                ledger_name=self.view.group.name,
            )
            effective_log_ch = self.view.guild_state.get_log_channel_id(
                self.view.group.ledger_id
            )
            await _send_audit_notice(
                self.view.bot,
                effective_log_ch,
                f"[{self.view.group.name}] {interaction.user.name} updated group "
                f"'{self.view.group.name}' ({self.view.group.base_currency}).",
            )
        finally:
            self.view._submitting = False


class GroupEditView(discord.ui.View):
    """Interactive Discord view for `!group edit <name>`."""

    def __init__(
        self,
        owner_id: int,
        group: PaymentLedger,
        guild_state: GuildState,
        runtime_manager: GuildRuntimeManager,
        *,
        firebase_mgr: Any = None,
        bot: Any = None,
        command_text: str | None = None,
    ) -> None:
        super().__init__(timeout=MENU_TIMEOUT)
        self.owner_id = owner_id
        self.group = group
        self.guild_state = guild_state
        self.runtime_manager = runtime_manager
        self.firebase_mgr = firebase_mgr
        self.bot = bot
        self.command_text = command_text or f"!group edit {group.name}"

        all_users = sorted(guild_state.users.keys())
        self.members_overflow: bool = len(all_users) > 25
        self.group_name: str = group.name
        self.base_currency: str = group.base_currency
        self.currency_locked: bool = not group.all_balances_zero()
        self.selected_members: list[str] = list(group.users)
        self.payment_channel_id: int | None = group.payment_channel_id
        self.log_channel_id: int | None = group.log_channel_id

        self._submitting: bool = False
        self.saved: bool = False
        self.cancelled: bool = False
        self.result_message: str | None = None
        self.message: Any = None

        self.member_select: _GroupMemberSelect | None = None
        if 0 < len(all_users) <= 25:
            self.member_select = _GroupMemberSelect(
                all_users,
                set(group.users),
                placeholder="Select group members",
            )
            self.add_item(self.member_select)

        self.payment_select = _GroupPaymentChannelSelect(self.payment_channel_id)
        self.log_select = _GroupLogChannelSelect(self.log_channel_id)
        self.meta_btn = _GroupEditMetaButton()
        self.clear_channels_btn = _ClearChannelsButton()
        self.save_btn = _SaveGroupEditButton()
        self.cancel_btn = _CancelGroupViewButton()

        self.add_item(self.payment_select)
        self.add_item(self.log_select)
        self.add_item(self.meta_btn)
        self.add_item(self.clear_channels_btn)
        self.add_item(self.save_btn)
        self.add_item(self.cancel_btn)

        self.embed = discord.Embed(
            title=f"Edit Group: {group.name}", colour=0xC57CEE
        )
        self.update_embed()

    def update_embed(self, *, status_note: str | None = None) -> None:
        pay_text = (
            f"<#{self.payment_channel_id}>"
            if self.payment_channel_id is not None
            else "*(inherits server payment channel)*"
        )
        log_text = (
            f"<#{self.log_channel_id}>"
            if self.log_channel_id is not None
            else "*(inherits server log channel)*"
        )
        cur_text = self.base_currency
        if self.currency_locked:
            cur_text += " *(locked — settle all balances to $0 to change)*"

        lines = [
            f"**Name:** {B(self.group_name)}",
            f"**Base currency:** {cur_text}",
            f"**Members ({len(self.selected_members)}):** {', '.join(self.selected_members)}",
            f"**Payment channel:** {pay_text}",
            f"**Log channel:** {log_text}",
        ]
        if self.members_overflow:
            lines.append("")
            lines.append(
                "This server has more than 25 users, so the member dropdown is omitted. "
                "Use `!group add <name> <u1,u2,...>` and `!group remove <name> <u1,u2,...>` "
                "to manage membership."
            )
        if status_note:
            lines.append("")
            lines.append(status_note)

        self.embed.title = f"Edit Group: {self.group_name}"
        self.embed.description = "\n".join(lines)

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
                logger.exception("Failed to disable GroupEditView on timeout")
        self.stop()


def _format_caller_balance(balance: float, base_currency: str) -> str:
    if balance == 0.0:
        return f"$0 {base_currency}"
    if balance > 0:
        return f"receive ${balance} {base_currency}"
    return f"pay ${-balance} {base_currency}"


async def handle_groups_command(
    ctx: Any,
    runtime_manager: GuildRuntimeManager,
    firebase_mgr: Any,
) -> None:
    """List custom groups that the linked caller belongs to; logs under `ledger_id='main'`."""
    guild_id = str(ctx.guild.id)
    guild_state = await asyncio.to_thread(runtime_manager.get_guild, guild_id)
    if not guild_state.setup_complete or guild_state.main_ledger is None:
        await ctx.send(_NOT_SET_UP_MSG)
        return

    caller_name = guild_state.get_username_by_discord_id(ctx.author.id)
    if caller_name is None:
        await ctx.send(_unlinked_message(guild_state))
        return

    groups = guild_state.get_user_groups(caller_name)
    if not groups:
        reply = (
            "You are not a member of any custom groups yet. "
            "Use `!group create` to create one."
        )
    else:
        lines = [f"### Your Groups ({len(groups)})"]
        for group in groups:
            member_count = len(group.users)
            member_word = "member" if member_count == 1 else "members"
            chan_parts: list[str] = []
            if group.payment_channel_id is not None:
                chan_parts.append(f"pay: <#{group.payment_channel_id}>")
            if group.log_channel_id is not None:
                chan_parts.append(f"log: <#{group.log_channel_id}>")
            chan_segment = f" · {', '.join(chan_parts)}" if chan_parts else ""
            bal_text = _format_caller_balance(
                group.member_balance(caller_name), group.base_currency
            )
            lines.append(
                f"- {B(group.name)} ({group.base_currency}) · "
                f"{member_count} {member_word}{chan_segment} · your balance: {bal_text}"
            )
        reply = _truncate_discord_msg("\n".join(lines))

    await ctx.send(reply)
    await _write_guild_log_safe(
        firebase_mgr,
        guild_state,
        log_type="read",
        channel=ctx.channel,
        entered_by=ctx.author.name,
        cmd=ctx.message.content,
        timestamp=datetime.now(TIMEZONE),
        ledger_id="main",
        ledger_name="server",
    )


def _resolve_member_group(
    guild_state: GuildState,
    caller_name: str,
    raw_name: str,
) -> tuple[PaymentLedger | None, str | None]:
    target = (raw_name or "").strip().lower()
    group = guild_state.get_group_by_name(target)
    if group is None:
        return None, f"Group '{target}' not found."
    if not group.has_member(caller_name):
        return None, f"You are not a member of group '{group.name}'."
    return group, None


def _parse_group_create_args(
    rest: list[str],
) -> tuple[str, list[str], str | None, str | None]:
    """Parse `<name> [u1,u2,...] [-CUR]` into ``(name, members, currency_or_none, error)``."""
    name = rest[0]
    member_tokens: list[str] = []
    currency: str | None = None

    for tok in rest[1:]:
        if tok.startswith("-"):
            if currency is not None:
                return (
                    "",
                    [],
                    None,
                    "Multiple currency flags specified. Usage: `!group create <name> [u1,u2,...] [-CUR]`",
                )
            code = tok[1:].strip().upper()
            if not code:
                return (
                    "",
                    [],
                    None,
                    "Invalid currency flag '-'. Usage: `!group create <name> [u1,u2,...] [-CUR]`",
                )
            currency = code
        else:
            member_tokens.append(tok)

    members = _parse_member_tokens(member_tokens) if member_tokens else []
    return name, members, currency, None


async def handle_group_command(
    bot: Any,
    ctx: Any,
    runtime_manager: GuildRuntimeManager,
    firebase_mgr: Any,
) -> None:
    """Dispatch `!group` / `!g` subcommands with strict membership checks and per-group logging."""
    guild_id = str(ctx.guild.id)
    guild_state = await asyncio.to_thread(runtime_manager.get_guild, guild_id)
    if not guild_state.setup_complete or guild_state.main_ledger is None:
        await ctx.send(_NOT_SET_UP_MSG)
        return

    caller_name = guild_state.get_username_by_discord_id(ctx.author.id)
    if caller_name is None:
        await ctx.send(_unlinked_message(guild_state))
        return

    parts = (ctx.message.content or "").strip().split()
    args = parts[1:] if parts else []
    if not args or args[0].lower() == "list":
        await handle_groups_command(ctx, runtime_manager, firebase_mgr)
        return

    sub = args[0].lower()
    rest = args[1:]
    now = datetime.now(TIMEZONE)

    if sub == "create":
        if not rest:
            view = GroupCreateView(
                ctx.author.id,
                caller_name,
                guild_state,
                runtime_manager,
                existing_users=sorted(guild_state.users.keys()),
                firebase_mgr=firebase_mgr,
                bot=bot,
                command_text=ctx.message.content,
            )
            msg = await ctx.send(embed=view.embed, view=view)
            view.message = msg
            return

        name, members, currency, parse_err = _parse_group_create_args(rest)
        if parse_err is not None:
            await ctx.send(parse_err)
            return

        ok, msg, group = await asyncio.to_thread(
            runtime_manager.create_group,
            guild_id,
            creator_username=caller_name,
            name=name,
            members=members,
            base_currency=currency,
            timestamp=now,
        )
        await ctx.send(msg)
        if ok and group is not None:
            await _write_guild_log_safe(
                firebase_mgr,
                guild_state,
                log_type="manage",
                channel=ctx.channel,
                entered_by=ctx.author.name,
                cmd=ctx.message.content,
                timestamp=now,
                ledger_id=group.ledger_id,
                ledger_name=group.name,
            )
            effective_log_ch = guild_state.get_log_channel_id(group.ledger_id)
            await _send_audit_notice(
                bot,
                effective_log_ch,
                f"[{group.name}] {ctx.author.name} created group '{group.name}' "
                f"({group.base_currency}) with members: {', '.join(group.users)}.",
            )
        return

    if sub == "info":
        if len(rest) < 1:
            await ctx.send("Usage: `!group info <name>`")
            return
        group, err = _resolve_member_group(guild_state, caller_name, rest[0])
        if err is not None or group is None:
            await ctx.send(err or "Group not found.")
            return

        pay_text = (
            f"<#{group.payment_channel_id}>"
            if group.payment_channel_id is not None
            else "(inherits server payment channel)"
        )
        log_text = (
            f"<#{group.log_channel_id}>"
            if group.log_channel_id is not None
            else "(inherits server log channel)"
        )
        member_lines: list[str] = []
        for member in sorted(group.users):
            did = guild_state.users.get(member)
            link_text = f"<@{did}>" if did else "*(unlinked)*"
            member_lines.append(f"- {B(member)}: {link_text}")

        balances_text = group.format_records(
            author_id=ctx.author.id,
            user_discord_map=guild_state.users,
        )
        reply = "\n".join(
            [
                f"### Group Info: {group.name} ({group.base_currency})",
                f"**Payment channel:** {pay_text}",
                f"**Log channel:** {log_text}",
                f"**Members ({len(group.users)}):**",
                *member_lines,
                "",
                balances_text,
            ]
        )
        await ctx.send(_truncate_discord_msg(reply))
        await _write_guild_log_safe(
            firebase_mgr,
            guild_state,
            log_type="read",
            channel=ctx.channel,
            entered_by=ctx.author.name,
            cmd=ctx.message.content,
            timestamp=now,
            ledger_id=group.ledger_id,
            ledger_name=group.name,
        )
        return

    if sub == "edit":
        if len(rest) < 1:
            await ctx.send("Usage: `!group edit <name>`")
            return
        group, err = _resolve_member_group(guild_state, caller_name, rest[0])
        if err is not None or group is None:
            await ctx.send(err or "Group not found.")
            return

        view = GroupEditView(
            ctx.author.id,
            group,
            guild_state,
            runtime_manager,
            firebase_mgr=firebase_mgr,
            bot=bot,
            command_text=ctx.message.content,
        )
        msg = await ctx.send(embed=view.embed, view=view)
        view.message = msg
        return

    if sub == "add":
        if len(rest) < 2:
            await ctx.send("Usage: `!group add <name> <u1,u2,...>`")
            return
        group, err = _resolve_member_group(guild_state, caller_name, rest[0])
        if err is not None or group is None:
            await ctx.send(err or "Group not found.")
            return

        to_add = _parse_member_tokens(rest[1:])
        if not to_add:
            await ctx.send("Usage: `!group add <name> <u1,u2,...>`")
            return

        actually_added = [u for u in to_add if not group.has_member(u)]
        new_members = list(dict.fromkeys([*group.users, *to_add]))
        ok, msg = await asyncio.to_thread(
            runtime_manager.edit_group,
            guild_id,
            group.ledger_id,
            new_members=new_members,
            timestamp=now,
        )
        await ctx.send(msg)
        if ok:
            await _write_guild_log_safe(
                firebase_mgr,
                guild_state,
                log_type="manage",
                channel=ctx.channel,
                entered_by=ctx.author.name,
                cmd=ctx.message.content,
                timestamp=now,
                ledger_id=group.ledger_id,
                ledger_name=group.name,
            )
            effective_log_ch = guild_state.get_log_channel_id(group.ledger_id)
            audit_text = (
                f"[{group.name}] {ctx.author.name} added member(s) "
                f"{', '.join(actually_added)} to group '{group.name}'."
                if actually_added
                else f"[{group.name}] {ctx.author.name} ran !group add for "
                f"'{group.name}' (no new members added)."
            )
            await _send_audit_notice(
                bot,
                effective_log_ch,
                audit_text,
            )
        return

    if sub == "remove":
        if len(rest) < 2:
            await ctx.send("Usage: `!group remove <name> <u1,u2,...>`")
            return
        group, err = _resolve_member_group(guild_state, caller_name, rest[0])
        if err is not None or group is None:
            await ctx.send(err or "Group not found.")
            return

        to_remove = _parse_member_tokens(rest[1:])
        if not to_remove:
            await ctx.send("Usage: `!group remove <name> <u1,u2,...>`")
            return

        not_in_group = [u for u in to_remove if not group.has_member(u)]
        if not_in_group:
            await ctx.send(
                f"Not member(s) of group '{group.name}': {', '.join(not_in_group)}."
            )
            return

        remove_set = set(to_remove)
        remaining = [u for u in group.users if u not in remove_set]
        ok, msg = await asyncio.to_thread(
            runtime_manager.edit_group,
            guild_id,
            group.ledger_id,
            new_members=remaining,
            timestamp=now,
        )
        await ctx.send(msg)
        if ok:
            await _write_guild_log_safe(
                firebase_mgr,
                guild_state,
                log_type="manage",
                channel=ctx.channel,
                entered_by=ctx.author.name,
                cmd=ctx.message.content,
                timestamp=now,
                ledger_id=group.ledger_id,
                ledger_name=group.name,
            )
            effective_log_ch = guild_state.get_log_channel_id(group.ledger_id)
            await _send_audit_notice(
                bot,
                effective_log_ch,
                f"[{group.name}] {ctx.author.name} removed member(s) {', '.join(to_remove)} from group '{group.name}'.",
            )
        return

    if sub == "rename":
        if len(rest) < 2:
            await ctx.send("Usage: `!group rename <old> <new>`")
            return
        group, err = _resolve_member_group(guild_state, caller_name, rest[0])
        if err is not None or group is None:
            await ctx.send(err or "Group not found.")
            return

        old_name = group.name
        ok, msg = await asyncio.to_thread(
            runtime_manager.edit_group,
            guild_id,
            group.ledger_id,
            new_name=rest[1],
            timestamp=now,
        )
        await ctx.send(msg)
        if ok:
            await _write_guild_log_safe(
                firebase_mgr,
                guild_state,
                log_type="manage",
                channel=ctx.channel,
                entered_by=ctx.author.name,
                cmd=ctx.message.content,
                timestamp=now,
                ledger_id=group.ledger_id,
                ledger_name=group.name,
            )
            effective_log_ch = guild_state.get_log_channel_id(group.ledger_id)
            await _send_audit_notice(
                bot,
                effective_log_ch,
                f"[{group.name}] {ctx.author.name} renamed group '{old_name}' to '{group.name}'.",
            )
        return

    if sub == "currency":
        if len(rest) < 2:
            await ctx.send("Usage: `!group currency <name> <CUR>`")
            return
        group, err = _resolve_member_group(guild_state, caller_name, rest[0])
        if err is not None or group is None:
            await ctx.send(err or "Group not found.")
            return

        raw_cur = rest[1].lstrip("-").strip().upper()
        ok, msg = await asyncio.to_thread(
            runtime_manager.edit_group,
            guild_id,
            group.ledger_id,
            new_base_currency=raw_cur,
            timestamp=now,
        )
        await ctx.send(msg)
        if ok:
            await _write_guild_log_safe(
                firebase_mgr,
                guild_state,
                log_type="manage",
                channel=ctx.channel,
                entered_by=ctx.author.name,
                cmd=ctx.message.content,
                timestamp=now,
                ledger_id=group.ledger_id,
                ledger_name=group.name,
            )
            effective_log_ch = guild_state.get_log_channel_id(group.ledger_id)
            await _send_audit_notice(
                bot,
                effective_log_ch,
                f"[{group.name}] {ctx.author.name} changed base currency of group '{group.name}' to {group.base_currency}.",
            )
        return

    if sub == "channel":
        if len(rest) < 3:
            await ctx.send(
                "Usage: `!group channel <name> <payment|log> <#channel|clear>`"
            )
            return
        group, err = _resolve_member_group(guild_state, caller_name, rest[0])
        if err is not None or group is None:
            await ctx.send(err or "Group not found.")
            return

        kind = rest[1].lower()
        if kind not in ("payment", "log"):
            await ctx.send(
                "Channel type must be `payment` or `log`. "
                "Usage: `!group channel <name> <payment|log> <#channel|clear>`"
            )
            return

        target_raw = rest[2].strip()
        if target_raw.lower() in ("clear", "none", "reset"):
            channel_id: int | None = None
        else:
            channel_id, ch_err = _parse_channel_arg(target_raw, ctx.guild)
            if ch_err is not None:
                await ctx.send(ch_err)
                return

        edit_kwargs: dict[str, Any] = {"timestamp": now}
        if kind == "payment":
            edit_kwargs["payment_channel_id"] = channel_id
            edit_kwargs["log_channel_id"] = _UNSET
        else:
            edit_kwargs["payment_channel_id"] = _UNSET
            edit_kwargs["log_channel_id"] = channel_id

        ok, msg = await asyncio.to_thread(
            runtime_manager.edit_group,
            guild_id,
            group.ledger_id,
            **edit_kwargs,
        )
        await ctx.send(msg)
        if ok:
            await _write_guild_log_safe(
                firebase_mgr,
                guild_state,
                log_type="manage",
                channel=ctx.channel,
                entered_by=ctx.author.name,
                cmd=ctx.message.content,
                timestamp=now,
                ledger_id=group.ledger_id,
                ledger_name=group.name,
            )
            effective_log_ch = guild_state.get_log_channel_id(group.ledger_id)
            ch_desc = f"<#{channel_id}>" if channel_id is not None else "cleared"
            await _send_audit_notice(
                bot,
                effective_log_ch,
                f"[{group.name}] {ctx.author.name} updated {kind} channel for group '{group.name}': {ch_desc}.",
            )
        return

    if sub in ("leave", "quit"):
        if len(rest) < 1:
            await ctx.send("Usage: `!group leave <name>`")
            return
        group, err = _resolve_member_group(guild_state, caller_name, rest[0])
        if err is not None or group is None:
            await ctx.send(err or "Group not found.")
            return

        group_id = group.ledger_id
        group_name = group.name
        effective_log_ch = guild_state.get_log_channel_id(group_id)

        ok, msg = await asyncio.to_thread(
            runtime_manager.leave_group,
            guild_id,
            group_id,
            caller_name,
            now,
        )
        await ctx.send(msg)
        if ok:
            await _write_guild_log_safe(
                firebase_mgr,
                guild_state,
                log_type="manage",
                channel=ctx.channel,
                entered_by=ctx.author.name,
                cmd=ctx.message.content,
                timestamp=now,
                ledger_id=group_id,
                ledger_name=group_name,
            )
            await _send_audit_notice(
                bot,
                effective_log_ch,
                f"[{group_name}] {ctx.author.name} ({caller_name}) left group '{group_name}'.",
            )
        return

    if sub == "delete":
        if len(rest) < 1:
            await ctx.send("Usage: `!group delete <name>`")
            return
        group, err = _resolve_member_group(guild_state, caller_name, rest[0])
        if err is not None or group is None:
            await ctx.send(err or "Group not found.")
            return

        group_id = group.ledger_id
        group_name = group.name
        effective_log_ch = guild_state.get_log_channel_id(group_id)

        ok, msg = await asyncio.to_thread(
            runtime_manager.delete_group,
            guild_id,
            group_id,
        )
        await ctx.send(msg)
        if ok:
            await _write_guild_log_safe(
                firebase_mgr,
                guild_state,
                log_type="manage",
                channel=ctx.channel,
                entered_by=ctx.author.name,
                cmd=ctx.message.content,
                timestamp=now,
                ledger_id=group_id,
                ledger_name=group_name,
            )
            await _send_audit_notice(
                bot,
                effective_log_ch,
                f"[{group_name}] {ctx.author.name} deleted group '{group_name}'.",
            )
        return

    await ctx.send(
        f"Unknown `!group` subcommand '{sub}'. "
        "Valid subcommands: `list`, `create`, `info`, `edit`, `add`, `remove`, "
        "`rename`, `currency`, `channel`, `leave`, `delete`."
    )
