from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import discord

from constants import MENU_TIMEOUT
from payment.ledger import PaymentLedger
from payment.models import AcquireResult, PaymentDraft
from payment.payment_ui import (
    ConfirmBatchView,
    InputView,
    SelectPersonGetPaid,
    SelectPplToPay,
    list_to_options,
)
from payment.sources.ui import UISource
from utils import B


class FakeMessage:
    def __init__(self, content: str = "", *, return_self_on_edit: bool = True) -> None:
        self.content = content
        self._return_self_on_edit = return_self_on_edit
        self.edits: list[dict[str, Any]] = []
        self.replies: list[dict[str, Any]] = []

    async def edit(self, **kwargs: Any):
        self.edits.append(kwargs)
        return self if self._return_self_on_edit else None

    async def reply(self, content: Any = None, **kwargs: Any):
        reply_msg = FakeMessage(content=str(content or ""))
        self.replies.append({"content": content, **kwargs, "message": reply_msg})
        return reply_msg


class FakeInteractionResponse:
    def __init__(self) -> None:
        self.deferred = False
        self.messages: list[dict[str, Any]] = []

    async def defer(self) -> None:
        self.deferred = True

    async def send_message(self, content: Any = None, **kwargs: Any) -> None:
        self.messages.append({"content": content, **kwargs})


class FakeInteraction:
    def __init__(self, *, user_id: int, message: FakeMessage | None = None) -> None:
        self.user = SimpleNamespace(id=user_id, name=f"user-{user_id}")
        self.message = message or FakeMessage()
        self.response = FakeInteractionResponse()


class FakeContext:
    def __init__(self, author_id: int = 100) -> None:
        self.author = SimpleNamespace(id=author_id, name="jaga")
        self.replies: list[dict[str, Any]] = []

    async def reply(self, content: Any = None, **kwargs: Any) -> FakeMessage:
        msg = FakeMessage(content=str(content or ""))
        self.replies.append({"content": content, **kwargs, "message": msg})
        return msg


def _make_ledger(users: list[str] | None = None, base_currency: str = "HKD") -> PaymentLedger:
    names = users if users is not None else ["jaga", "larry", "tom"]
    return PaymentLedger(
        repo=SimpleNamespace(),
        initial_records={u: 0.0 for u in names},
        ledger_id="main",
        name="server",
        is_main=True,
        base_currency=base_currency,
    )


def test_input_view_source_note_and_preselected_defaults() -> None:
    async def _run() -> None:
        user_map = {"jaga": "100", "larry": "200", "tom": "300"}
        main_scope = {
            "ledgerId": "main",
            "name": "server",
            "isMain": True,
            "baseCurrency": "HKD",
            "users": ["jaga", "larry", "tom"],
        }
        japan_scope = {
            "ledgerId": "grp-japan",
            "name": "japan",
            "isMain": False,
            "baseCurrency": "JPY",
            "users": ["jaga", "larry"],
        }

        # 1) Pre-filled complete InputView sets option defaults, enables Enter, and renders source_note
        view = InputView(
            100,
            main_scope["users"],
            pay_text="larry,tom",
            owe=True,
            paid_text="jaga",
            amount="120",
            service_charge=True,
            currency="HKD",
            reason="dinner",
            user_discord_map=user_map,
            base_currency="HKD",
            scopes=[main_scope, japan_scope],
            ledger_id="main",
            ledger_name="server",
            is_main=True,
            source_note='🎙️ Heard: "larry同tom欠我120蚊食飯加一"\n⚠️ Note: parsed by AI',
        )

        # No extra ActionRow added beyond rows 0..4
        assert {child.row for child in view.children} == {0, 1, 2, 3, 4}

        # Pre-selected defaults on SelectPplToPay and SelectPersonGetPaid
        payer_defaults = {opt.value: opt.default for opt in view.ppl_to_pay_menu.options}
        payee_defaults = {opt.value: opt.default for opt in view.person_get_paid_menu.options}
        assert payer_defaults == {"jaga": False, "larry": True, "tom": True}
        assert payee_defaults == {"jaga": True, "larry": False, "tom": False}
        assert sum(1 for opt in view.person_get_paid_menu.options if opt.default) == 1

        # Enter is immediately enabled for complete draft
        assert view.enter_btn.disabled is False
        desc = view.embed_text.description or ""
        assert "larry,tom owe jaga 120 (dinner) [+10%]" in desc
        assert '-# 🎙️ Heard: "larry同tom欠我120蚊食飯加一"' in desc
        assert "-# ⚠️ Note: parsed by AI" in desc

        # 2) Switching ledger prunes non-member ("tom") and syncs defaults cleanly without sharing SelectOption objects
        view.switch_ledger(japan_scope)
        assert view.pay_text == "larry"
        assert view.paid_text == "jaga"
        assert view.enter_btn.disabled is False
        assert {opt.value: opt.default for opt in view.ppl_to_pay_menu.options} == {
            "jaga": False,
            "larry": True,
        }
        assert {opt.value: opt.default for opt in view.person_get_paid_menu.options} == {
            "jaga": True,
            "larry": False,
        }
        # Distinct SelectOption instances between the two dropdowns
        assert all(
            p_opt is not r_opt
            for p_opt in view.ppl_to_pay_menu.options
            for r_opt in view.person_get_paid_menu.options
        )
        # source_note survives ledger switch
        assert '-# 🎙️ Heard: "larry同tom欠我120蚊食飯加一"' in (view.embed_text.description or "")

        # 3) Switching ledger when paid_text is non-member resets paid_text to "???" and clears payee defaults
        view_prune_payee = InputView(
            100,
            main_scope["users"],
            pay_text="jaga",
            owe=True,
            paid_text="tom",
            amount="50",
            user_discord_map=user_map,
            base_currency="HKD",
            scopes=[main_scope, japan_scope],
            ledger_id="main",
            ledger_name="server",
            is_main=True,
        )
        assert view_prune_payee.enter_btn.disabled is False
        view_prune_payee.switch_ledger(japan_scope)
        assert view_prune_payee.paid_text == "???"
        assert view_prune_payee.enter_btn.disabled is True
        assert all(not opt.default for opt in view_prune_payee.person_get_paid_menu.options)
        assert {opt.value: opt.default for opt in view_prune_payee.ppl_to_pay_menu.options} == {
            "jaga": True,
            "larry": False,
        }

        # 4) Select callbacks keep opt.default in sync without affecting the other select
        inter_pay = FakeInteraction(user_id=100)
        view.ppl_to_pay_menu._values = ["jaga"]
        await view.ppl_to_pay_menu.callback(inter_pay)
        assert {opt.value: opt.default for opt in view.ppl_to_pay_menu.options} == {
            "jaga": True,
            "larry": False,
        }
        assert {opt.value: opt.default for opt in view.person_get_paid_menu.options} == {
            "jaga": True,
            "larry": False,
        }

        inter_paid = FakeInteraction(user_id=100)
        view.person_get_paid_menu._values = ["larry"]
        await view.person_get_paid_menu.callback(inter_paid)
        assert {opt.value: opt.default for opt in view.person_get_paid_menu.options} == {
            "jaga": False,
            "larry": True,
        }
        assert {opt.value: opt.default for opt in view.ppl_to_pay_menu.options} == {
            "jaga": True,
            "larry": False,
        }

        # 5) Partial pre-fill (pay_text="???", amount="0") keeps Enter disabled while showing source_note
        partial_view = InputView(
            100,
            main_scope["users"],
            pay_text="???",
            owe=True,
            paid_text="jaga",
            amount="0",
            user_discord_map=user_map,
            base_currency="HKD",
            source_note='🎙️ Heard: "有人欠我錢"',
        )
        assert partial_view.enter_btn.disabled is True
        assert all(not opt.default for opt in partial_view.ppl_to_pay_menu.options)
        assert {opt.value: opt.default for opt in partial_view.person_get_paid_menu.options} == {
            "jaga": True,
            "larry": False,
            "tom": False,
        }
        partial_desc = partial_view.embed_text.description or ""
        assert partial_desc.startswith("??? owe jaga 0\n")
        assert '-# 🎙️ Heard: "有人欠我錢"' in partial_desc

        # 6) Long source_note is truncated cleanly to <= 300 chars with "..." suffix
        long_note = "A" * 450
        long_view = InputView(
            100,
            main_scope["users"],
            source_note=long_note,
        )
        assert long_view.source_note is not None
        assert len(long_view.source_note) <= 300
        assert long_view.source_note.endswith("...")
        note_lines = [
            line for line in (long_view.embed_text.description or "").splitlines() if line.startswith("-# ")
        ]
        assert len(note_lines) == 1
        assert note_lines[0].endswith("...")
        assert len(note_lines[0][3:]) <= 300

        # 7) Blank/None source_note keeps description backward compatible (no "-#" line)
        plain_view = InputView(
            100,
            main_scope["users"],
            pay_text="larry",
            paid_text="jaga",
            amount="50",
            source_note="   \n  ",
        )
        assert plain_view.source_note is None
        assert plain_view.embed_text.description == "larry owe jaga 50"

        # 8) > 25 users: only options in visible [:25] slice are marked default=True, and payee has <= 1 default
        thirty_users = [f"user_{i:02d}" for i in range(30)]
        opts = list_to_options(thirty_users, selected=["user_02", "user_28"])
        assert len(opts) == 25
        assert [o.value for o in opts if o.default] == ["user_02"]

        view_many_users = InputView(
            100,
            thirty_users,
            pay_text="user_02,user_28",
            paid_text="user_29",
            amount="10",
        )
        assert len(view_many_users.ppl_to_pay_menu.options) == 25
        assert [o.value for o in view_many_users.ppl_to_pay_menu.options if o.default] == ["user_02"]
        assert len(view_many_users.person_get_paid_menu.options) == 25
        assert [o.value for o in view_many_users.person_get_paid_menu.options if o.default] == []

        dup_payee_select = SelectPersonGetPaid(
            ["alice", "alice", "bob"], selected=["alice", "bob"]
        )
        assert isinstance(view.ppl_to_pay_menu, SelectPplToPay)
        assert sum(1 for opt in dup_payee_select.options if opt.default) == 1

        # 9) on_timeout is safe even when view.message is None
        timeout_view = InputView(100, main_scope["users"])
        await timeout_view.on_timeout()
        assert all(item.disabled for item in timeout_view.children)
        assert timeout_view.is_finished() is True

    asyncio.run(_run())


def test_confirm_batch_view_confirm_cancel_owner_check_and_truncation() -> None:
    async def _run() -> None:
        drafts = [
            PaymentDraft("alice", True, "jaga", 50.0, False, "HKD", "coffee"),
            PaymentDraft("bob", True, "jaga", 80.0, True, "JPY", "lunch"),
            PaymentDraft("carol", False, "jaga", 12.5, False, "HKD", ""),
        ]
        view = ConfirmBatchView(
            100,
            drafts,
            base_currency="HKD",
            ledger_name="server",
            is_main=True,
            source_note='🎙️ Heard: "alice欠我五十蚊咖啡，bob欠我八十円午餐加一"',
            warnings=["Skipped entry 4: missing amount"],
        )

        assert view.timeout == MENU_TIMEOUT
        assert view.confirmed is False
        assert view.cancelled is False
        assert view.message is None
        assert view.embed_text.title == "Confirm parsed payments [Server · HKD]"

        desc = view.embed_text.description or ""
        assert "1. alice owe jaga $50 (coffee)" in desc
        assert "2. bob owe jaga $80 (lunch) [+10%] [JPY]" in desc
        assert "3. carol pay back jaga $12.5" in desc
        assert '-# 🎙️ Heard: "alice欠我五十蚊咖啡，bob欠我八十円午餐加一"' in desc
        assert "⚠️ Skipped entry 4: missing amount" in desc
        assert len(desc) <= 4096

        # Custom group title & currency hiding when matching group base_currency
        group_view = ConfirmBatchView(
            100,
            [
                PaymentDraft("alice", True, "jaga", 500.0, False, "JPY", "ramen"),
                PaymentDraft("bob", True, "jaga", 20.0, False, "HKD", "taxi"),
            ],
            base_currency="JPY",
            ledger_name="japan",
            is_main=False,
        )
        assert group_view.embed_text.title == "Confirm parsed payments [japan · JPY]"
        group_desc = group_view.embed_text.description or ""
        assert "1. alice owe jaga $500 (ramen)" in group_desc
        assert "[JPY]" not in group_desc
        assert "2. bob owe jaga $20 (taxi) [HKD]" in group_desc

        # Truncation guard under 4096 chars with huge drafts, source_note, and warnings
        many_drafts = [
            PaymentDraft(
                f"payer_{i}",
                True,
                "jaga",
                float(i + 1),
                True,
                "JPY",
                f"very long reason {i} " + ("x" * 120),
            )
            for i in range(120)
        ]
        long_warnings = [f"Skipped item {i}: " + ("w" * 150) for i in range(30)]
        huge_view = ConfirmBatchView(
            100,
            many_drafts,
            base_currency="HKD",
            ledger_name="server",
            is_main=True,
            source_note="🎙️ Heard: " + ("聲" * 1000),
            warnings=long_warnings,
        )
        huge_desc = huge_view.embed_text.description or ""
        assert len(huge_desc) <= 4096
        assert "1. payer_0 owe jaga $1" in huge_desc
        assert "more payment(s)" in huge_desc
        assert "-# 🎙️ Heard:" in huge_desc
        assert "⚠️" in huge_desc

        # Non-owner interaction_check sends ephemeral refusal and returns False
        stranger = FakeInteraction(user_id=999)
        assert await view.interaction_check(stranger) is False
        assert stranger.response.messages == [
            {"content": "You can't interrupt other users!", "ephemeral": True}
        ]

        # Owner interaction_check returns True quietly
        owner = FakeInteraction(user_id=100)
        assert await view.interaction_check(owner) is True
        assert owner.response.messages == []

        # Clicking Confirm All sets confirmed=True, disables buttons, edits message, stops view
        confirm_msg = FakeMessage()
        confirm_inter = FakeInteraction(user_id=100, message=confirm_msg)
        confirm_btn = next(
            item for item in view.children if isinstance(item, discord.ui.Button) and item.label == "Confirm All"
        )
        cancel_btn = next(
            item for item in view.children if isinstance(item, discord.ui.Button) and item.label == "Cancel"
        )
        assert confirm_btn.row == 0 and confirm_btn.style == discord.ButtonStyle.primary
        assert cancel_btn.row == 0 and cancel_btn.style == discord.ButtonStyle.danger

        await confirm_btn.callback(confirm_inter)
        assert view.confirmed is True
        assert view.cancelled is False
        assert all(item.disabled for item in view.children)
        assert confirm_inter.response.deferred is True
        assert len(confirm_msg.edits) == 1
        assert confirm_msg.edits[0]["view"] is view
        assert view.is_finished() is True

        # Re-entrant click on Cancel after Confirm All does not flip cancelled
        second_inter = FakeInteraction(user_id=100, message=confirm_msg)
        await cancel_btn.callback(second_inter)
        assert view.confirmed is True
        assert view.cancelled is False
        assert second_inter.response.deferred is True
        assert len(confirm_msg.edits) == 1

        # Clicking Cancel on a fresh view sets cancelled=True, disables buttons, edits message, stops view
        cancel_view = ConfirmBatchView(100, drafts)
        cancel_msg = FakeMessage()
        cancel_inter = FakeInteraction(user_id=100, message=cancel_msg)
        cancel_btn2 = next(
            item for item in cancel_view.children if isinstance(item, discord.ui.Button) and item.label == "Cancel"
        )
        await cancel_btn2.callback(cancel_inter)
        assert cancel_view.cancelled is True
        assert cancel_view.confirmed is False
        assert all(item.disabled for item in cancel_view.children)
        assert cancel_inter.response.deferred is True
        assert len(cancel_msg.edits) == 1
        assert cancel_msg.edits[0]["view"] is cancel_view
        assert cancel_view.is_finished() is True

        # on_timeout safely handles message=None and message!=None
        timeout_none_view = ConfirmBatchView(100, drafts)
        await timeout_none_view.on_timeout()
        assert all(item.disabled for item in timeout_none_view.children)
        assert timeout_none_view.is_finished() is True

        timeout_msg_view = ConfirmBatchView(100, drafts)
        timeout_msg = FakeMessage()
        timeout_msg_view.message = timeout_msg
        await timeout_msg_view.on_timeout()
        assert all(item.disabled for item in timeout_msg_view.children)
        assert len(timeout_msg.edits) == 1
        assert timeout_msg.edits[0]["view"] is timeout_msg_view
        assert timeout_msg_view.is_finished() is True

    asyncio.run(_run())


def test_ui_source_edits_status_message_in_place_and_passes_source_note() -> None:
    async def _run() -> None:
        ledger = _make_ledger(["jaga", "larry", "tom"], base_currency="HKD")
        captured: list[dict[str, Any]] = []

        class RecordingInputView(InputView):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                captured.append(
                    {
                        "pay_text": self.pay_text,
                        "paid_text": self.paid_text,
                        "amount_text": self.amount_text,
                        "source_note": self.source_note,
                        "embed_description": self.embed_text.description,
                    }
                )

            async def wait(self) -> bool:
                # Simulate user filling amount and clicking Enter
                self.pay_text = "larry"
                self.paid_text = "jaga"
                self.amount_text = "75"
                self.finished = True
                return False

        # 1) Partial prev_draft with amount=0.0 + status_message + source_note
        partial_draft = PaymentDraft(
            ppl_to_pay="???",
            operation_owe=True,
            ppl_get_paid="jaga",
            amount=0.0,
            service_charge=False,
            currency="HKD",
            reason="lunch",
        )
        ctx = FakeContext(author_id=100)
        status_msg = FakeMessage(content="**🤖 Parsing payment...**")
        ui_source = UISource(ledger, input_view_cls=RecordingInputView)

        result = await ui_source.acquire(
            ctx,
            prev_draft=partial_draft,
            status_message=status_msg,
            source_note='🎙️ Heard: "食飯欠我錢"',
        )

        # Edited status_message in place with content=None; did NOT call ctx.reply
        assert ctx.replies == []
        assert len(status_msg.edits) == 1
        edit_call = status_msg.edits[0]
        assert edit_call["content"] is None
        assert isinstance(edit_call["view"], RecordingInputView)
        assert edit_call["embed"] is edit_call["view"].embed_text

        # prev_draft.amount == 0.0 formatted as "0" and source_note forwarded
        assert len(captured) == 1
        assert captured[0]["amount_text"] == "0"
        assert captured[0]["source_note"] == '🎙️ Heard: "食飯欠我錢"'
        assert '-# 🎙️ Heard: "食飯欠我錢"' in (edit_call["embed"].description or "")

        assert result == AcquireResult(
            drafts=[
                PaymentDraft(
                    ppl_to_pay="larry",
                    operation_owe=True,
                    ppl_get_paid="jaga",
                    amount=75.0,
                    service_charge=False,
                    currency="HKD",
                    reason="lunch",
                    ledger_id="main",
                )
            ],
            errors=[],
            allows_edit=True,
        )

        # 2) Timeout when status_message.edit() returns None still replies timeout on status_message
        class TimeoutInputView(InputView):
            async def wait(self) -> bool:
                return True

        ctx_timeout = FakeContext(author_id=100)
        status_msg_none = FakeMessage(return_self_on_edit=False)
        ui_timeout = UISource(ledger, input_view_cls=TimeoutInputView)
        res_timeout = await ui_timeout.acquire(
            ctx_timeout,
            status_message=status_msg_none,
            source_note="note",
        )
        assert ctx_timeout.replies == []
        assert res_timeout.timed_out is True
        assert len(status_msg_none.replies) == 1
        assert status_msg_none.replies[0]["content"] == B(
            f"> Input closed. <@{ctx_timeout.author.id}> bro gone where?"
        )

        # 3) Legacy InputView subclass without source_note parameter still works via _filter_supported_kwargs
        class MinimalInputView:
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
            ) -> None:
                self.owner_id = owner_id
                self.pay_text = pay_text
                self.owe = owe
                self.paid_text = paid_text
                self.amount_text = amount
                self.service_charge = service_charge
                self.currency = currency
                self.reason = reason
                self.cancelled = True
                self.finished = False
                self.embed_text = discord.Embed(title="Payment record", description="")
                self.message = None

            def update_description(self) -> None:
                pass

            async def wait(self) -> bool:
                return False

        ctx_legacy = FakeContext(author_id=100)
        ui_legacy = UISource(ledger, input_view_cls=MinimalInputView)
        res_legacy = await ui_legacy.acquire(
            ctx_legacy,
            prev_draft=partial_draft,
            source_note="ignored by legacy view",
        )
        assert res_legacy.cancelled is True
        assert len(ctx_legacy.replies) == 1
        assert ctx_legacy.replies[0]["view"].amount_text == "0"

    asyncio.run(_run())


def test_ui_modules_import_isolation() -> None:
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("PAYMENT_CHANNEL_ID", "LOG_CHANNEL_ID", "BOT_OWNER_ID")
    }
    env["PYTHONPATH"] = src_dir
    script = (
        "import sys; "
        "import payment.payment_ui; "
        "import payment.sources.ui; "
        "assert 'firebase_manager' not in sys.modules, 'firebase_manager imported'; "
        "assert 'payment.payment_logic' not in sys.modules, 'payment_logic imported'; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "OK"


def test_input_view_clamps_description_to_4096_chars_with_source_note() -> None:
    async def _run() -> None:
        long_reason = "r" * 4000
        long_note = '🎙️ Heard: "' + ("語" * 200) + '"'
        view = InputView(
            100,
            ["jaga", "larry", "tom"],
            pay_text="larry",
            owe=True,
            paid_text="jaga",
            amount="50",
            reason=long_reason,
            source_note=long_note,
        )
        desc = view.embed_text.description or ""
        assert len(desc) <= 4096
        assert desc.endswith("...")

        # Re-calling update_description after mutating reason also stays <= 4096
        view.reason = "z" * 4100
        view.update_description()
        desc2 = view.embed_text.description or ""
        assert len(desc2) <= 4096
        assert desc2.endswith("...")

    asyncio.run(_run())


def test_views_on_timeout_swallow_http_exceptions_and_still_stop() -> None:
    class FailingEditMessage:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc
            self.edit_attempts = 0

        async def edit(self, **kwargs: Any):
            self.edit_attempts += 1
            raise self._exc

    async def _run() -> None:
        errors = [
            discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"), "Unknown Message"
            ),
            discord.HTTPException(
                SimpleNamespace(status=500, reason="Internal Server Error"),
                "Server Error",
            ),
        ]
        drafts = [PaymentDraft("alice", True, "jaga", 50.0, False, "HKD", "coffee")]

        for exc in errors:
            input_view = InputView(100, ["jaga", "larry", "tom"])
            failing_msg = FailingEditMessage(exc)
            input_view.message = failing_msg
            await input_view.on_timeout()
            assert failing_msg.edit_attempts == 1
            assert all(item.disabled for item in input_view.children)
            assert input_view.is_finished() is True

            batch_view = ConfirmBatchView(100, drafts)
            failing_batch_msg = FailingEditMessage(exc)
            batch_view.message = failing_batch_msg
            await batch_view.on_timeout()
            assert failing_batch_msg.edit_attempts == 1
            assert all(item.disabled for item in batch_view.children)
            assert batch_view.is_finished() is True

    asyncio.run(_run())


def test_confirm_batch_view_collapses_embedded_newlines_in_reason() -> None:
    async def _run() -> None:
        drafts = [
            PaymentDraft(
                "alice",
                True,
                "jaga",
                50.0,
                False,
                "HKD",
                "dinner\n\twith\r\nfriends   tonight",
            ),
            PaymentDraft(
                "bob",
                True,
                "jaga",
                80.0,
                False,
                "HKD",
                "(hotpot\nparty)",
            ),
        ]
        view = ConfirmBatchView(100, drafts, base_currency="HKD")
        lines = (view.embed_text.description or "").splitlines()
        assert lines == [
            "1. alice owe jaga $50 (dinner with friends tonight)",
            "2. bob owe jaga $80 (hotpot party)",
        ]

    asyncio.run(_run())
