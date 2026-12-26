from __future__ import annotations

from typing import Any

from payment.models import AcquireResult, PaymentDraft
from payment.payment_ui import InputView
from utils import B


class UISource:
    """Acquire a PaymentDraft interactively via Discord InputView."""

    def __init__(self, ledger: Any, *, input_view_cls: type = InputView) -> None:
        self.ledger = ledger
        self.input_view_cls = input_view_cls

    async def acquire(
        self,
        ctx: Any,
        *,
        prev_draft: PaymentDraft | None = None,
    ) -> AcquireResult:
        users = self.ledger.users
        if prev_draft is None:
            menu = self.input_view_cls(ctx.author.id, users)
        else:
            menu = self.input_view_cls(
                ctx.author.id,
                users,
                prev_draft.ppl_to_pay,
                prev_draft.operation_owe,
                prev_draft.ppl_get_paid,
                str(prev_draft.amount),
                prev_draft.service_charge,
                prev_draft.currency,
                prev_draft.reason,
            )

        menu.update_description()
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
        )
        return AcquireResult(drafts=[draft], errors=[], allows_edit=True)
