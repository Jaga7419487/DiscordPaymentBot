from __future__ import annotations

from collections.abc import Mapping
import inspect
from typing import Any

from constants import UNIFIED_CURRENCY
from payment.models import AcquireResult, PaymentDraft
from payment.payment_ui import InputView
from utils import B


def _filter_supported_kwargs(
    callable_obj: Any, candidate_kwargs: dict[str, Any]
) -> dict[str, Any]:
    try:
        params = inspect.signature(callable_obj).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(candidate_kwargs)
    return {key: val for key, val in candidate_kwargs.items() if key in params}


class UISource:
    """Acquire a PaymentDraft interactively via Discord InputView."""

    def __init__(
        self,
        ledger: Any,
        *,
        input_view_cls: type = InputView,
        user_discord_map: Mapping[str, str | None] | None = None,
        scopes: list[dict] | None = None,
    ) -> None:
        self.ledger = ledger
        self.input_view_cls = input_view_cls
        self.user_discord_map = user_discord_map
        self.scopes = list(scopes) if scopes is not None else None

    async def acquire(
        self,
        ctx: Any,
        *,
        prev_draft: PaymentDraft | None = None,
        status_message: Any = None,
        source_note: str | None = None,
    ) -> AcquireResult:
        users = self.ledger.users
        if not users:
            no_users_msg = B(
                "No registered users in this ledger yet. "
                "Run !create <name> [@user] in the main payment channel first."
            )
            if status_message is not None:
                await status_message.edit(content=no_users_msg, view=None, embed=None)
            else:
                await ctx.reply(no_users_msg)
            return AcquireResult(
                drafts=[],
                errors=[],
                allows_edit=False,
                timed_out=True,
            )
        ledger_id = getattr(self.ledger, "ledger_id", "main")
        ledger_name = getattr(self.ledger, "name", "server")
        is_main = getattr(self.ledger, "is_main", ledger_id == "main")
        base_currency = getattr(self.ledger, "base_currency", UNIFIED_CURRENCY)

        candidate_kwargs: dict[str, Any] = {
            "user_discord_map": self.user_discord_map,
            "base_currency": base_currency,
            "scopes": self.scopes,
            "ledger_id": ledger_id,
            "ledger_name": ledger_name,
            "is_main": is_main,
        }
        if source_note is not None:
            candidate_kwargs["source_note"] = source_note
        scope_kwargs = _filter_supported_kwargs(
            self.input_view_cls,
            candidate_kwargs,
        )

        if prev_draft is None:
            menu = self.input_view_cls(ctx.author.id, users, **scope_kwargs)
        else:
            amount_str = "0" if prev_draft.amount == 0 else str(prev_draft.amount)
            menu = self.input_view_cls(
                ctx.author.id,
                users,
                prev_draft.ppl_to_pay,
                prev_draft.operation_owe,
                prev_draft.ppl_get_paid,
                amount_str,
                prev_draft.service_charge,
                prev_draft.currency,
                prev_draft.reason,
                **scope_kwargs,
            )

        menu.update_description()
        if status_message is not None:
            edited = await status_message.edit(
                content=None, view=menu, embed=menu.embed_text
            )
            menu.message = edited if edited is not None else status_message
        else:
            menu.message = await ctx.reply(view=menu, embed=menu.embed_text)
        await menu.wait()

        if menu.cancelled:
            return AcquireResult(
                drafts=[],
                errors=[],
                allows_edit=True,
                cancelled=True,
            )
        if not menu.finished:
            await menu.message.reply(
                B(f"> Input closed. <@{ctx.author.id}> bro gone where?")
            )
            return AcquireResult(
                drafts=[],
                errors=[],
                allows_edit=True,
                timed_out=True,
            )

        draft = PaymentDraft(
            ppl_to_pay=menu.pay_text,
            operation_owe=menu.owe,
            ppl_get_paid=menu.paid_text,
            amount=float(menu.amount_text),
            service_charge=menu.service_charge,
            currency=menu.currency,
            reason=menu.reason,
            ledger_id=getattr(menu, "ledger_id", ledger_id),
        )
        return AcquireResult(drafts=[draft], errors=[], allows_edit=True)
