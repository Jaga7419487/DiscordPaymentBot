from __future__ import annotations

import asyncio
import copy
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from constants import LOG_CHANNEL_ID, PAYMENT_CHANNEL_ID, TIMEZONE
from payment.formatting import format_confirmation
from payment.ledger import PaymentLedger
from payment.models import (
    AcquireResult,
    AppliedPayment,
    BatchMetadata,
    PaymentDraft,
    PreparedPayment,
)
from payment.pipeline import PaymentPipeline
from payment.sources import TextSource, UISource
from utils import B


class FakeAuthor:
    def __init__(self, user_id: int = 635760265975169044, name: str = "jaga", display: str = "jaga"):
        self.id = user_id
        self.name = name
        self._display = display

    def __str__(self) -> str:
        return self._display


class FakeMessage:
    def __init__(
        self,
        *,
        msg_id: int = 123456789,
        content: str = "",
        created_at: datetime | None = None,
        attachments: list[Any] | None = None,
    ):
        self.id = msg_id
        self.content = content
        self.created_at = created_at or datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)
        self.attachments = list(attachments or [])
        self.edits: list[dict[str, Any]] = []
        self.replies: list[dict[str, Any]] = []

    async def edit(self, *, content: Any = ..., view: Any = None, embed: Any = None):
        self.edits.append({"content": content, "view": view, "embed": embed})
        return self

    async def reply(self, content: Any = None, *, view: Any = None, embed: Any = None):
        reply_msg = FakeMessage(msg_id=self.id + 100 + len(self.replies), content=str(content or ""))
        self.replies.append(
            {"content": content, "view": view, "embed": embed, "message": reply_msg}
        )
        return reply_msg


class FakeChannel:
    def __init__(
        self,
        channel_id: int,
        *,
        original_message: FakeMessage | None = None,
        fetch_message_error: Exception | None = None,
        send_error: Exception | None = None,
    ):
        self.id = channel_id
        self.original_message = original_message
        self.fetch_message_error = fetch_message_error
        self.send_error = send_error
        self.sent: list[dict[str, Any]] = []

    async def fetch_message(self, message_id: int):
        if self.fetch_message_error is not None:
            raise self.fetch_message_error
        if self.original_message is not None:
            return self.original_message
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")

    async def send(self, content: Any = None, *, view: Any = None, embed: Any = None):
        if self.send_error is not None:
            raise self.send_error
        msg = FakeMessage(msg_id=2000 + len(self.sent), content=str(content or ""))
        self.sent.append({"content": content, "view": view, "embed": embed, "message": msg})
        return msg


class FakeContext:
    def __init__(
        self,
        content: str,
        *,
        author: FakeAuthor | None = None,
        channel: FakeChannel | None = None,
        msg_id: int = 987654321,
        attachments: list[Any] | None = None,
        reply_hook=None,
    ):
        self.author = author or FakeAuthor()
        self.channel = channel or FakeChannel(PAYMENT_CHANNEL_ID)
        self.message = FakeMessage(msg_id=msg_id, content=content, attachments=attachments)
        self.replies: list[dict[str, Any]] = []
        self._reply_hook = reply_hook

    async def reply(self, content: Any = None, *, view: Any = None, embed: Any = None):
        if self._reply_hook is not None:
            self._reply_hook(content=content, view=view, embed=embed)
        reply_msg = FakeMessage(
            msg_id=self.message.id + 50 + len(self.replies),
            content=str(content or ""),
        )
        self.replies.append(
            {"content": content, "view": view, "embed": embed, "message": reply_msg}
        )
        return reply_msg


class FakeBot:
    def __init__(self, channels: dict[int, FakeChannel]):
        self._channels = channels

    def get_channel(self, channel_id: int):
        return self._channels.get(channel_id)

    async def fetch_channel(self, channel_id: int):
        if channel_id not in self._channels:
            raise RuntimeError(f"Channel {channel_id} not found")
        return self._channels[channel_id]


class FakeLogStore:
    def __init__(
        self,
        *,
        fail_write_payment: bool = False,
        fail_write_manage: bool = False,
        fail_update: bool = False,
    ):
        self.fail_write_payment = fail_write_payment
        self.fail_write_manage = fail_write_manage
        self.fail_update = fail_update
        self.written: list[dict[str, Any]] = []
        self.updated: list[tuple[Any, dict[str, Any]]] = []

    def write_log(self, log_type, channel, entered_by, cmd, timestamp, **kwargs):
        if log_type == "payment" and self.fail_write_payment:
            raise RuntimeError("firestore payment write failed")
        if log_type == "manage" and self.fail_write_manage:
            raise RuntimeError("firestore manage write failed")
        ref = f"log-ref-{len(self.written) + 1}"
        self.written.append(
            {
                "ref": ref,
                "log_type": log_type,
                "channel": channel,
                "entered_by": entered_by,
                "cmd": cmd,
                "timestamp": timestamp,
                "kwargs": copy.deepcopy(kwargs),
            }
        )
        return ref

    def update_log(self, doc_ref, **kwargs):
        if self.fail_update:
            raise RuntimeError("firestore update_log failed")
        self.updated.append((doc_ref, copy.deepcopy(kwargs)))


class ScriptedUndoView:
    def __init__(
        self,
        owner_id: int,
        show_edit_btn: bool,
        response_content: str,
        *,
        action: str = "none",
        undo_user: str = "jaga",
        cancelled_at: datetime | None = None,
        on_wait=None,
    ):
        self.owner_id = owner_id
        self.show_edit_btn = show_edit_btn
        self.response_content = response_content
        self.embed_text = discord.Embed(
            title="Payment record successfully updated!",
            description=response_content,
        )
        self.message: FakeMessage | None = None
        self.undo = False
        self.edit = False
        self.undo_user: str | None = None
        self.cancelled_at: datetime | None = None
        self._action = action
        self._scripted_undo_user = undo_user
        self._scripted_cancelled_at = cancelled_at or datetime(
            2026, 12, 26, 10, 5, 0, tzinfo=timezone.utc
        )
        self._on_wait = on_wait
        self._event = asyncio.Event()

    def trigger_undo(
        self,
        *,
        edit: bool = False,
        user_name: str = "jaga",
        cancelled_at: datetime | None = None,
    ) -> None:
        self.undo = True
        self.edit = edit
        self.undo_user = user_name
        self.cancelled_at = cancelled_at or self._scripted_cancelled_at
        self._event.set()

    def finish_without_undo(self) -> None:
        self._event.set()

    async def wait(self):
        if self._on_wait is not None:
            res = self._on_wait(self)
            if asyncio.iscoroutine(res):
                await res
        if self._action == "undo":
            self.undo = True
            self.edit = False
            self.undo_user = self._scripted_undo_user
            self.cancelled_at = self._scripted_cancelled_at
            return False
        if self._action == "edit":
            self.undo = True
            self.edit = True
            self.undo_user = self._scripted_undo_user
            self.cancelled_at = self._scripted_cancelled_at
            return False
        if self._action == "manual":
            await self._event.wait()
            return not self.undo
        return True


def _make_ledger(initial: dict[str, float] | None = None) -> PaymentLedger:
    return PaymentLedger(
        repo=SimpleNamespace(),
        initial_records=initial or {"jaga": 0.0, "larry": 0.0, "741": 0.0},
        payment_channel_id=PAYMENT_CHANNEL_ID,
        log_channel_id=LOG_CHANNEL_ID,
    )


def test_text_source_newline_after_pm_and_partial_errors():
    ledger = _make_ledger()
    source = TextSource(ledger)

    ctx_newline = FakeContext("!pm\njaga owe larry 80")
    res_newline = asyncio.run(source.acquire(ctx_newline))
    assert res_newline == AcquireResult(
        drafts=[
            PaymentDraft(
                ppl_to_pay="jaga",
                operation_owe=True,
                ppl_get_paid="larry",
                amount=80.0,
                service_charge=False,
                currency="HKD",
                reason="",
            )
        ],
        errors=[],
        allows_edit=False,
    )

    ctx_partial = FakeContext("!pm foo\n\njaga owe larry 80\nbad owe larry 10")
    res_partial = asyncio.run(source.acquire(ctx_partial))
    assert len(res_partial.drafts) == 1
    assert res_partial.drafts[0] == PaymentDraft(
        ppl_to_pay="jaga",
        operation_owe=True,
        ppl_get_paid="larry",
        amount=80.0,
        service_charge=False,
        currency="HKD",
        reason="",
    )
    assert len(res_partial.errors) == 2
    assert res_partial.errors[0].startswith("-# Line 1:")
    assert res_partial.errors[1].startswith("-# Line 4:")
    assert res_partial.allows_edit is False


def test_ui_source_cancel_timeout_and_prev_draft_str_coercion():
    ledger = _make_ledger()
    captured_calls: list[dict[str, Any]] = []

    def make_fake_input_view(mode: str, **overrides):
        class FakeInputView:
            def __init__(
                self,
                owner_id,
                record,
                pay_text="???",
                owe=True,
                paid_text="???",
                amount="0",
                service_charge=False,
                currency="HKD",
                reason="",
            ):
                captured_calls.append(
                    {
                        "owner_id": owner_id,
                        "record": list(record),
                        "pay_text": pay_text,
                        "owe": owe,
                        "paid_text": paid_text,
                        "amount": amount,
                        "service_charge": service_charge,
                        "currency": currency,
                        "reason": reason,
                    }
                )
                self.owner_id = owner_id
                self.pay_text = overrides.get("pay_text", pay_text)
                self.owe = overrides.get("owe", owe)
                self.paid_text = overrides.get("paid_text", paid_text)
                self.amount_text = overrides.get("amount_text", amount)
                self.service_charge = overrides.get("service_charge", service_charge)
                self.currency = overrides.get("currency", currency)
                self.reason = overrides.get("reason", reason)
                self.cancelled = mode == "cancel"
                self.finished = mode == "submit"
                self.embed_text = discord.Embed(title="Payment record", description="")
                self.message: FakeMessage | None = None
                self.description_updated = False

            def update_description(self):
                self.description_updated = True

            async def wait(self):
                return mode == "timeout"

        return FakeInputView

    prev_draft = PaymentDraft("jaga", False, "larry", 10.5, True, "JPY", "ramen")

    # 1) Cancel with prev_draft verifies exact pre-swap args + str(amount) coercion
    ctx_cancel = FakeContext("!pm")
    ui_cancel = UISource(ledger, input_view_cls=make_fake_input_view("cancel"))
    res_cancel = asyncio.run(ui_cancel.acquire(ctx_cancel, prev_draft=prev_draft))
    assert res_cancel == AcquireResult(
        drafts=[], errors=[], allows_edit=True, cancelled=True
    )
    assert len(captured_calls) == 1
    call = captured_calls[0]
    assert call["pay_text"] == "jaga"
    assert call["owe"] is False
    assert call["paid_text"] == "larry"
    assert call["amount"] == "10.5"
    assert isinstance(call["amount"], str)
    assert call["service_charge"] is True
    assert call["currency"] == "JPY"
    assert call["reason"] == "ramen"

    # 2) Timeout replies on menu.message with exact text
    ctx_timeout = FakeContext("!pm")
    ui_timeout = UISource(ledger, input_view_cls=make_fake_input_view("timeout"))
    res_timeout = asyncio.run(ui_timeout.acquire(ctx_timeout))
    assert res_timeout == AcquireResult(
        drafts=[], errors=[], allows_edit=True, timed_out=True
    )
    menu_msg = ctx_timeout.replies[0]["message"]
    assert len(menu_msg.replies) == 1
    assert menu_msg.replies[0]["content"] == B(
        f"> Input closed. <@{ctx_timeout.author.id}> bro gone where?"
    )

    # 3) Submit coerces amount_text to float and sets allows_edit=True
    ctx_submit = FakeContext("!pm")
    ui_submit = UISource(
        ledger,
        input_view_cls=make_fake_input_view(
            "submit",
            pay_text="larry",
            owe=True,
            paid_text="jaga",
            amount_text="42.5",
            service_charge=True,
            currency="HKD",
            reason="dinner",
        ),
    )
    res_submit = asyncio.run(ui_submit.acquire(ctx_submit))
    assert res_submit == AcquireResult(
        drafts=[
            PaymentDraft(
                ppl_to_pay="larry",
                operation_owe=True,
                ppl_get_paid="jaga",
                amount=42.5,
                service_charge=True,
                currency="HKD",
                reason="dinner",
            )
        ],
        errors=[],
        allows_edit=True,
    )
    assert isinstance(res_submit.drafts[0].amount, float)


def test_pipeline_single_line_text_apply_log_and_undo():
    ledger = _make_ledger()
    log_store = FakeLogStore()
    payment_channel = FakeChannel(PAYMENT_CHANNEL_ID)
    log_channel = FakeChannel(LOG_CHANNEL_ID)
    bot = FakeBot({PAYMENT_CHANNEL_ID: payment_channel, LOG_CHANNEL_ID: log_channel})

    undo_views: list[ScriptedUndoView] = []
    balances_before_undo: dict[str, float] = {}

    def on_wait(view: ScriptedUndoView):
        balances_before_undo.update(ledger.records)

    def make_undo_view(owner_id, show_edit_btn, response_content):
        v = ScriptedUndoView(
            owner_id,
            show_edit_btn,
            response_content,
            action="undo",
            undo_user="jaga",
            on_wait=on_wait,
        )
        undo_views.append(v)
        return v

    pipeline = PaymentPipeline(
        ledger,
        log_store,
        exchange_fn=lambda cur, amt: (amt, 1.0),
        undo_view_cls=make_undo_view,
    )
    ctx = FakeContext(
        "!pm larry owe jaga 50 lunch",
        channel=payment_channel,
        msg_id=111222333,
    )

    asyncio.run(pipeline.run_pm_command(bot, ctx))

    # Before undo: balances updated
    assert balances_before_undo == {"jaga": 50.0, "larry": -50.0, "741": 0.0}
    # After undo: balances reversed back to 0.0
    assert ledger.records == {"jaga": 0.0, "larry": 0.0, "741": 0.0}

    # Payment log written with source_message_id and exact command
    payment_logs = [w for w in log_store.written if w["log_type"] == "payment"]
    assert len(payment_logs) == 1
    plog = payment_logs[0]
    assert plog["cmd"] == "!pm larry owe jaga 50 lunch"
    assert plog["channel"] == "payment"
    assert plog["entered_by"] == "jaga"
    assert plog["kwargs"]["source_message_id"] == 111222333
    assert isinstance(plog["kwargs"]["source_message_id"], int)
    assert plog["kwargs"]["payers"] == "larry"
    assert plog["kwargs"]["payees"] == "jaga"
    assert plog["kwargs"]["operation"] == "owe"
    assert plog["kwargs"]["amount"] == 50.0
    assert plog["kwargs"]["reason"] == " (lunch)"
    assert plog["kwargs"]["cancelled"] is False

    # Confirmation edited onto response_msg with content=None and show_edit_btn=False
    assert len(undo_views) == 1
    assert undo_views[0].show_edit_btn is False
    response_msg = ctx.replies[0]["message"]
    assert len(response_msg.edits) == 1
    assert response_msg.edits[0]["content"] is None
    assert response_msg.edits[0]["view"] is undo_views[0]

    # Log channel received apply line then __UNDO__ line
    assert len(log_channel.sent) == 2
    assert log_channel.sent[0]["content"] == "jaga: larry owe jaga $50.0 (lunch)"
    assert (
        log_channel.sent[1]["content"]
        == "jaga: __UNDO__ **[**jaga: larry owe jaga $50.0 (lunch)**]**"
    )

    # Undo updated Firestore payment log and wrote manage undo log
    assert log_store.updated == [(plog["ref"], {"cancelled": True})]
    manage_logs = [w for w in log_store.written if w["log_type"] == "manage"]
    assert len(manage_logs) == 1
    assert manage_logs[0]["cmd"] == "undo"
    assert manage_logs[0]["channel"] == "payment"
    assert manage_logs[0]["kwargs"]["cancelledRecord"] == "jaga: larry owe jaga $50.0 (lunch)"

    # Single-record undo reply
    assert response_msg.replies[-1]["content"] == B("Undo has been executed!")


def test_pipeline_multiline_partial_error_and_reverse_order_undo():
    ledger = _make_ledger()
    transfer_calls: list[tuple[str, str, float]] = []
    orig_apply = ledger.apply_transfer

    def spy_apply(ppl_to_pay, ppl_get_paid, amount, ts):
        transfer_calls.append((ppl_to_pay, ppl_get_paid, amount))
        return orig_apply(ppl_to_pay, ppl_get_paid, amount, ts)

    ledger.apply_transfer = spy_apply  # type: ignore[method-assign]

    log_store = FakeLogStore()
    payment_channel = FakeChannel(PAYMENT_CHANNEL_ID)
    log_channel = FakeChannel(LOG_CHANNEL_ID)
    bot = FakeBot({PAYMENT_CHANNEL_ID: payment_channel, LOG_CHANNEL_ID: log_channel})

    undo_views: list[ScriptedUndoView] = []

    def make_undo_view(owner_id, show_edit_btn, response_content):
        v = ScriptedUndoView(
            owner_id,
            show_edit_btn,
            response_content,
            action="undo",
            undo_user="jaga",
        )
        undo_views.append(v)
        return v

    pipeline = PaymentPipeline(
        ledger,
        log_store,
        exchange_fn=lambda cur, amt: (amt, 1.0),
        undo_view_cls=make_undo_view,
    )
    cmd = "!pm bad\nlarry owe jaga 30\n741 owe jaga 20"
    ctx = FakeContext(cmd, channel=payment_channel, msg_id=444555666)

    asyncio.run(pipeline.run_pm_command(bot, ctx))

    # Partial-error reply sent first, then Processing reply
    assert len(ctx.replies) == 2
    assert "Some lines could not be parsed:" in ctx.replies[0]["content"]
    assert "-# Line 1:" in ctx.replies[0]["content"]

    # Both valid lines applied, then reversed in exact reverse order
    assert transfer_calls == [
        ("larry", "jaga", 30.0),
        ("741", "jaga", 20.0),
        ("jaga", "741", 20.0),
        ("jaga", "larry", 30.0),
    ]
    assert ledger.records == {"jaga": 0.0, "larry": 0.0, "741": 0.0}

    # Both Firestore logs store source_message_id and full command
    payment_logs = [w for w in log_store.written if w["log_type"] == "payment"]
    assert len(payment_logs) == 2
    for plog in payment_logs:
        assert plog["cmd"] == cmd
        assert plog["kwargs"]["source_message_id"] == 444555666

    # edit_message.edit called with content=None
    response_msg = ctx.replies[1]["message"]
    assert len(response_msg.edits) == 1
    assert response_msg.edits[0]["content"] is None
    assert undo_views[0].show_edit_btn is False

    # Logs marked cancelled in reverse order
    assert [ref for ref, _ in log_store.updated] == [
        payment_logs[1]["ref"],
        payment_logs[0]["ref"],
    ]
    assert all(kwargs == {"cancelled": True} for _, kwargs in log_store.updated)

    # Multi-record undo reply
    assert response_msg.replies[-1]["content"] == B("All records have been undone!")


def test_pipeline_ui_payback_edit_reopens_as_entered_not_swapped():
    ledger = _make_ledger()
    log_store = FakeLogStore()
    payment_channel = FakeChannel(PAYMENT_CHANNEL_ID)
    log_channel = FakeChannel(LOG_CHANNEL_ID)
    bot = FakeBot({PAYMENT_CHANNEL_ID: payment_channel, LOG_CHANNEL_ID: log_channel})

    input_view_calls: list[dict[str, Any]] = []
    undo_views: list[ScriptedUndoView] = []
    balances_before_edit: dict[str, float] = {}

    class TwoStepInputView:
        def __init__(
            self,
            owner_id,
            record,
            pay_text="???",
            owe=True,
            paid_text="???",
            amount="0",
            service_charge=False,
            currency="HKD",
            reason="",
        ):
            step = len(input_view_calls)
            input_view_calls.append(
                {
                    "owner_id": owner_id,
                    "record": list(record),
                    "pay_text": pay_text,
                    "owe": owe,
                    "paid_text": paid_text,
                    "amount": amount,
                    "service_charge": service_charge,
                    "currency": currency,
                    "reason": reason,
                }
            )
            self.embed_text = discord.Embed(title="Payment record", description="")
            self.message: FakeMessage | None = None
            if step == 0:
                # User enters: jaga pay back (owe=False) larry $10.0
                self.pay_text = "jaga"
                self.owe = False
                self.paid_text = "larry"
                self.amount_text = "10.0"
                self.service_charge = False
                self.currency = "HKD"
                self.reason = ""
                self.finished = True
                self.cancelled = False
            else:
                # Second panel cancels
                self.pay_text = pay_text
                self.owe = owe
                self.paid_text = paid_text
                self.amount_text = amount
                self.service_charge = service_charge
                self.currency = currency
                self.reason = reason
                self.finished = False
                self.cancelled = True

        def update_description(self):
            pass

        async def wait(self):
            return False

    def on_wait(view: ScriptedUndoView):
        balances_before_edit.update(ledger.records)

    def make_undo_view(owner_id, show_edit_btn, response_content):
        v = ScriptedUndoView(
            owner_id,
            show_edit_btn,
            response_content,
            action="edit",
            undo_user="jaga",
            on_wait=on_wait,
        )
        undo_views.append(v)
        return v

    pipeline = PaymentPipeline(
        ledger,
        log_store,
        exchange_fn=lambda cur, amt: (amt, 1.0),
        undo_view_cls=make_undo_view,
        input_view_cls=TwoStepInputView,
    )
    ctx = FakeContext("!pm", channel=payment_channel, msg_id=777888999)

    asyncio.run(pipeline.run_pm_command(bot, ctx))

    # Post-swap ledger mutation before edit: larry=-10, jaga=10
    assert balances_before_edit == {"jaga": 10.0, "larry": -10.0, "741": 0.0}
    # Pre-swap display log_content
    assert log_channel.sent[0]["content"] == "jaga: jaga pay back larry $10.0"
    assert undo_views[0].show_edit_btn is True

    # Edit reopened second InputView with pre-swap as-entered values and str(amount)
    assert len(input_view_calls) == 2
    second = input_view_calls[1]
    assert second["pay_text"] == "jaga"
    assert second["owe"] is False
    assert second["paid_text"] == "larry"
    assert second["amount"] == "10.0"
    assert isinstance(second["amount"], str)

    # Balances returned to 0.0 after undo-for-edit
    assert ledger.records == {"jaga": 0.0, "larry": 0.0, "741": 0.0}
    # Second panel cancelled
    assert ctx.replies[-1]["content"] == B("Process cancelled!")


def test_pipeline_pm_warning_reply_before_undo_wait_and_survives_warning_or_undo_log_failure():
    # Sub-case 1: LOG_CHANNEL_ID send fails during !pm -> warning replied BEFORE undo_view.wait()
    ledger1 = _make_ledger()
    log_store1 = FakeLogStore()
    payment_ch1 = FakeChannel(PAYMENT_CHANNEL_ID)
    log_ch1 = FakeChannel(LOG_CHANNEL_ID, send_error=RuntimeError("log channel down"))
    bot1 = FakeBot({PAYMENT_CHANNEL_ID: payment_ch1, LOG_CHANNEL_ID: log_ch1})

    events1: list[str] = []

    def reply_hook1(*, content=None, view=None, embed=None):
        if isinstance(content, str) and "⚠️" in content:
            events1.append("warning_reply")

    def on_wait1(view: ScriptedUndoView):
        events1.append("undo_wait")

    pipeline1 = PaymentPipeline(
        ledger1,
        log_store1,
        exchange_fn=lambda cur, amt: (amt, 1.0),
        undo_view_cls=lambda o, e, c: ScriptedUndoView(
            o, e, c, action="undo", on_wait=on_wait1
        ),
    )
    ctx1 = FakeContext(
        "!pm larry owe jaga 25",
        channel=payment_ch1,
        msg_id=101,
        reply_hook=reply_hook1,
    )
    asyncio.run(pipeline1.run_pm_command(bot1, ctx1))

    assert events1 == ["warning_reply", "undo_wait"]
    assert any("⚠️" in str(r["content"]) and "log channel" in str(r["content"]) for r in ctx1.replies)
    assert ledger1.records == {"jaga": 0.0, "larry": 0.0, "741": 0.0}
    assert ctx1.replies[0]["message"].replies[-1]["content"] == B("Undo has been executed!")

    # Sub-case 2: write_log fails during !pm -> warning replied BEFORE undo_view.wait(), undo still works
    ledger2 = _make_ledger()
    log_store2 = FakeLogStore(fail_write_payment=True)
    payment_ch2 = FakeChannel(PAYMENT_CHANNEL_ID)
    log_ch2 = FakeChannel(LOG_CHANNEL_ID)
    bot2 = FakeBot({PAYMENT_CHANNEL_ID: payment_ch2, LOG_CHANNEL_ID: log_ch2})

    events2: list[str] = []

    def reply_hook2(*, content=None, view=None, embed=None):
        if isinstance(content, str) and "⚠️" in content:
            events2.append("warning_reply")

    def on_wait2(view: ScriptedUndoView):
        events2.append("undo_wait")

    pipeline2 = PaymentPipeline(
        ledger2,
        log_store2,
        exchange_fn=lambda cur, amt: (amt, 1.0),
        undo_view_cls=lambda o, e, c: ScriptedUndoView(
            o, e, c, action="undo", on_wait=on_wait2
        ),
    )
    ctx2 = FakeContext(
        "!pm larry owe jaga 25",
        channel=payment_ch2,
        msg_id=102,
        reply_hook=reply_hook2,
    )
    asyncio.run(pipeline2.run_pm_command(bot2, ctx2))

    assert events2 == ["warning_reply", "undo_wait"]
    assert any(
        "⚠️" in str(r["content"]) and "Firestore payment logs" in str(r["content"])
        for r in ctx2.replies
    )
    assert ledger2.records == {"jaga": 0.0, "larry": 0.0, "741": 0.0}
    assert ctx2.replies[0]["message"].replies[-1]["content"] == B("Undo has been executed!")

    # Sub-case 3: on_warnings itself raises AND update_log / manage write_log raise during Undo
    ledger3 = _make_ledger()
    log_store3 = FakeLogStore(fail_update=True, fail_write_manage=True)
    payment_ch3 = FakeChannel(PAYMENT_CHANNEL_ID)
    log_ch3 = FakeChannel(LOG_CHANNEL_ID, send_error=RuntimeError("log channel down"))
    bot3 = FakeBot({PAYMENT_CHANNEL_ID: payment_ch3, LOG_CHANNEL_ID: log_ch3})

    on_warnings_called = False

    async def failing_on_warnings(warnings: list[str]) -> None:
        nonlocal on_warnings_called
        on_warnings_called = True
        raise RuntimeError("discord reply failed for warnings")

    edit_msg3 = FakeMessage(msg_id=303)
    pipeline3 = PaymentPipeline(
        ledger3,
        log_store3,
        exchange_fn=lambda cur, amt: (amt, 1.0),
        undo_view_cls=lambda o, e, c: ScriptedUndoView(o, e, c, action="undo"),
    )
    prepared3 = [
        PreparedPayment(
            draft=None,
            payers="larry",
            payees="jaga",
            operation_text="owe",
            actual_amount=40.0,
            reason_text="",
            log_content="jaga: larry owe jaga $40.0",
        )
    ]
    meta3 = BatchMetadata(
        author_id=635760265975169044,
        author_name="jaga",
        channel_label="payment",
        command_text="!pm larry owe jaga 40",
        timestamp=datetime(2026, 12, 26, 10, 0, 0, tzinfo=TIMEZONE),
        source_message_id=303,
        log_channel_id=LOG_CHANNEL_ID,
    )
    result3 = asyncio.run(
        pipeline3.execute_batch(
            prepared3,
            meta3,
            bot=bot3,
            edit_message=edit_msg3,
            wait_for_undo=True,
            on_warnings=failing_on_warnings,
        )
    )
    assert on_warnings_called is True
    assert len(result3.warnings) == 1
    # Undo still ran, reversed balances contiguously, and replied despite update_log & manage write_log errors
    assert ledger3.records == {"jaga": 0.0, "larry": 0.0, "741": 0.0}
    assert edit_msg3.replies[-1]["content"] == B("Undo has been executed!")

    # Sub-case 4: Multi-record undo where first update_log fails still logs remaining item and replies
    ledger4 = _make_ledger()
    log_store4 = FakeLogStore()
    fail_once = {"triggered": False}
    orig_update = log_store4.update_log

    def fail_first_update(doc_ref, **kwargs):
        if not fail_once["triggered"]:
            fail_once["triggered"] = True
            raise RuntimeError("transient update_log failure on first undone record")
        return orig_update(doc_ref, **kwargs)

    log_store4.update_log = fail_first_update  # type: ignore[method-assign]
    payment_ch4 = FakeChannel(PAYMENT_CHANNEL_ID)
    log_ch4 = FakeChannel(LOG_CHANNEL_ID)
    bot4 = FakeBot({PAYMENT_CHANNEL_ID: payment_ch4, LOG_CHANNEL_ID: log_ch4})
    edit_msg4 = FakeMessage(msg_id=304)
    pipeline4 = PaymentPipeline(
        ledger4,
        log_store4,
        exchange_fn=lambda cur, amt: (amt, 1.0),
        undo_view_cls=lambda o, e, c: ScriptedUndoView(o, e, c, action="undo"),
    )
    prepared4 = [
        PreparedPayment(
            draft=None,
            payers="larry",
            payees="jaga",
            operation_text="owe",
            actual_amount=30.0,
            reason_text="",
            log_content="jaga: larry owe jaga $30.0",
        ),
        PreparedPayment(
            draft=None,
            payers="741",
            payees="jaga",
            operation_text="owe",
            actual_amount=20.0,
            reason_text="",
            log_content="jaga: 741 owe jaga $20.0",
        ),
    ]
    asyncio.run(
        pipeline4.execute_batch(
            prepared4,
            meta3,
            bot=bot4,
            edit_message=edit_msg4,
            wait_for_undo=True,
        )
    )
    assert ledger4.records == {"jaga": 0.0, "larry": 0.0, "741": 0.0}
    # Second reversed item (ref-1) still got updated, both manage logs written, and reply sent
    assert log_store4.updated == [("log-ref-1", {"cancelled": True})]
    manage_logs4 = [w for w in log_store4.written if w["log_type"] == "manage"]
    assert len(manage_logs4) == 2
    assert edit_msg4.replies[-1]["content"] == B("All records have been undone!")


def test_pipeline_non_blocking_web_execute_batch_with_reply_fallback_and_image_embed():
    async def _run():
        ledger = _make_ledger()
        log_store = FakeLogStore()
        # Original message missing -> triggers discord.NotFound -> falls back to channel.send
        payment_ch = FakeChannel(PAYMENT_CHANNEL_ID, original_message=None)
        log_ch = FakeChannel(LOG_CHANNEL_ID)
        bot = FakeBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})

        undo_views: list[ScriptedUndoView] = []
        tracked_tasks: list[asyncio.Task] = []

        def track(coro):
            task = asyncio.create_task(coro)
            tracked_tasks.append(task)
            return task

        def make_undo_view(owner_id, show_edit_btn, response_content):
            v = ScriptedUndoView(owner_id, show_edit_btn, response_content, action="manual")
            undo_views.append(v)
            return v

        pipeline = PaymentPipeline(
            ledger,
            log_store,
            exchange_fn=lambda cur, amt: (amt, 1.0),
            undo_view_cls=make_undo_view,
            task_tracker=track,
        )
        applied_latched = False

        def mark_applied():
            nonlocal applied_latched
            applied_latched = True

        prepared = [
            PreparedPayment(
                draft=None,
                payers="larry",
                payees="jaga",
                operation_text="owe",
                actual_amount=65.0,
                reason_text=" (Ichiran)",
                log_content="jaga: larry owe jaga $65.0 (Ichiran)",
            )
        ]
        meta = BatchMetadata(
            author_id=635760265975169044,
            author_name="jaga",
            channel_label="payment",
            command_text="!pm (image) Ichiran",
            timestamp=datetime(2026, 12, 26, 10, 0, 0, tzinfo=TIMEZONE),
            source_message_id=555,
            allows_edit=False,
            embed_image_url="https://cdn.example/r.png",
            extra_log_fields={"sessionId": "sess-1"},
            log_channel_id=LOG_CHANNEL_ID,
            main_payment_channel_id=PAYMENT_CHANNEL_ID,
        )

        result = await pipeline.execute_batch(
            prepared,
            meta,
            bot=bot,
            reply_to=(PAYMENT_CHANNEL_ID, 555),
            wait_for_undo=False,
            on_applied=mark_applied,
        )

        assert applied_latched is True
        assert result.warnings == []
        assert result.undo_task is not None
        assert not result.undo_task.done()
        assert tracked_tasks == [result.undo_task]
        assert ledger.records == {"jaga": 65.0, "larry": -65.0, "741": 0.0}

        # write_log received source_message_id=555 and sessionId="sess-1"
        payment_logs = [w for w in log_store.written if w["log_type"] == "payment"]
        assert len(payment_logs) == 1
        assert payment_logs[0]["kwargs"]["source_message_id"] == 555
        assert payment_logs[0]["kwargs"]["sessionId"] == "sess-1"

        # Fallback to channel.send happened and embed image URL was set
        assert len(payment_ch.sent) == 1
        assert len(undo_views) == 1
        assert undo_views[0].embed_text.image.url == "https://cdn.example/r.png"
        assert log_ch.sent[0]["content"] == "jaga: larry owe jaga $65.0 (Ichiran)"

        # Trigger background undo
        undo_views[0].trigger_undo(user_name="jaga")
        await result.undo_task

        assert ledger.records == {"jaga": 0.0, "larry": 0.0, "741": 0.0}
        assert log_store.updated == [(payment_logs[0]["ref"], {"cancelled": True})]
        manage_logs = [w for w in log_store.written if w["log_type"] == "manage"]
        assert len(manage_logs) == 1
        assert manage_logs[0]["channel"] == "payment"
        assert payment_ch.sent[0]["message"].replies[-1]["content"] == B(
            "Undo has been executed!"
        )

        # Also test reply_to delivery failure skips Steps 5-6 and appends exact warning
        ledger_fail = _make_ledger()
        log_store_fail = FakeLogStore()
        log_ch_fail = FakeChannel(LOG_CHANNEL_ID)
        bot_fail = FakeBot({LOG_CHANNEL_ID: log_ch_fail})  # PAYMENT_CHANNEL_ID missing
        pipeline_fail = PaymentPipeline(
            ledger_fail,
            log_store_fail,
            undo_view_cls=make_undo_view,
            task_tracker=track,
        )
        res_fail = await pipeline_fail.execute_batch(
            prepared,
            meta,
            bot=bot_fail,
            reply_to=(PAYMENT_CHANNEL_ID, 555),
            wait_for_undo=False,
        )
        assert ledger_fail.records == {"jaga": 65.0, "larry": -65.0, "741": 0.0}
        assert res_fail.undo_task is None
        assert res_fail.warnings == [
            "Balances were recorded, but posting the Discord confirmation failed."
        ]
        assert log_ch_fail.sent == []

    asyncio.run(_run())


def test_pipeline_routes_pm_with_image_to_receipt_starter_and_inline_text_with_image_to_text():
    ledger = _make_ledger()
    log_store = FakeLogStore()
    payment_ch = FakeChannel(PAYMENT_CHANNEL_ID)
    log_ch = FakeChannel(LOG_CHANNEL_ID)
    bot = FakeBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})

    started: list[tuple[Any, Any, str]] = []

    async def fake_receipt_starter(ctx, attachment, title_hint: str) -> None:
        started.append((ctx, attachment, title_hint))

    pipeline = PaymentPipeline(
        ledger,
        log_store,
        exchange_fn=lambda cur, amt: (amt, 1.0),
        undo_view_cls=lambda o, e, c: ScriptedUndoView(o, e, c, action="none"),
    )

    image_att = SimpleNamespace(
        content_type="image/jpeg",
        filename="receipt.jpg",
        url="https://cdn.example/receipt.jpg",
    )

    # 1) !pm dinner + image -> receipt_starter called, ledger untouched
    ctx_img = FakeContext(
        "!pm dinner",
        channel=payment_ch,
        msg_id=801,
        attachments=[image_att],
    )
    asyncio.run(pipeline.run_pm_command(bot, ctx_img, receipt_starter=fake_receipt_starter))
    assert started == [(ctx_img, image_att, "dinner")]
    assert ledger.records == {"jaga": 0.0, "larry": 0.0, "741": 0.0}
    assert log_store.written == []

    # 2) !pm larry owe jaga 50 + image -> text payment applied, source_message_id stored, receipt_starter NOT called
    started.clear()
    ctx_txt_img = FakeContext(
        "!pm larry owe jaga 50",
        channel=payment_ch,
        msg_id=802,
        attachments=[image_att],
    )
    asyncio.run(
        pipeline.run_pm_command(bot, ctx_txt_img, receipt_starter=fake_receipt_starter)
    )
    assert started == []
    assert ledger.records == {"jaga": 50.0, "larry": -50.0, "741": 0.0}
    assert len(log_store.written) == 1
    assert log_store.written[0]["kwargs"]["source_message_id"] == 802


def test_pipeline_from_payment_ops_dict_and_namespace():
    calls = {"payment": [], "write": [], "update": []}

    def payment_handling(p, q, amt, ts):
        calls["payment"].append((p, q, amt))
        return f"-# **{p}** -> **{q}** ${amt}\n"

    def write_log(log_type, channel, entered_by, cmd, ts, **kwargs):
        ref = f"ref-{len(calls['write']) + 1}"
        calls["write"].append((log_type, channel, entered_by, cmd, kwargs))
        return ref

    def update_log(ref, **kwargs):
        calls["update"].append((ref, kwargs))

    ops_dict = {
        "user_list": ["jaga", "larry"],
        "payment_handling": payment_handling,
        "exchange_currency": lambda cur, amt: (amt * 0.05, 0.05),
        "write_log": write_log,
        "update_log": update_log,
        "undo_view_cls": lambda o, e, c: ScriptedUndoView(o, e, c, action="undo"),
    }
    p_dict = PaymentPipeline.from_payment_ops(ops_dict)
    assert p_dict.users == ["jaga", "larry"]
    assert p_dict.exchange_fn("JPY", 100.0) == (5.0, 0.05)
    assert p_dict.build_reason_text("lunch") == " (lunch)"
    assert p_dict.build_currency_text("JPY", 0.05) == " [JPY(1) -> HKD(0.05)]"

    ops_ns = SimpleNamespace(
        **ops_dict,
        build_reason_text=lambda r: f" [{r}]",
        build_currency_text=lambda c, r: f" <{c}:{r}>",
    )
    p_ns = PaymentPipeline.from_payment_ops(ops_ns)
    assert p_ns.users == ["jaga", "larry"]
    assert p_ns.build_reason_text("lunch") == " [lunch]"
    assert p_ns.build_currency_text("JPY", 0.05) == " <JPY:0.05>"

    # Verify execute_batch works end-to-end through from_payment_ops adapter
    payment_ch = FakeChannel(PAYMENT_CHANNEL_ID)
    log_ch = FakeChannel(LOG_CHANNEL_ID)
    bot = FakeBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})
    edit_msg = FakeMessage(msg_id=901)
    prepared = asyncio.run(
        p_dict.prepare_drafts(
            [PaymentDraft("larry", True, "jaga", 100.0, True, "JPY", "ramen")],
            author_name="jaga",
        )
    )
    assert len(prepared) == 1
    assert prepared[0].actual_amount == 5.5
    assert (
        prepared[0].log_content
        == "jaga: larry owe jaga $5.5 (ramen) [JPY(1) -> HKD(0.05)]"
    )
    meta = BatchMetadata(
        author_id=1,
        author_name="jaga",
        channel_label="payment",
        command_text="!pm larry owe jaga 100 -jpy sc ramen",
        timestamp=datetime(2026, 12, 26, 10, 0, 0, tzinfo=TIMEZONE),
        source_message_id=901,
        log_channel_id=LOG_CHANNEL_ID,
    )
    asyncio.run(p_dict.execute_batch(prepared, meta, bot=bot, edit_message=edit_msg))
    assert calls["payment"] == [("larry", "jaga", 5.5), ("jaga", "larry", 5.5)]
    assert calls["update"] == [("ref-1", {"cancelled": True})]


def test_importing_pipeline_and_sources_has_no_eager_firebase_or_payment_logic_imports():
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    code = (
        "import sys\n"
        "import payment.sources\n"
        "import payment.sources.text\n"
        "import payment.sources.ui\n"
        "import payment.pipeline\n"
        "assert 'firebase_manager' not in sys.modules, 'firebase_manager imported eagerly'\n"
        "assert 'payment.payment_logic' not in sys.modules, 'payment.payment_logic imported eagerly'\n"
        "assert 'session_service' not in sys.modules, 'session_service imported eagerly'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


def test_pipeline_edit_and_non_edit_undo_survive_reply_failure():
    # 1) Edit undo: reply raises -> update_log, __UNDO__, manage write_log, and on_edit still run
    ledger = _make_ledger()
    log_store = FakeLogStore()
    payment_ch = FakeChannel(PAYMENT_CHANNEL_ID)
    log_ch = FakeChannel(LOG_CHANNEL_ID)
    bot = FakeBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})

    class FailingReplyMessage(FakeMessage):
        async def reply(self, content: Any = None, *, view: Any = None, embed: Any = None):
            raise RuntimeError("discord reply failed")

    edit_msg = FailingReplyMessage(msg_id=501)
    draft = PaymentDraft("larry", True, "jaga", 35.0, False, "HKD", "coffee")
    prepared = [
        PreparedPayment(
            draft=draft,
            payers="larry",
            payees="jaga",
            operation_text="owe",
            actual_amount=35.0,
            reason_text=" (coffee)",
            log_content="jaga: larry owe jaga $35.0 (coffee)",
        )
    ]
    meta = BatchMetadata(
        author_id=635760265975169044,
        author_name="jaga",
        channel_label="payment",
        command_text="!pm",
        timestamp=datetime(2026, 12, 26, 10, 0, 0, tzinfo=TIMEZONE),
        source_message_id=501,
        allows_edit=True,
        log_channel_id=LOG_CHANNEL_ID,
    )
    edited_drafts: list[PaymentDraft | None] = []

    async def on_edit(prev_draft: PaymentDraft | None) -> None:
        edited_drafts.append(prev_draft)

    pipeline = PaymentPipeline(
        ledger,
        log_store,
        exchange_fn=lambda cur, amt: (amt, 1.0),
        undo_view_cls=lambda o, e, c: ScriptedUndoView(
            o, e, c, action="edit", undo_user="jaga"
        ),
    )

    asyncio.run(
        pipeline.execute_batch(
            prepared,
            meta,
            bot=bot,
            edit_message=edit_msg,
            wait_for_undo=True,
            on_edit=on_edit,
        )
    )

    assert ledger.records == {"jaga": 0.0, "larry": 0.0, "741": 0.0}
    payment_logs = [w for w in log_store.written if w["log_type"] == "payment"]
    assert len(payment_logs) == 1
    assert log_store.updated == [(payment_logs[0]["ref"], {"cancelled": True})]
    assert len(log_ch.sent) == 2
    assert (
        log_ch.sent[1]["content"]
        == "jaga: __UNDO__ **[**jaga: larry owe jaga $35.0 (coffee)**]**"
    )
    manage_logs = [w for w in log_store.written if w["log_type"] == "manage"]
    assert len(manage_logs) == 1
    assert manage_logs[0]["cmd"] == "undo"
    assert manage_logs[0]["kwargs"]["cancelledRecord"] == "jaga: larry owe jaga $35.0 (coffee)"
    assert edited_drafts == [draft]

    # 2) Non-edit undo: reply raises -> undo completes without raising
    ledger2 = _make_ledger()
    log_store2 = FakeLogStore()
    log_ch2 = FakeChannel(LOG_CHANNEL_ID)
    bot2 = FakeBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch2})
    edit_msg2 = FailingReplyMessage(msg_id=502)
    pipeline2 = PaymentPipeline(
        ledger2,
        log_store2,
        exchange_fn=lambda cur, amt: (amt, 1.0),
        undo_view_cls=lambda o, e, c: ScriptedUndoView(
            o, e, c, action="undo", undo_user="jaga"
        ),
    )
    asyncio.run(
        pipeline2.execute_batch(
            prepared,
            meta,
            bot=bot2,
            edit_message=edit_msg2,
            wait_for_undo=True,
        )
    )
    assert ledger2.records == {"jaga": 0.0, "larry": 0.0, "741": 0.0}
    assert len(log_store2.updated) == 1
    assert len(log_ch2.sent) == 2


def test_pipeline_on_applied_latches_on_mid_batch_failure_only():
    meta = BatchMetadata(
        author_id=635760265975169044,
        author_name="jaga",
        channel_label="payment",
        command_text="!pm batch",
        timestamp=datetime(2026, 12, 26, 10, 0, 0, tzinfo=TIMEZONE),
        source_message_id=600,
        log_channel_id=LOG_CHANNEL_ID,
    )
    prepared = [
        PreparedPayment(
            draft=None,
            payers="larry",
            payees="jaga",
            operation_text="owe",
            actual_amount=30.0,
            reason_text="",
            log_content="jaga: larry owe jaga $30.0",
        ),
        PreparedPayment(
            draft=None,
            payers="741",
            payees="jaga",
            operation_text="owe",
            actual_amount=20.0,
            reason_text="",
            log_content="jaga: 741 owe jaga $20.0",
        ),
    ]
    bot = FakeBot({PAYMENT_CHANNEL_ID: FakeChannel(PAYMENT_CHANNEL_ID)})

    # (a) Item 0 raises -> on_applied is NOT called
    ledger_fail_first = _make_ledger()

    def raise_on_first(ppl_to_pay, ppl_get_paid, amount, ts):
        raise RuntimeError("item 0 failed")

    ledger_fail_first.apply_transfer = raise_on_first  # type: ignore[method-assign]
    pipeline_first = PaymentPipeline(
        ledger_fail_first,
        FakeLogStore(),
        undo_view_cls=lambda o, e, c: ScriptedUndoView(o, e, c, action="none"),
    )
    called_first = 0

    def latch_first() -> None:
        nonlocal called_first
        called_first += 1

    with pytest.raises(RuntimeError, match="item 0 failed"):
        asyncio.run(
            pipeline_first.execute_batch(
                prepared,
                meta,
                bot=bot,
                edit_message=FakeMessage(msg_id=601),
                on_applied=latch_first,
            )
        )
    assert called_first == 0
    assert ledger_fail_first.records == {"jaga": 0.0, "larry": 0.0, "741": 0.0}

    # (b) Item 0 succeeds and item 1 raises -> on_applied IS called before exception propagates
    ledger_fail_second = _make_ledger()
    orig_apply = ledger_fail_second.apply_transfer
    call_count = 0

    def raise_on_second(ppl_to_pay, ppl_get_paid, amount, ts):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("item 1 failed")
        return orig_apply(ppl_to_pay, ppl_get_paid, amount, ts)

    ledger_fail_second.apply_transfer = raise_on_second  # type: ignore[method-assign]
    pipeline_second = PaymentPipeline(
        ledger_fail_second,
        FakeLogStore(),
        undo_view_cls=lambda o, e, c: ScriptedUndoView(o, e, c, action="none"),
    )
    called_second = 0

    def latch_second() -> None:
        nonlocal called_second
        called_second += 1

    with pytest.raises(RuntimeError, match="item 1 failed"):
        asyncio.run(
            pipeline_second.execute_batch(
                prepared,
                meta,
                bot=bot,
                edit_message=FakeMessage(msg_id=602),
                on_applied=latch_second,
            )
        )
    assert called_second == 1
    assert ledger_fail_second.records == {"jaga": 30.0, "larry": -30.0, "741": 0.0}


class FakeGuildLogStore(FakeLogStore):
    """Fake log store supporting write_guild_log alongside legacy write_log."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.guild_written: list[dict[str, Any]] = []

    def write_guild_log(
        self,
        guild_id: str,
        log_type: str,
        channel: str,
        channel_id: int,
        entered_by: str,
        cmd: str,
        timestamp: datetime,
        *,
        ledger_id: str = "main",
        ledger_name: str = "server",
        **kwargs: Any,
    ):
        if log_type == "payment" and self.fail_write_payment:
            raise RuntimeError("firestore payment write failed")
        if log_type == "manage" and self.fail_write_manage:
            raise RuntimeError("firestore manage write failed")
        ref = f"guild-log-ref-{len(self.guild_written) + 1}"
        self.guild_written.append(
            {
                "ref": ref,
                "guild_id": guild_id,
                "log_type": log_type,
                "channel": channel,
                "channel_id": channel_id,
                "entered_by": entered_by,
                "cmd": cmd,
                "timestamp": timestamp,
                "ledger_id": ledger_id,
                "ledger_name": ledger_name,
                "kwargs": copy.deepcopy(kwargs),
            }
        )
        return ref


def _make_guild_state_with_japan():
    from payment.guild_runtime import GuildState

    main_ledger = PaymentLedger(
        repo=SimpleNamespace(),
        initial_records={"jaga": 0.0, "larry": 0.0, "tom": 0.0},
        guild_id="guild-1",
        ledger_id="main",
        name="server",
        is_main=True,
        base_currency="HKD",
        payment_channel_id=1001,
        log_channel_id=2001,
    )
    japan_ledger = PaymentLedger(
        repo=SimpleNamespace(),
        initial_records={"jaga": 0.0, "larry": 0.0},
        guild_id="guild-1",
        ledger_id="grp-japan-uuid",
        name="japan",
        is_main=False,
        base_currency="JPY",
        payment_channel_id=1002,
        log_channel_id=2002,
    )
    state = GuildState(
        guild_id="guild-1",
        active=True,
        setup_complete=True,
        users={
            "jaga": "635760265975169044",
            "larry": "641546398764105759",
            "tom": "707067744851329077",
        },
        main_ledger=main_ledger,
        groups={japan_ledger.ledger_id: japan_ledger},
    )
    return state, main_ledger, japan_ledger


def test_input_view_switch_ledger_prunes_non_members_and_updates_currency():
    from payment.payment_ui import (
        AmountModal,
        InputView,
        SelectLedger,
        UndoView,
        list_to_options,
    )

    user_map = {
        "jaga": "635760265975169044",
        "larry": "641546398764105759",
        "tom": "707067744851329077",
    }
    main_scope = {
        "ledgerId": "main",
        "name": "server",
        "isMain": True,
        "baseCurrency": "HKD",
        "users": ["larry", "tom", "jaga"],
        "defaultPayer": "jaga",
    }
    japan_scope = {
        "ledgerId": "grp-japan-uuid",
        "name": "japan",
        "isMain": False,
        "baseCurrency": "JPY",
        "users": ["jaga", "larry"],
        "defaultPayer": "jaga",
    }

    async def _run():
        # list_to_options uses user_discord_map to place owner first
        opts = list_to_options(["larry", "tom", "jaga"], 635760265975169044, user_map)
        assert [o.value for o in opts] == ["jaga", "larry", "tom"]

        # 1) Select pay_text="jaga,tom", paid_text="larry" on main (HKD), then switch to japan (JPY)
        view = InputView(
            635760265975169044,
            main_scope["users"],
            pay_text="jaga,tom",
            owe=True,
            paid_text="larry",
            amount="100",
            service_charge=False,
            currency="HKD",
            reason="",
            user_discord_map=user_map,
            base_currency="HKD",
            scopes=[main_scope, japan_scope],
            ledger_id="main",
            ledger_name="server",
            is_main=True,
        )
        view.update_description()

        ledger_selects = [c for c in view.children if isinstance(c, SelectLedger)]
        assert len(ledger_selects) == 1
        assert ledger_selects[0].row == 4
        assert "Server · HKD" in (view.embed_text.title or "")

        view.switch_ledger(japan_scope)
        assert view.ledger_id == "grp-japan-uuid"
        assert view.ledger_name == "japan"
        assert view.is_main is False
        assert view.pay_text == "jaga"
        assert view.paid_text == "larry"
        assert view.currency == "JPY"
        assert view.base_currency == "JPY"
        assert "japan · JPY" in (view.embed_text.title or "")
        assert [o.value for o in view.ppl_to_pay_menu.options] == ["jaga", "larry"]
        assert view.ppl_to_pay_menu.max_values == 2
        assert [o.value for o in view.person_get_paid_menu.options] == ["jaga", "larry"]
        assert view.enter_btn.disabled is False

        # AmountModal placeholder syncs to active base_currency
        modal = AmountModal(
            view.amount_text, view.reason, view.currency, base_currency=view.base_currency
        )
        assert modal.currency_textinput.placeholder == "JPY"

        # 2) Switching when paid_text="tom" (non-member in japan) resets paid_text to "???" and disables enter_btn
        view2 = InputView(
            635760265975169044,
            main_scope["users"],
            pay_text="jaga",
            owe=True,
            paid_text="tom",
            amount="100",
            currency="HKD",
            user_discord_map=user_map,
            base_currency="HKD",
            scopes=[main_scope, japan_scope],
            ledger_id="main",
            ledger_name="server",
            is_main=True,
        )
        view2.update_description()
        assert view2.enter_btn.disabled is False

        view2.switch_ledger(japan_scope)
        assert view2.paid_text == "???"
        assert view2.enter_btn.disabled is True

        # 3) > 24 custom groups caps SelectLedger at 25 options (main + first 24) and sets footer note
        many_scopes = [main_scope] + [
            {
                "ledgerId": f"grp-{i}",
                "name": f"trip_{i:02d}",
                "isMain": False,
                "baseCurrency": "JPY",
                "users": ["jaga", "larry"],
                "defaultPayer": "jaga",
            }
            for i in range(26)
        ]
        view_many = InputView(
            635760265975169044,
            main_scope["users"],
            user_discord_map=user_map,
            base_currency="HKD",
            scopes=many_scopes,
            ledger_id="main",
            ledger_name="server",
            is_main=True,
        )
        many_selects = [c for c in view_many.children if isinstance(c, SelectLedger)]
        assert len(many_selects) == 1
        assert len(many_selects[0].options) == 25
        assert many_selects[0].options[0].value == "main"
        assert view_many.embed_text.footer.text is not None
        assert "-g" in view_many.embed_text.footer.text

        # 4) UndoView supports custom title kwarg
        uv = UndoView(
            635760265975169044,
            False,
            "content",
            title="Payment record successfully updated! [japan · JPY]",
        )
        assert uv.embed_text.title == "Payment record successfully updated! [japan · JPY]"

    asyncio.run(_run())


def test_run_pm_command_routes_group_flag_and_group_log_channel():
    guild_state, main_ledger, japan_ledger = _make_guild_state_with_japan()
    log_store = FakeGuildLogStore()
    main_pay_ch = FakeChannel(1001)
    main_log_ch = FakeChannel(2001)
    japan_pay_ch = FakeChannel(1002)
    japan_log_ch = FakeChannel(2002)
    bot = FakeBot(
        {
            1001: main_pay_ch,
            2001: main_log_ch,
            1002: japan_pay_ch,
            2002: japan_log_ch,
        }
    )

    undo_views: list[ScriptedUndoView] = []

    def make_undo_view(owner_id, show_edit_btn, response_content, *, title=""):
        v = ScriptedUndoView(owner_id, show_edit_btn, response_content, action="none")
        if title:
            v.embed_text.title = title
        undo_views.append(v)
        return v

    pipeline = PaymentPipeline(
        main_ledger,
        log_store,
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
        undo_view_cls=make_undo_view,
    )
    ctx = FakeContext(
        "!pm -g japan larry owe jaga 500 ramen",
        channel=main_pay_ch,
        msg_id=314159,
    )

    asyncio.run(pipeline.run_pm_command(bot, ctx, guild_state=guild_state))

    # japan ledger mutated; main ledger completely untouched
    assert japan_ledger.records == {"jaga": 500.0, "larry": -500.0}
    assert main_ledger.records == {"jaga": 0.0, "larry": 0.0, "tom": 0.0}

    # Audit log posted to japan.log_channel_id (2002), not main.log_channel_id (2001)
    assert main_log_ch.sent == []
    assert len(japan_log_ch.sent) == 1
    assert japan_log_ch.sent[0]["content"] == "[japan] jaga: larry owe jaga $500.0 JPY (ramen)"

    # write_guild_log called with japan metadata & JPY currency
    assert log_store.written == []
    assert len(log_store.guild_written) == 1
    glog = log_store.guild_written[0]
    assert glog["guild_id"] == "guild-1"
    assert glog["log_type"] == "payment"
    assert glog["channel"] == "payment"
    assert glog["channel_id"] == 1001
    assert glog["ledger_id"] == japan_ledger.ledger_id
    assert glog["ledger_name"] == "japan"
    assert glog["kwargs"]["currency"] == "JPY"
    assert glog["kwargs"]["amount"] == 500.0
    assert glog["kwargs"]["payers"] == "larry"
    assert glog["kwargs"]["payees"] == "jaga"

    # Confirmation title includes [japan · JPY] and mentions resolved via guild_state.users
    assert len(undo_views) == 1
    assert undo_views[0].embed_text.title == "Payment record successfully updated! [japan · JPY]"
    assert "<@641546398764105759>" in undo_views[0].response_content
    assert "<@635760265975169044>" in undo_views[0].response_content


def test_ui_switch_mid_flow_executes_against_selected_group():
    guild_state, main_ledger, japan_ledger = _make_guild_state_with_japan()
    log_store = FakeGuildLogStore()
    main_pay_ch = FakeChannel(1001)
    main_log_ch = FakeChannel(2001)
    japan_log_ch = FakeChannel(2002)
    bot = FakeBot({1001: main_pay_ch, 2001: main_log_ch, 2002: japan_log_ch})

    input_calls: list[dict[str, Any]] = []
    undo_views: list[ScriptedUndoView] = []
    japan_balances_before_edit: dict[str, float] = {}

    class SwitchingTwoStepView:
        def __init__(
            self,
            owner_id,
            record,
            pay_text="???",
            owe=True,
            paid_text="???",
            amount="0",
            service_charge=False,
            currency=None,
            reason="",
            *,
            user_discord_map=None,
            base_currency="HKD",
            scopes=None,
            ledger_id="main",
            ledger_name="server",
            is_main=True,
        ):
            step = len(input_calls)
            input_calls.append(
                {
                    "record": list(record),
                    "pay_text": pay_text,
                    "owe": owe,
                    "paid_text": paid_text,
                    "amount": amount,
                    "currency": currency,
                    "reason": reason,
                    "base_currency": base_currency,
                    "ledger_id": ledger_id,
                    "ledger_name": ledger_name,
                    "is_main": is_main,
                    "scopes": scopes,
                }
            )
            self.embed_text = discord.Embed(title="Payment record", description="")
            self.message: FakeMessage | None = None
            if step == 0:
                # User opens !pm on main, switches SelectLedger to japan, submits payback
                self.ledger_id = japan_ledger.ledger_id
                self.pay_text = "jaga"
                self.owe = False
                self.paid_text = "larry"
                self.amount_text = "500"
                self.service_charge = False
                self.currency = "JPY"
                self.reason = "sushi"
                self.finished = True
                self.cancelled = False
            else:
                # Reopened edit panel cancels
                self.ledger_id = ledger_id
                self.pay_text = pay_text
                self.owe = owe
                self.paid_text = paid_text
                self.amount_text = amount
                self.service_charge = service_charge
                self.currency = currency or base_currency
                self.reason = reason
                self.finished = False
                self.cancelled = True

        def update_description(self):
            pass

        async def wait(self):
            return False

    def on_wait(view: ScriptedUndoView):
        japan_balances_before_edit.update(japan_ledger.records)

    def make_undo_view(owner_id, show_edit_btn, response_content, *, title=""):
        v = ScriptedUndoView(
            owner_id,
            show_edit_btn,
            response_content,
            action="edit",
            undo_user="jaga",
            on_wait=on_wait,
        )
        if title:
            v.embed_text.title = title
        undo_views.append(v)
        return v

    pipeline = PaymentPipeline(
        main_ledger,
        log_store,
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
        undo_view_cls=make_undo_view,
        input_view_cls=SwitchingTwoStepView,
    )
    ctx = FakeContext("!pm", channel=main_pay_ch, msg_id=888001)
    asyncio.run(pipeline.run_pm_command(bot, ctx, guild_state=guild_state))

    # Main ledger stayed untouched; japan ledger was mutated then undone on Edit
    assert main_ledger.records == {"jaga": 0.0, "larry": 0.0, "tom": 0.0}
    assert japan_balances_before_edit == {"jaga": 500.0, "larry": -500.0}
    assert japan_ledger.records == {"jaga": 0.0, "larry": 0.0}

    # Audit log & confirmation routed to japan
    assert main_log_ch.sent == []
    assert len(japan_log_ch.sent) == 2
    assert japan_log_ch.sent[0]["content"] == "[japan] jaga: jaga pay back larry $500.0 JPY (sushi)"
    assert "__UNDO__" in japan_log_ch.sent[1]["content"]
    assert undo_views[0].embed_text.title == "Payment record successfully updated! [japan · JPY]"

    # Edit reopened InputView pre-selected on japan with japan's members and JPY base_currency
    assert len(input_calls) == 2
    assert input_calls[0]["ledger_id"] == "main"
    assert input_calls[1]["ledger_id"] == japan_ledger.ledger_id
    assert input_calls[1]["ledger_name"] == "japan"
    assert input_calls[1]["is_main"] is False
    assert input_calls[1]["base_currency"] == "JPY"
    assert input_calls[1]["record"] == ["jaga", "larry"]
    assert input_calls[1]["pay_text"] == "jaga"
    assert input_calls[1]["owe"] is False
    assert input_calls[1]["paid_text"] == "larry"
    assert input_calls[1]["amount"] == "500.0"

    # Cross-ledger invalid member submission (non-member "tom" submitted under japan) is blocked
    class InvalidCrossLedgerView(SwitchingTwoStepView):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.ledger_id = japan_ledger.ledger_id
            self.pay_text = "tom"
            self.owe = True
            self.paid_text = "jaga"
            self.amount_text = "100"
            self.currency = "JPY"
            self.finished = True
            self.cancelled = False

    pipeline_invalid = PaymentPipeline(
        main_ledger,
        FakeGuildLogStore(),
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
        undo_view_cls=make_undo_view,
        input_view_cls=InvalidCrossLedgerView,
    )
    ctx_invalid = FakeContext("!pm", channel=main_pay_ch, msg_id=888002)
    asyncio.run(pipeline_invalid.run_pm_command(bot, ctx_invalid, guild_state=guild_state))
    assert japan_ledger.records == {"jaga": 0.0, "larry": 0.0}
    assert any("tom" in str(r["content"]) for r in ctx_invalid.replies)


def test_undo_guard_blocks_reversal_when_group_or_user_deleted():
    import payment.pipeline as pipeline_mod

    # Ensure LOG_CHANNEL_ID is no longer imported in payment.pipeline
    assert not hasattr(pipeline_mod, "LOG_CHANNEL_ID")

    ledger = PaymentLedger(
        repo=SimpleNamespace(),
        initial_records={"jaga": 0.0, "larry": 0.0},
        guild_id="guild-1",
        ledger_id="grp-japan-uuid",
        name="japan",
        is_main=False,
        base_currency="JPY",
    )
    log_store = FakeGuildLogStore()
    bot = FakeBot({})
    edit_msg = FakeMessage(msg_id=700)

    validator_calls: list[tuple[Any, str, list[str]]] = []

    def blocking_validator(guild_id, ledger_id, usernames):
        validator_calls.append((guild_id, ledger_id, list(usernames)))
        return None

    pipeline = PaymentPipeline(
        ledger,
        log_store,
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
        undo_view_cls=lambda o, e, c: ScriptedUndoView(o, e, c, action="undo"),
    )
    prepared = [
        PreparedPayment(
            draft=PaymentDraft("larry", True, "jaga", 500.0, False, "JPY", "ramen", ledger_id="grp-japan-uuid"),
            payers="larry",
            payees="jaga",
            operation_text="owe",
            actual_amount=500.0,
            reason_text=" (ramen)",
            log_content="[japan] jaga: larry owe jaga $500.0 JPY (ramen)",
        )
    ]
    # Also test log_channel_id=None skips Discord log channel cleanly with zero warnings
    meta = BatchMetadata(
        author_id=635760265975169044,
        author_name="jaga",
        channel_label="payment",
        command_text="!pm -g japan larry owe jaga 500 ramen",
        timestamp=datetime(2026, 12, 26, 10, 0, 0, tzinfo=TIMEZONE),
        source_message_id=700,
        guild_id="guild-1",
        ledger_id="grp-japan-uuid",
        ledger_name="japan",
        is_main=False,
        base_currency="JPY",
        log_channel_id=None,
        channel_id=1001,
    )

    res = asyncio.run(
        pipeline.execute_batch(
            prepared,
            meta,
            bot=bot,
            edit_message=edit_msg,
            wait_for_undo=True,
            undo_validator=blocking_validator,
        )
    )

    assert res.warnings == []
    assert validator_calls == [("guild-1", "grp-japan-uuid", ["larry", "jaga"])]
    # Balances stayed mutated (NOT reversed)
    assert ledger.records == {"jaga": 500.0, "larry": -500.0}
    # No log cancellation or manage undo log happened
    assert log_store.updated == []
    assert [w for w in log_store.guild_written if w["log_type"] == "manage"] == []
    # Confirmation message got exact refusal reply
    assert any(
        "Cannot undo: the group or one of the users no longer exists." in str(r["content"])
        for r in edit_msg.replies
    )


def test_pm_ui_mode_on_zero_user_ledger_replies_cleanly_without_constructing_input_view():
    empty_ledger = PaymentLedger(
        repo=SimpleNamespace(),
        initial_records={},
        guild_id="guild-empty",
        ledger_id="main",
        name="server",
        is_main=True,
        base_currency="HKD",
        payment_channel_id=PAYMENT_CHANNEL_ID,
        log_channel_id=LOG_CHANNEL_ID,
    )
    log_store = FakeGuildLogStore()
    payment_ch = FakeChannel(PAYMENT_CHANNEL_ID)
    bot = FakeBot({PAYMENT_CHANNEL_ID: payment_ch})

    constructed = False

    class ForbiddenInputView:
        def __init__(self, *args, **kwargs):
            nonlocal constructed
            constructed = True
            raise AssertionError("InputView must not be constructed for a 0-user ledger")

    pipeline = PaymentPipeline(
        empty_ledger,
        log_store,
        input_view_cls=ForbiddenInputView,
    )
    ctx = FakeContext("!pm", channel=payment_ch, msg_id=9901)
    asyncio.run(pipeline.run_pm_command(bot, ctx))

    assert constructed is False
    assert len(ctx.replies) == 1
    assert "No registered users in this ledger yet" in ctx.replies[0]["content"]
    assert "!create" in ctx.replies[0]["content"]


def test_input_view_normalizes_currency_argument():
    async def _run():
        from payment.payment_ui import InputView

        view = InputView(12345, ["jaga", "larry"], currency="  jpy ", base_currency="HKD")
        assert view.currency == "JPY"
        view_blank = InputView(12345, ["jaga", "larry"], currency="   ", base_currency="SGD")
        assert view_blank.currency == "SGD"

    asyncio.run(_run())


def test_format_confirmation_truncates_over_4096_preserving_mentions():
    user_map = {"jaga": "111", "larry": "222", "741": "333"}

    # Short batches (single and multi) remain byte-for-byte identical
    a1 = AppliedPayment(
        None, "larry", "jaga", "owe", 50.0, "", "jaga: larry owe jaga $50.0", "-# diff1\n"
    )
    a2 = AppliedPayment(
        None, "741", "jaga", "owe", 20.0, "", "jaga: 741 owe jaga $20.0", "-# diff2\n"
    )
    expected_single = (
        "`jaga: larry owe jaga $50.0`\n-# <@222> <@111>\n-# Updated records:\n-# diff1\n"
    )
    assert format_confirmation([a1], user_discord_map=user_map) == expected_single
    expected_multi = (
        "`jaga: larry owe jaga $50.0`\n-# Updated:\n-# diff1\n\n\n"
        "`jaga: 741 owe jaga $20.0`\n-# Updated:\n-# diff2\n"
        "\n-# <@222> <@111> <@333>"
    )
    assert format_confirmation([a1, a2], user_discord_map=user_map) == expected_multi

    # 40 long AppliedPayment blocks exceed 4096 chars -> truncated with suffix + mentions
    long_applied = [
        AppliedPayment(
            draft=None,
            payers="larry" if i % 2 == 0 else "741",
            payees="jaga",
            operation_text="owe",
            actual_amount=float(i + 1),
            reason_text=f" (item-{i:02d}-" + ("x" * 50) + ")",
            log_content=f"jaga: larry owe jaga ${i + 1}.0 (item-{i:02d}-" + ("x" * 50) + ")",
            update=f"-# larry: -{i * 10}.0 -> -{(i + 1) * 10}.0 | jaga: +{i * 10}.0 -> +{(i + 1) * 10}.0\n",
        )
        for i in range(40)
    ]
    text = format_confirmation(long_applied, user_discord_map=user_map)
    assert len(text) <= 4096
    assert text.endswith("\n-# <@222> <@111> <@333>")
    assert "more record(s) (see !history for full details)" in text
    assert "`jaga: larry owe jaga $1.0 (item-00-" in text

    # Edge case: even 1 block exceeds max_chars budget -> hard-truncates block 1 while staying <= max_chars
    tight = format_confirmation(long_applied[:3], user_discord_map=user_map, max_chars=140)
    assert len(tight) <= 140
    assert tight.endswith("\n-# <@222> <@111> <@333>")
    assert "and 2 more record(s) (see !history for full details)" in tight

    # Edge case: single oversized block exceeding max_chars still fits within max_chars
    single_tight = format_confirmation([long_applied[0]], user_discord_map=user_map, max_chars=80)
    assert len(single_tight) <= 80
    assert single_tight.endswith("\n-# <@222> <@111>")


class _FileAwareFakeMessage(FakeMessage):
    def __init__(self, *, reply_hook=None, **kwargs):
        super().__init__(**kwargs)
        self._reply_hook = reply_hook

    async def reply(
        self,
        content: Any = None,
        *,
        view: Any = None,
        embed: Any = None,
        files: Any = None,
    ):
        if self._reply_hook is not None:
            self._reply_hook(content=content, view=view, embed=embed, files=files)
        reply_msg = _FileAwareFakeMessage(
            msg_id=self.id + 100 + len(self.replies),
            content=str(content or ""),
        )
        self.replies.append(
            {
                "content": content,
                "view": view,
                "embed": embed,
                "files": files,
                "message": reply_msg,
            }
        )
        return reply_msg


class _FileAwareFakeChannel(FakeChannel):
    def __init__(self, channel_id: int, *, send_hook=None, **kwargs):
        super().__init__(channel_id, **kwargs)
        self._send_hook = send_hook

    async def send(
        self,
        content: Any = None,
        *,
        view: Any = None,
        embed: Any = None,
        files: Any = None,
    ):
        if self._send_hook is not None:
            self._send_hook(content=content, view=view, embed=embed, files=files)
        if self.send_error is not None:
            raise self.send_error
        msg = _FileAwareFakeMessage(
            msg_id=2000 + len(self.sent),
            content=str(content or ""),
        )
        self.sent.append(
            {
                "content": content,
                "view": view,
                "embed": embed,
                "files": files,
                "message": msg,
            }
        )
        return msg


def test_execute_batch_attaches_embed_files_and_sets_attachment_image():
    ledger = _make_ledger()
    log_store = FakeLogStore()
    orig_msg = _FileAwareFakeMessage(msg_id=501)
    payment_ch = _FileAwareFakeChannel(PAYMENT_CHANNEL_ID, original_message=orig_msg)
    log_ch = FakeChannel(LOG_CHANNEL_ID)
    bot = FakeBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})

    pipeline = PaymentPipeline(
        ledger,
        log_store,
        exchange_fn=lambda cur, amt: (amt, 1.0),
        undo_view_cls=lambda o, e, c: ScriptedUndoView(o, e, c, action="none"),
    )
    prepared = [
        PreparedPayment(
            draft=None,
            payers="larry",
            payees="jaga",
            operation_text="owe",
            actual_amount=50.0,
            reason_text=" (dinner)",
            log_content="jaga: larry owe jaga $50.0 (dinner)",
        )
    ]
    meta = BatchMetadata(
        author_id=635760265975169044,
        author_name="jaga",
        channel_label="payment",
        command_text="web_quick_submit",
        timestamp=datetime(2026, 12, 26, 10, 0, 0, tzinfo=TIMEZONE),
        log_channel_id=LOG_CHANNEL_ID,
        channel_id=PAYMENT_CHANNEL_ID,
        embed_files=(("r1.jpg", b"img1"), ("r2.jpg", b"img2")),
    )

    res = asyncio.run(
        pipeline.execute_batch(
            prepared,
            meta,
            bot=bot,
            reply_to=(PAYMENT_CHANNEL_ID, orig_msg.id),
            wait_for_undo=True,
        )
    )

    assert res.warnings == []
    assert len(orig_msg.replies) == 1
    reply_call = orig_msg.replies[0]
    files = reply_call["files"]
    assert files is not None
    assert len(files) == 2
    assert all(isinstance(f, discord.File) for f in files)
    assert [f.filename for f in files] == ["r1.jpg", "r2.jpg"]
    assert [f.fp.read() for f in files] == [b"img1", b"img2"]
    assert reply_call["embed"].image.url == "attachment://r1.jpg"

    # Also verify fresh BytesIO buffers are built when orig_msg.reply exhausts buffers and fails
    ledger2 = _make_ledger()

    def exhaust_and_fail(*, content=None, view=None, embed=None, files=None):
        for f in files or ():
            f.fp.read()
        raise discord.HTTPException(
            SimpleNamespace(status=400, reason="Bad Request"), "Cannot reply"
        )

    orig_msg2 = _FileAwareFakeMessage(msg_id=502, reply_hook=exhaust_and_fail)
    payment_ch2 = _FileAwareFakeChannel(PAYMENT_CHANNEL_ID, original_message=orig_msg2)
    bot2 = FakeBot({PAYMENT_CHANNEL_ID: payment_ch2, LOG_CHANNEL_ID: FakeChannel(LOG_CHANNEL_ID)})
    pipeline2 = PaymentPipeline(
        ledger2,
        FakeLogStore(),
        exchange_fn=lambda cur, amt: (amt, 1.0),
        undo_view_cls=lambda o, e, c: ScriptedUndoView(o, e, c, action="none"),
    )
    res2 = asyncio.run(
        pipeline2.execute_batch(
            prepared,
            meta,
            bot=bot2,
            reply_to=(PAYMENT_CHANNEL_ID, orig_msg2.id),
            wait_for_undo=True,
        )
    )
    assert res2.warnings == []
    assert len(payment_ch2.sent) == 1
    sent_files = payment_ch2.sent[0]["files"]
    assert [f.filename for f in sent_files] == ["r1.jpg", "r2.jpg"]
    assert [f.fp.read() for f in sent_files] == [b"img1", b"img2"]
    assert payment_ch2.sent[0]["embed"].image.url == "attachment://r1.jpg"


def test_execute_batch_embed_files_fallback_without_files_on_http_exception():
    ledger = _make_ledger()
    log_store = FakeLogStore()

    def reject_when_files(*, content=None, view=None, embed=None, files=None):
        if files is not None:
            for f in files:
                f.fp.read()
            raise discord.HTTPException(
                SimpleNamespace(status=413, reason="Payload Too Large"),
                "Request entity too large",
            )

    orig_msg = _FileAwareFakeMessage(msg_id=601, reply_hook=reject_when_files)
    payment_ch = _FileAwareFakeChannel(
        PAYMENT_CHANNEL_ID,
        original_message=orig_msg,
        send_hook=reject_when_files,
    )
    log_ch = FakeChannel(LOG_CHANNEL_ID)
    bot = FakeBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})

    undo_views: list[ScriptedUndoView] = []

    def make_undo_view(o, e, c):
        v = ScriptedUndoView(o, e, c, action="none")
        undo_views.append(v)
        return v

    pipeline = PaymentPipeline(
        ledger,
        log_store,
        exchange_fn=lambda cur, amt: (amt, 1.0),
        undo_view_cls=make_undo_view,
    )
    prepared = [
        PreparedPayment(
            draft=None,
            payers="larry",
            payees="jaga",
            operation_text="owe",
            actual_amount=50.0,
            reason_text=" (dinner)",
            log_content="jaga: larry owe jaga $50.0 (dinner)",
        )
    ]
    meta = BatchMetadata(
        author_id=635760265975169044,
        author_name="jaga",
        channel_label="payment",
        command_text="web_quick_submit",
        timestamp=datetime(2026, 12, 26, 10, 0, 0, tzinfo=TIMEZONE),
        log_channel_id=LOG_CHANNEL_ID,
        channel_id=PAYMENT_CHANNEL_ID,
        embed_files=(("r1.jpg", b"img1"), ("r2.jpg", b"img2")),
    )

    res = asyncio.run(
        pipeline.execute_batch(
            prepared,
            meta,
            bot=bot,
            reply_to=(PAYMENT_CHANNEL_ID, orig_msg.id),
            wait_for_undo=True,
        )
    )

    # Confirmation embed + Undo view delivered via fallback without files
    assert len(orig_msg.replies) == 1
    assert orig_msg.replies[0]["files"] is None
    assert orig_msg.replies[0]["view"] is undo_views[0]
    assert orig_msg.replies[0]["embed"].image.url is None
    assert undo_views[0].message is orig_msg.replies[0]["message"]

    # Exact warning recorded and balances remain applied
    assert res.warnings == [
        "Balances were recorded, but attaching receipt photo(s) to Discord failed."
    ]
    assert ledger.records == {"jaga": 50.0, "larry": -50.0, "741": 0.0}


def test_execute_batch_background_audit_log_schedules_task():
    async def _run():
        ledger = _make_ledger()
        log_store = FakeLogStore()
        gate = asyncio.Event()

        class GatedLogChannel(FakeChannel):
            async def send(self, content: Any = None, *, view: Any = None, embed: Any = None):
                await gate.wait()
                return await super().send(content, view=view, embed=embed)

        orig_msg = FakeMessage(msg_id=701)
        payment_ch = FakeChannel(PAYMENT_CHANNEL_ID, original_message=orig_msg)
        log_ch = GatedLogChannel(LOG_CHANNEL_ID)
        bot = FakeBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})

        scheduled_tasks: list[asyncio.Task] = []

        def track_task(coro):
            task = asyncio.create_task(coro)
            scheduled_tasks.append(task)
            return task

        pipeline = PaymentPipeline(
            ledger,
            log_store,
            exchange_fn=lambda cur, amt: (amt, 1.0),
            undo_view_cls=lambda o, e, c: ScriptedUndoView(o, e, c, action="none"),
            task_tracker=track_task,
        )
        prepared = [
            PreparedPayment(
                draft=None,
                payers="larry",
                payees="jaga",
                operation_text="owe",
                actual_amount=30.0,
                reason_text=" (ramen)",
                log_content="jaga: larry owe jaga $30.0 (ramen)",
            ),
            PreparedPayment(
                draft=None,
                payers="741",
                payees="jaga",
                operation_text="owe",
                actual_amount=20.0,
                reason_text=" (tea)",
                log_content="jaga: 741 owe jaga $20.0 (tea)",
            ),
        ]
        meta = BatchMetadata(
            author_id=635760265975169044,
            author_name="jaga",
            channel_label="payment",
            command_text="web_quick_submit",
            timestamp=datetime(2026, 12, 26, 10, 0, 0, tzinfo=TIMEZONE),
            log_channel_id=LOG_CHANNEL_ID,
            channel_id=PAYMENT_CHANNEL_ID,
        )

        res = await pipeline.execute_batch(
            prepared,
            meta,
            bot=bot,
            reply_to=(PAYMENT_CHANNEL_ID, orig_msg.id),
            wait_for_undo=True,
            background_audit_log=True,
        )

        # execute_batch returned BEFORE log_channel.send completed
        assert res.warnings == []
        assert log_ch.sent == []
        assert len(scheduled_tasks) == 1
        assert not scheduled_tasks[0].done()

        # Releasing the gate and awaiting the task sends all audit lines in order
        gate.set()
        await scheduled_tasks[0]
        assert [entry["content"] for entry in log_ch.sent] == [
            "jaga: larry owe jaga $30.0 (ramen)",
            "jaga: 741 owe jaga $20.0 (tea)",
        ]

        # Fault isolation: failing background log_channel.send does not raise out of the task
        failing_log_ch = FakeChannel(LOG_CHANNEL_ID, send_error=RuntimeError("discord 500"))
        bot_fail = FakeBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: failing_log_ch})
        scheduled_fail: list[asyncio.Task] = []

        def track_fail(coro):
            t = asyncio.create_task(coro)
            scheduled_fail.append(t)
            return t

        pipeline_fail = PaymentPipeline(
            _make_ledger(),
            FakeLogStore(),
            exchange_fn=lambda cur, amt: (amt, 1.0),
            undo_view_cls=lambda o, e, c: ScriptedUndoView(o, e, c, action="none"),
            task_tracker=track_fail,
        )
        await pipeline_fail.execute_batch(
            prepared[:1],
            meta,
            bot=bot_fail,
            reply_to=(PAYMENT_CHANNEL_ID, orig_msg.id),
            wait_for_undo=True,
            background_audit_log=True,
        )
        assert len(scheduled_fail) == 1
        await scheduled_fail[0]  # must not raise

    asyncio.run(_run())



