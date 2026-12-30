from collections.abc import Collection, Mapping, Sequence
import re

import discord

from constants import (
    MENU_TIMEOUT,
    ROUND_OFF_DP,
    SUPPORTED_CURRENCY,
    UNDO_TIMEOUT,
    UNIFIED_CURRENCY,
)
from payment.models import PaymentDraft
from utils import B, amt_parser, get_mapped_name, is_valid_amount

MAX_SOURCE_NOTE_CHARS = 300
MAX_BATCH_DESCRIPTION_CHARS = 4000
MAX_BATCH_WARNING_LINE_CHARS = 250
MAX_BATCH_WARNINGS_BLOCK_CHARS = 800
MAX_BATCH_DRAFT_LINE_CHARS = 400


def _selected_payers_from_text(pay_text: str | None) -> set[str]:
    if not pay_text or pay_text == "???":
        return set()
    return {
        name.strip()
        for name in pay_text.split(",")
        if name.strip() and name.strip() != "???"
    }


def _enforce_single_default(options: Sequence[discord.SelectOption]) -> None:
    seen_default = False
    for opt in options:
        if opt.default:
            if seen_default:
                opt.default = False
            else:
                seen_default = True


def _sanitize_source_note(
    source_note: str | None, *, max_chars: int = MAX_SOURCE_NOTE_CHARS
) -> str | None:
    if not source_note:
        return None
    normalized = source_note.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for raw_line in normalized.split("\n"):
        cleaned_line = re.sub(r"[ \t]+", " ", raw_line).strip()
        if cleaned_line.startswith("-# "):
            cleaned_line = cleaned_line[3:].strip()
        elif cleaned_line == "-#":
            cleaned_line = ""
        if cleaned_line:
            lines.append(cleaned_line)
    if not lines:
        return None
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        if max_chars <= 3:
            return joined[:max_chars]
        joined = joined[: max_chars - 3].rstrip() + "..."
    return joined


def _render_source_note_lines(source_note: str | None) -> str:
    if not source_note:
        return ""
    return "\n".join(
        f"-# {line}" for line in source_note.splitlines() if line.strip()
    )


def _format_draft_amount(amount: float) -> str:
    rounded = round(float(amount), ROUND_OFF_DP)
    if rounded == 0:
        return "0"
    if rounded.is_integer():
        return str(int(rounded))
    return f"{rounded:.{ROUND_OFF_DP}f}".rstrip("0").rstrip(".")


def list_to_options(
    record: list,
    owner_id: int | None = None,
    user_discord_map: Mapping[str, str | None] | None = None,
    selected: Collection[str] | None = None,
):
    ordered = list(record)
    if owner_id is not None:
        mapped_name = get_mapped_name(owner_id, user_discord_map)
        if mapped_name in ordered:
            ordered = [mapped_name] + [each for each in ordered if each != mapped_name]

    selected_set = set(selected) if selected else set()
    options = []
    for each_name in ordered[:25]:
        options.append(
            discord.SelectOption(
                label=each_name,
                value=each_name,
                default=(each_name in selected_set),
            )
        )
    return options


def choices_to_text(choices: list):
    text = ""
    for each in choices:
        text += each + ","
    return text[:-1]


class OweButton(discord.ui.Button):
    def __init__(self, owe: bool):
        super().__init__(
            label="pay back" if owe else "owe",
            custom_id="owe_btn",
            row=0,
            disabled=False,
        )

    async def callback(self, interaction: discord.Interaction):
        self.view.owe = not self.view.owe
        self.view.owe_btn.label = "pay back" if self.view.owe else "owe"
        self.view.update_description()
        await interaction.response.defer()
        await interaction.message.edit(view=self.view, embed=self.view.embed_text)


class ServiceChargeButton(discord.ui.Button):
    def __init__(self, service_charge: bool):
        super().__init__(
            label="✅" if service_charge else "+10%",
            custom_id="service_charge_btn",
            row=0,
            disabled=False,
        )

    async def callback(self, interaction: discord.Interaction):
        self.view.service_charge = not self.view.service_charge
        self.view.service_charge_btn.label = (
            "✅" if self.view.service_charge else "+10%"
        )
        self.view.update_description()
        await interaction.response.defer()
        await interaction.message.edit(view=self.view, embed=self.view.embed_text)


class SelectPplToPay(discord.ui.Select):
    def __init__(
        self,
        record: list,
        owner_id: int | None = None,
        user_discord_map: Mapping[str, str | None] | None = None,
        selected: Collection[str] | None = None,
    ):
        options = list_to_options(
            record, owner_id, user_discord_map, selected=selected
        )
        super().__init__(
            options=options,
            placeholder="Who needs to pay?",
            max_values=max(1, len(options)),
            row=1,
        )

    async def callback(self, interaction: discord.Interaction):
        self.view.pay_text = choices_to_text(self.values)
        selected_values = set(self.values)
        for opt in self.options:
            opt.default = opt.value in selected_values
        self.view.update_description()
        await interaction.response.defer()
        await interaction.message.edit(view=self.view, embed=self.view.embed_text)


class SelectPersonGetPaid(discord.ui.Select):
    def __init__(
        self,
        record: list,
        owner_id: int | None = None,
        user_discord_map: Mapping[str, str | None] | None = None,
        selected: str | Collection[str] | None = None,
    ):
        if isinstance(selected, str):
            selected_items: Collection[str] = (
                (selected,) if selected and selected != "???" else ()
            )
        elif selected is not None:
            selected_items = tuple(
                item for item in selected if item and item != "???"
            )
        else:
            selected_items = ()
        options = list_to_options(
            record, owner_id, user_discord_map, selected=selected_items
        )
        _enforce_single_default(options)
        super().__init__(options=options, placeholder="Who will get paid?", row=2)

    async def callback(self, interaction: discord.Interaction):
        selected_value = self.values[0]
        self.view.paid_text = selected_value
        matched = False
        for opt in self.options:
            if not matched and opt.value == selected_value:
                opt.default = True
                matched = True
            else:
                opt.default = False
        self.view.update_description()
        await interaction.response.defer()
        await interaction.message.edit(view=self.view, embed=self.view.embed_text)


class AmountModal(discord.ui.Modal):
    amount_textinput = discord.ui.TextInput(
        label="AMOUNT (3 d.p.)", placeholder="Type the amount here...", required=True
    )
    reason_textinput = discord.ui.TextInput(
        label="REASON", placeholder="Type the reason here...", required=False
    )
    currency_textinput = discord.ui.TextInput(
        label="CURRENCY (JPY, CNY...)", placeholder="HKD", required=False
    )

    def __init__(
        self,
        amount: str,
        reason: str,
        currency: str,
        *,
        base_currency: str = UNIFIED_CURRENCY,
    ):
        super().__init__(title="Amount")
        self.base_currency = (base_currency or UNIFIED_CURRENCY).upper()
        self.currency_textinput.placeholder = self.base_currency

        self.amount = amount
        if float(amount) != 0.0:
            self.amount_textinput.default = amount

        self.reason = reason
        if (
            reason and self.reason[0] in "(（" and self.reason[-1] in "）)"
        ):  # remove brackets
            self.reason_textinput.default = reason[1:-1]
        else:
            self.reason_textinput.default = reason

        resolved_currency = (currency or self.base_currency).upper()
        self.currency = resolved_currency
        if resolved_currency != self.base_currency:
            self.currency_textinput.default = resolved_currency

    async def on_submit(self, interaction: discord.Interaction):
        try:
            if is_valid_amount(self.amount_textinput.value):
                self.amount = str(
                    round(eval(amt_parser(self.amount_textinput.value)), ROUND_OFF_DP)
                )
            else:
                await interaction.response.send_message(
                    "Invalid amount!", ephemeral=True
                )
        except ZeroDivisionError:
            await interaction.response.send_message(
                B("Invalid amount: Don't divide zero la..."), ephemeral=True
            )
        except (ValueError, SyntaxError):
            await interaction.response.send_message(
                B("What have you entered for the amount .-."), ephemeral=True
            )

        self.reason = self.reason_textinput.value

        if self.currency_textinput.value.upper() in SUPPORTED_CURRENCY.keys():
            self.currency = self.currency_textinput.value.upper()
        elif self.currency_textinput.value == "":
            self.currency = self.base_currency
        else:
            await interaction.response.send_message("Invalid currency!", ephemeral=True)

        if not interaction.response.is_done():
            await interaction.response.defer()
        self.stop()


class ModalTrigger(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Amount", emoji="💰", row=3, disabled=False)

    async def callback(self, interaction: discord.Interaction):
        self.view.amount_modal = AmountModal(
            self.view.amount_text,
            self.view.reason,
            self.view.currency,
            base_currency=self.view.base_currency,
        )
        await interaction.response.send_modal(self.view.amount_modal)
        await self.view.amount_modal.wait()

        self.view.amount_text = self.view.amount_modal.amount
        self.view.reason = self.view.amount_modal.reason
        self.view.currency = self.view.amount_modal.currency
        self.view.update_description()
        await interaction.message.edit(view=self.view, embed=self.view.embed_text)


class EnterButton(discord.ui.Button):
    def __init__(self):
        super().__init__(
            label="Enter",
            custom_id="enter_btn",
            row=3,
            style=discord.ButtonStyle.primary,
            disabled=True,
        )

    async def callback(self, interaction: discord.Interaction):
        if not self.view.correct_input():
            await interaction.response.send_message(
                "Incorrect input! (This message should not appear)", ephemeral=True
            )
        else:
            self.view.finished = True
            for item in self.view.children:
                item.disabled = True
            await interaction.response.defer()
            await interaction.message.edit(view=self.view)
            self.view.stop()


class CancelButton(discord.ui.Button):
    def __init__(self):
        super().__init__(
            label="Cancel",
            custom_id="cancel_btn",
            row=3,
            style=discord.ButtonStyle.danger,
            disabled=False,
        )

    async def callback(self, interaction: discord.Interaction):
        self.view.cancelled = True
        for item in self.view.children:
            item.disabled = True
        await interaction.response.defer()
        await interaction.message.edit(view=self.view)
        self.view.stop()


class UndoButton(discord.ui.Button):
    def __init__(self):
        super().__init__(
            label="Undo",
            custom_id="undo_btn",
            style=discord.ButtonStyle.danger,
            disabled=False,
        )

    async def callback(self, interaction: discord.Interaction):
        if self.view.undo:
            await interaction.response.defer()
            return
        self.view.undo = True
        self.view.undo_user = interaction.user.name
        self.view.cancelled_at = interaction.message.created_at
        self.label = "Undo done"
        for item in self.view.children:
            item.disabled = True
        await interaction.response.defer()
        await self.view.message.edit(view=self.view)
        self.view.stop()


class EditButton(discord.ui.Button):
    def __init__(self):
        super().__init__(
            label="Edit",
            custom_id="edit_btn",
            style=discord.ButtonStyle.danger,
        )

    async def callback(self, interaction: discord.Interaction):
        if self.view.edit:
            await interaction.response.defer()
            return
        self.view.undo = True
        self.view.edit = True
        self.view.undo_user = interaction.user.name
        self.view.cancelled_at = interaction.message.created_at
        self.label = "Edit triggered"
        for item in self.view.children:
            item.disabled = True
        await interaction.response.defer()
        await self.view.message.edit(view=self.view)
        self.view.stop()


class SelectLedger(discord.ui.Select):
    def __init__(self, scopes: list[dict], active_ledger_id: str):
        main_scopes = [
            s for s in scopes if s.get("isMain") or s.get("ledgerId") == "main"
        ]
        group_scopes = [
            s for s in scopes if not (s.get("isMain") or s.get("ledgerId") == "main")
        ]

        self.truncated = len(group_scopes) > 24
        if main_scopes:
            visible_groups = group_scopes[:24]
            if (
                self.truncated
                and active_ledger_id != "main"
                and not any(
                    g.get("ledgerId") == active_ledger_id for g in visible_groups
                )
            ):
                active_group = next(
                    (g for g in group_scopes if g.get("ledgerId") == active_ledger_id),
                    None,
                )
                if active_group is not None:
                    visible_groups = group_scopes[:23] + [active_group]
            visible_scopes = [main_scopes[0], *visible_groups]
        else:
            visible_scopes = scopes[:25]
            self.truncated = len(scopes) > 25

        self._scopes_by_id: dict[str, dict] = {}
        options: list[discord.SelectOption] = []
        for scope in visible_scopes:
            lid = str(scope.get("ledgerId", "main"))
            is_main = bool(scope.get("isMain", lid == "main"))
            name = str(scope.get("name") or ("server" if is_main else lid))
            base_cur = str(scope.get("baseCurrency") or UNIFIED_CURRENCY).upper()
            label = f"Server ({base_cur})" if is_main else f"{name} ({base_cur})"
            self._scopes_by_id[lid] = scope
            options.append(
                discord.SelectOption(
                    label=label[:100],
                    value=lid,
                    default=(lid == active_ledger_id),
                )
            )

        super().__init__(
            options=options,
            placeholder="Select server / group...",
            row=4,
        )

    async def callback(self, interaction: discord.Interaction):
        selected_id = self.values[0]
        scope = self._scopes_by_id.get(selected_id)
        if scope is not None:
            self.view.switch_ledger(scope)
        await interaction.response.defer()
        await interaction.message.edit(view=self.view, embed=self.view.embed_text)


class InputView(discord.ui.View):
    def __init__(
        self,
        owner_id: int,
        record: list,
        pay_text="???",
        owe=True,
        paid_text="???",
        amount="0",
        service_charge=False,
        currency=None,
        reason="",
        *,
        user_discord_map: Mapping[str, str | None] | None = None,
        base_currency: str = UNIFIED_CURRENCY,
        scopes: list[dict] | None = None,
        ledger_id: str = "main",
        ledger_name: str = "server",
        is_main: bool = True,
        source_note: str | None = None,
    ):
        super().__init__(timeout=MENU_TIMEOUT)

        self.owner_id = owner_id
        self.cancelled = False
        self.finished = False
        self.message = None

        self.user_discord_map = user_discord_map
        self.base_currency = (base_currency or UNIFIED_CURRENCY).upper()
        self.scopes = list(scopes) if scopes is not None else None
        self.ledger_id = ledger_id
        self.ledger_name = ledger_name
        self.is_main = is_main
        self.source_note = _sanitize_source_note(source_note)

        self.pay_text = pay_text
        self.owe = owe
        self.paid_text = paid_text
        self.amount_text = amount
        self.service_charge = service_charge
        self.currency = (
            self.base_currency
            if currency is None
            else (str(currency).strip().upper() or self.base_currency)
        )
        self.reason = reason

        self.embed_text = discord.Embed(
            title=self._format_embed_title(),
            colour=0xC57CEE,
            description="??? owe ??? $???",
        )

        self.owe_btn = OweButton(self.owe)
        self.service_charge_btn = ServiceChargeButton(self.service_charge)
        self.modal_trigger = ModalTrigger()
        self.enter_btn = EnterButton()
        self.cancel_btn = CancelButton()

        self.ppl_to_pay_menu = SelectPplToPay(
            record,
            owner_id,
            user_discord_map,
            selected=_selected_payers_from_text(self.pay_text),
        )
        self.person_get_paid_menu = SelectPersonGetPaid(
            record,
            owner_id,
            user_discord_map,
            selected=None if self.paid_text == "???" else self.paid_text,
        )

        self.add_item(self.owe_btn)
        self.add_item(self.service_charge_btn)
        self.add_item(self.ppl_to_pay_menu)
        self.add_item(self.person_get_paid_menu)
        self.add_item(self.modal_trigger)
        self.add_item(self.enter_btn)
        self.add_item(self.cancel_btn)

        self.ledger_menu: SelectLedger | None = None
        if self.scopes and len(self.scopes) > 1:
            self.ledger_menu = SelectLedger(self.scopes, self.ledger_id)
            self.add_item(self.ledger_menu)
            if self.ledger_menu.truncated:
                self.embed_text.set_footer(
                    text="Showing first 24 groups. Use !pm -g <group> for others."
                )

        self.update_description()

    def _format_embed_title(self) -> str:
        scope_label = "Server" if self.is_main else self.ledger_name
        return f"Payment record [{scope_label} · {self.base_currency}]"

    def switch_ledger(self, scope: dict) -> None:
        prev_base_currency = self.base_currency
        new_ledger_id = str(scope.get("ledgerId", "main"))
        new_is_main = bool(scope.get("isMain", new_ledger_id == "main"))
        new_name = str(
            scope.get("name") or ("server" if new_is_main else new_ledger_id)
        )
        new_base_currency = str(
            scope.get("baseCurrency") or UNIFIED_CURRENCY
        ).upper()
        new_users = list(scope.get("users") or [])
        valid_members = set(new_users)

        self.ledger_id = new_ledger_id
        self.ledger_name = new_name
        self.is_main = new_is_main
        self.base_currency = new_base_currency

        if not self.currency or self.currency == prev_base_currency:
            self.currency = new_base_currency

        if self.pay_text != "???":
            kept_payers = [
                u.strip()
                for u in self.pay_text.split(",")
                if u.strip() in valid_members
            ]
            self.pay_text = ",".join(kept_payers) if kept_payers else "???"

        if self.paid_text != "???":
            if self.paid_text not in valid_members:
                self.paid_text = "???"

        payer_options = list_to_options(
            new_users,
            self.owner_id,
            self.user_discord_map,
            selected=_selected_payers_from_text(self.pay_text),
        )
        self.ppl_to_pay_menu.options = payer_options
        self.ppl_to_pay_menu.max_values = max(1, len(payer_options))

        payee_selected = (
            (self.paid_text,) if self.paid_text and self.paid_text != "???" else ()
        )
        payee_options = list_to_options(
            new_users,
            self.owner_id,
            self.user_discord_map,
            selected=payee_selected,
        )
        _enforce_single_default(payee_options)
        self.person_get_paid_menu.options = payee_options

        if self.ledger_menu is not None:
            for opt in self.ledger_menu.options:
                opt.default = opt.value == self.ledger_id

        self.embed_text.title = self._format_embed_title()
        self.update_description()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "You can't interrupt other users!", ephemeral=True
            )
            return False
        return True

    def correct_input(self) -> bool:
        return not (
            self.pay_text == "???"
            or self.paid_text == "???"
            or self.amount_text == "0"
            or self.amount_text == "0.0"
            or self.paid_text in self.pay_text.split(",")
        )

    def update_description(self) -> None:
        operation = "owe" if self.owe else "pay back"
        currency_text = (
            f" [{self.currency}]" if self.currency != self.base_currency else ""
        )
        service_charge_text = " [+10%]" if self.service_charge else ""
        if self.reason:
            if self.reason[0] in "(（" and self.reason[-1] in "）)":
                reason_text = " " + self.reason
            else:
                reason_text = " (" + self.reason + ")"
        else:
            reason_text = ""
        base_description = (
            f"{self.pay_text} {operation} {self.paid_text} "
            f"{self.amount_text}{reason_text}"
            f"{currency_text}{service_charge_text}"
        )
        note_block = _render_source_note_lines(self.source_note)
        if note_block:
            description = f"{base_description}\n{note_block}"
        else:
            description = base_description
        if len(description) > 4096:
            description = description[:4093].rstrip() + "..."
        self.embed_text.description = description
        self.enter_btn.disabled = not self.correct_input()

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        try:
            if self.message is not None:
                await self.message.edit(view=self)
        except discord.HTTPException:
            pass
        finally:
            self.stop()


class ConfirmBatchButton(discord.ui.Button):
    def __init__(self, *, disabled: bool = False):
        super().__init__(
            label="Confirm All",
            custom_id="confirm_batch_btn",
            row=0,
            style=discord.ButtonStyle.primary,
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction):
        if self.view.confirmed or self.view.cancelled:
            await interaction.response.defer()
            return
        self.view.confirmed = True
        for item in self.view.children:
            item.disabled = True
        await interaction.response.defer()
        try:
            target_message = interaction.message or self.view.message
            if target_message is not None:
                await target_message.edit(view=self.view)
        finally:
            self.view.stop()


class CancelBatchButton(discord.ui.Button):
    def __init__(self):
        super().__init__(
            label="Cancel",
            custom_id="cancel_batch_btn",
            row=0,
            style=discord.ButtonStyle.danger,
            disabled=False,
        )

    async def callback(self, interaction: discord.Interaction):
        if self.view.confirmed or self.view.cancelled:
            await interaction.response.defer()
            return
        self.view.cancelled = True
        for item in self.view.children:
            item.disabled = True
        await interaction.response.defer()
        try:
            target_message = interaction.message or self.view.message
            if target_message is not None:
                await target_message.edit(view=self.view)
        finally:
            self.view.stop()


class ConfirmBatchView(discord.ui.View):
    def __init__(
        self,
        owner_id: int,
        drafts: Sequence[PaymentDraft],
        *,
        base_currency: str = UNIFIED_CURRENCY,
        ledger_name: str = "server",
        is_main: bool = True,
        source_note: str | None = None,
        warnings: Sequence[str] = (),
    ):
        super().__init__(timeout=MENU_TIMEOUT)

        self.owner_id = owner_id
        self.drafts = list(drafts)
        self.base_currency = (
            (base_currency or UNIFIED_CURRENCY).strip().upper() or UNIFIED_CURRENCY
        )
        self.ledger_name = ledger_name
        self.is_main = is_main
        self.source_note = _sanitize_source_note(source_note)
        self.warnings = [
            re.sub(r"\s+", " ", w).strip()
            for w in warnings
            if w and re.sub(r"\s+", " ", w).strip()
        ]

        self.confirmed = False
        self.cancelled = False
        self.message = None

        self.embed_text = discord.Embed(
            title=self._format_embed_title(),
            colour=0xC57CEE,
            description=self._format_embed_description(),
        )

        self.confirm_btn = ConfirmBatchButton(disabled=not self.drafts)
        self.cancel_btn = CancelBatchButton()
        self.add_item(self.confirm_btn)
        self.add_item(self.cancel_btn)

    def _format_embed_title(self) -> str:
        scope_label = "Server" if self.is_main else self.ledger_name
        return f"Confirm parsed payments [{scope_label} · {self.base_currency}]"[:256]

    def _format_draft_line(self, index: int, draft: PaymentDraft) -> str:
        operation = "owe" if draft.operation_owe else "pay back"
        amount_str = _format_draft_amount(draft.amount)
        reason = re.sub(r"\s+", " ", draft.reason or "").strip()
        if reason:
            if reason[0] in "(（" and reason[-1] in "）)":
                reason_text = f" {reason}"
            else:
                reason_text = f" ({reason})"
        else:
            reason_text = ""
        service_charge_text = " [+10%]" if draft.service_charge else ""
        draft_currency = (
            (draft.currency or self.base_currency).strip().upper() or self.base_currency
        )
        currency_text = (
            f" [{draft_currency}]" if draft_currency != self.base_currency else ""
        )
        line = (
            f"{index}. {draft.ppl_to_pay} {operation} {draft.ppl_get_paid} "
            f"${amount_str}{reason_text}{service_charge_text}{currency_text}"
        )
        if len(line) > MAX_BATCH_DRAFT_LINE_CHARS:
            line = line[: MAX_BATCH_DRAFT_LINE_CHARS - 3].rstrip() + "..."
        return line

    def _format_warnings_block(self) -> str:
        if not self.warnings:
            return ""
        formatted: list[str] = []
        for raw in self.warnings:
            text = raw if raw.startswith("⚠️") else f"⚠️ {raw}"
            if len(text) > MAX_BATCH_WARNING_LINE_CHARS:
                text = text[: MAX_BATCH_WARNING_LINE_CHARS - 3].rstrip() + "..."
            formatted.append(text)

        kept: list[str] = []
        used = 0
        total = len(formatted)
        for idx, line in enumerate(formatted):
            remaining_after = total - idx - 1
            overflow_line = (
                f"⚠️ ... and {remaining_after} more warning(s)"
                if remaining_after > 0
                else ""
            )
            sep = 1 if kept else 0
            reserve = (1 + len(overflow_line)) if overflow_line else 0
            if used + sep + len(line) + reserve <= MAX_BATCH_WARNINGS_BLOCK_CHARS:
                kept.append(line)
                used += sep + len(line)
            else:
                kept.append(f"⚠️ ... and {total - idx} more warning(s)")
                break
        return "\n".join(kept)

    def _format_embed_description(self) -> str:
        note_block = _render_source_note_lines(self.source_note)
        if len(note_block) > MAX_SOURCE_NOTE_CHARS + 50:
            note_block = note_block[: MAX_SOURCE_NOTE_CHARS + 47].rstrip() + "..."
        warnings_block = self._format_warnings_block()

        tail_suffix = ""
        if note_block:
            tail_suffix += f"\n{note_block}"
        if warnings_block:
            tail_suffix += f"\n\n{warnings_block}"

        draft_budget = max(200, MAX_BATCH_DESCRIPTION_CHARS - len(tail_suffix))

        if not self.drafts:
            drafts_text = "No valid payments to confirm."
        else:
            draft_lines = [
                self._format_draft_line(idx, draft)
                for idx, draft in enumerate(self.drafts, start=1)
            ]
            kept: list[str] = []
            used = 0
            total = len(draft_lines)
            for idx, line in enumerate(draft_lines):
                remaining_after = total - idx - 1
                overflow_line = (
                    f"... and {remaining_after} more payment(s)"
                    if remaining_after > 0
                    else ""
                )
                sep = 1 if kept else 0
                reserve = (1 + len(overflow_line)) if overflow_line else 0
                if used + sep + len(line) + reserve <= draft_budget:
                    kept.append(line)
                    used += sep + len(line)
                else:
                    kept.append(f"... and {total - idx} more payment(s)")
                    break
            drafts_text = "\n".join(kept)

        description = f"{drafts_text}{tail_suffix}"
        if len(description) > 4096:
            description = description[:4093].rstrip() + "..."
        return description

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "You can't interrupt other users!", ephemeral=True
            )
            return False
        return True

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        try:
            if self.message is not None:
                await self.message.edit(view=self)
        except discord.HTTPException:
            pass
        finally:
            self.stop()


class UndoView(discord.ui.View):
    def __init__(
        self,
        owner_id: int,
        show_edit_btn: bool,
        response_content: str,
        *,
        title: str = "Payment record successfully updated!",
    ):
        super().__init__(timeout=UNDO_TIMEOUT)

        self.owner_id = owner_id
        self.undo = False
        self.edit = False
        self.undo_user = None
        self.cancelled_at = None
        self.undo_btn = UndoButton()
        self.add_item(self.undo_btn)

        self.embed_text = discord.Embed(title=title, description=response_content)

        if show_edit_btn:
            self.edit_btn = EditButton()
            self.add_item(self.edit_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "You can't interrupt other users!", ephemeral=True
            )
            return False
        return True

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        await self.message.edit(view=self)
        self.stop()
