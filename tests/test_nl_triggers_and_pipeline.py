from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from llm import ParsedPaymentEntry, PaymentParseExtraction, PaymentParseResult
from payment.guild_runtime import GuildRuntimeManager
from payment.models import PaymentDraft
from payment.pipeline import PaymentPipeline
from payment.sources import LLMSource

GUILD_ID = 9011001
UNREG_GUILD_ID = 9019999

MAIN_PAY_CH = 41001
MAIN_LOG_CH = 41002
JAPAN_PAY_CH = 41003
JAPAN_LOG_CH = 41004
OTHER_CH = 41099

BOT_USER_ID = 999000
ALICE_ID = 710001
BOB_ID = 710002
TOM_ID = 710003
UNLINKED_ID = 710099


class InMemoryGuildRepo:
    def __init__(self, guilds: dict[str, dict] | None = None) -> None:
        self.guilds: dict[str, dict] = dict(guilds or {})
        self.guild_logs: list[dict[str, Any]] = []
        self.log_updates: list[tuple[Any, dict[str, Any]]] = []
        self.balance_updates: list[tuple[str, str, dict[str, float]]] = []

    def load_guild(self, guild_id: str) -> dict | None:
        return self.guilds.get(str(guild_id))

    def get_guild_ledger(self, guild_id: str, ledger_id: str) -> dict | None:
        guild = self.guilds.get(str(guild_id))
        if not guild:
            return None
        return (guild.get("ledgers") or {}).get(ledger_id)

    def set_guild_active(self, guild_id: str, active: bool, timestamp: datetime) -> None:
        self.guilds[str(guild_id)]["config"]["active"] = active

    def delete_guild_ledger(self, guild_id: str, ledger_id: str) -> None:
        self.guilds[str(guild_id)]["ledgers"].pop(ledger_id, None)

    def update_ledger_balances(
        self,
        guild_id: str,
        ledger_id: str,
        balances: dict[str, float],
        timestamp: datetime,
    ) -> None:
        self.balance_updates.append((str(guild_id), ledger_id, dict(balances)))
        guild = self.guilds.get(str(guild_id))
        if guild and ledger_id in guild.get("ledgers", {}):
            guild["ledgers"][ledger_id]["balances"].update(balances)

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
    ) -> str:
        ref = f"guild-log-{len(self.guild_logs) + 1}"
        self.guild_logs.append(
            {
                "ref": ref,
                "guild_id": str(guild_id),
                "type": log_type,
                "channel": channel,
                "channelId": channel_id,
                "enteredBy": entered_by,
                "command": cmd,
                "timestamp": timestamp,
                "ledgerId": ledger_id,
                "ledgerName": ledger_name,
                **kwargs,
            }
        )
        return ref

    def update_log(self, doc_ref: Any, **kwargs: Any) -> None:
        self.log_updates.append((doc_ref, dict(kwargs)))

    def write_bot_log(self) -> None:
        return None


def _make_repo(*, active: bool = True) -> InMemoryGuildRepo:
    return InMemoryGuildRepo(
        {
            str(GUILD_ID): {
                "config": {"active": active, "setupComplete": True},
                "users": {
                    "alice": {"discordId": str(ALICE_ID)},
                    "bob": {"discordId": str(BOB_ID)},
                    "tom": {"discordId": str(TOM_ID)},
                },
                "ledgers": {
                    "main": {
                        "name": "server",
                        "isMain": True,
                        "baseCurrency": "HKD",
                        "paymentChannelId": MAIN_PAY_CH,
                        "logChannelId": MAIN_LOG_CH,
                        "balances": {"alice": 0.0, "bob": 0.0, "tom": 0.0},
                    },
                    "grp-japan": {
                        "name": "japan",
                        "isMain": False,
                        "baseCurrency": "JPY",
                        "paymentChannelId": JAPAN_PAY_CH,
                        "logChannelId": JAPAN_LOG_CH,
                        "balances": {"alice": 0.0, "bob": 0.0},
                    },
                },
            }
        }
    )


class FakeSentMessage:
    def __init__(
        self,
        *,
        msg_id: int = 5000,
        content: Any = None,
        embed: Any = None,
        view: Any = None,
    ) -> None:
        self.id = msg_id
        self.content = content
        self.embed = embed
        self.view = view
        self.edits: list[dict[str, Any]] = []
        self.replies: list[dict[str, Any]] = []

    async def edit(self, *, content: Any = ..., view: Any = None, embed: Any = None):
        if content is not ...:
            self.content = content
        self.view = view
        self.embed = embed
        self.edits.append({"content": content, "view": view, "embed": embed})
        return self

    async def reply(self, content: Any = None, *, view: Any = None, embed: Any = None):
        reply_msg = FakeSentMessage(
            msg_id=self.id + 100 + len(self.replies),
            content=content,
            view=view,
            embed=embed,
        )
        self.replies.append(
            {"content": content, "view": view, "embed": embed, "message": reply_msg}
        )
        return reply_msg


class FakeChannel:
    def __init__(
        self,
        channel_id: int,
        name: str = "payments",
        *,
        messages: dict[int, Any] | None = None,
    ) -> None:
        self.id = channel_id
        self.name = name
        self.type = discord.ChannelType.text
        self.sent: list[dict[str, Any]] = []
        self.messages: dict[int, Any] = dict(messages or {})
        self.fetched_ids: list[int] = []

    async def send(self, content: Any = None, *, view: Any = None, embed: Any = None):
        msg = FakeSentMessage(
            msg_id=6000 + len(self.sent),
            content=content,
            view=view,
            embed=embed,
        )
        self.sent.append(
            {"content": content, "view": view, "embed": embed, "message": msg}
        )
        return msg

    async def fetch_message(self, message_id: int):
        self.fetched_ids.append(message_id)
        if message_id in self.messages:
            return self.messages[message_id]
        raise discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "Unknown Message"
        )


class FakeAuthor:
    def __init__(
        self,
        user_id: int,
        name: str,
        *,
        bot: bool = False,
        display_name: str | None = None,
    ) -> None:
        self.id = user_id
        self.name = name
        self.bot = bot
        self.display_name = display_name or f"Display_{name}"

    def __str__(self) -> str:
        return self.name


class FakeDiscordMessage:
    def __init__(
        self,
        *,
        content: str = "",
        author: FakeAuthor,
        channel: FakeChannel,
        guild: Any,
        msg_id: int = 800001,
        attachments: list[Any] | None = None,
        mentions: list[Any] | None = None,
        reference: Any = None,
        voice_flag: bool = False,
        created_at: datetime | None = None,
    ) -> None:
        self.id = msg_id
        self.content = content
        self.author = author
        self.channel = channel
        self.guild = guild
        self.attachments = list(attachments or [])
        self.mentions = list(mentions or [])
        self.reference = reference
        self.flags = SimpleNamespace(voice=voice_flag)
        self.created_at = created_at or datetime(
            2026, 12, 30, 8, 0, 0, tzinfo=timezone.utc
        )
        self.replies: list[dict[str, Any]] = []

    async def reply(self, content: Any = None, *, view: Any = None, embed: Any = None):
        reply_msg = FakeSentMessage(
            msg_id=self.id + 50 + len(self.replies),
            content=content,
            view=view,
            embed=embed,
        )
        self.replies.append(
            {"content": content, "view": view, "embed": embed, "message": reply_msg}
        )
        return reply_msg


class FakeContext:
    def __init__(
        self,
        *,
        content: str,
        author: FakeAuthor,
        channel: FakeChannel,
        guild: Any,
        msg_id: int = 700001,
        attachments: list[Any] | None = None,
    ) -> None:
        self.author = author
        self.channel = channel
        self.guild = guild
        self.command = "pm"
        self.message = FakeDiscordMessage(
            content=content,
            author=author,
            channel=channel,
            guild=guild,
            msg_id=msg_id,
            attachments=attachments,
        )
        self.replies = self.message.replies

    async def reply(self, content: Any = None, *, view: Any = None, embed: Any = None):
        return await self.message.reply(content, view=view, embed=embed)

    async def send(self, content: Any = None, *, view: Any = None, embed: Any = None):
        return await self.channel.send(content, view=view, embed=embed)


class FakeBotStub:
    def __init__(self, channels: dict[int, FakeChannel]) -> None:
        self._channels = dict(channels)

    def get_channel(self, channel_id: int):
        return self._channels.get(channel_id)

    async def fetch_channel(self, channel_id: int):
        if channel_id not in self._channels:
            raise RuntimeError(f"Channel {channel_id} not found")
        return self._channels[channel_id]


class FakeStreamResponse:
    def __init__(self, data: bytes, content_type: str = "audio/ogg; codecs=opus") -> None:
        self._data = data
        self.headers = {"Content-Type": content_type}

    async def __aenter__(self) -> FakeStreamResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self):
        yield self._data


class FakeAsyncClient:
    def __init__(self, data: bytes = b"OggS-fake-audio", content_type: str = "audio/ogg; codecs=opus") -> None:
        self._data = data
        self._content_type = content_type

    async def __aenter__(self) -> FakeAsyncClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, method: str, url: str) -> FakeStreamResponse:
        return FakeStreamResponse(self._data, content_type=self._content_type)


def _make_audio_attachment(
    *,
    filename: str = "voice-message.ogg",
    content_type: str = "audio/ogg; codecs=opus",
    url: str = "https://cdn.discordapp.com/attachments/1/2/voice-message.ogg",
    size: int = 1024,
) -> SimpleNamespace:
    return SimpleNamespace(
        filename=filename,
        content_type=content_type,
        url=url,
        size=size,
    )


def _make_image_attachment(
    *,
    filename: str = "receipt.jpg",
    content_type: str = "image/jpeg",
    url: str = "https://cdn.discordapp.com/attachments/1/2/receipt.jpg",
    size: int = 2048,
) -> SimpleNamespace:
    return SimpleNamespace(
        filename=filename,
        content_type=content_type,
        url=url,
        size=size,
    )


def _make_in_memory_session_store(*, block_writes_event: Any = None):
    import copy

    from session_store import SessionStore

    docs: dict[str, dict[str, Any]] = {}
    write_calls: list[str] = []

    class _FakeDocSnap:
        def __init__(self, doc_id: str, data: dict[str, Any] | None) -> None:
            self.id = doc_id
            self._data = copy.deepcopy(data) if data is not None else None

        @property
        def exists(self) -> bool:
            return self._data is not None

        def to_dict(self) -> dict[str, Any] | None:
            return copy.deepcopy(self._data) if self._data is not None else None

    class _FakeDocRef:
        def __init__(self, doc_id: str) -> None:
            self.id = doc_id

        def set(self, data: dict[str, Any]) -> None:
            if block_writes_event is not None:
                block_writes_event.wait(timeout=2.0)
            write_calls.append(self.id)
            docs[self.id] = copy.deepcopy(data)

        def get(self, transaction: Any = None) -> _FakeDocSnap:
            return _FakeDocSnap(self.id, docs.get(self.id))

    class _FakeCollection:
        def document(self, doc_id: str) -> _FakeDocRef:
            return _FakeDocRef(doc_id)

    store = SessionStore(_FakeCollection())
    return store, SimpleNamespace(docs=docs, write_calls=write_calls)


def _make_parse_result(
    payments: list[ParsedPaymentEntry],
    *,
    transcript: str = "",
    target_group: str | None = None,
    notes: str = "",
) -> PaymentParseResult:
    return PaymentParseResult(
        extraction=PaymentParseExtraction(
            transcript=transcript,
            target_group=target_group,
            payments=payments,
            notes=notes,
        ),
        provider="gemini",
        model="gemini-3.5-flash-lite",
        reasoning_effort=None,
        latency_ms=80,
    )


def _make_scripted_input_view(
    *,
    calls_log: list[dict[str, Any]],
    actions: list[dict[str, Any]],
):
    """Build an InputView substitute executing scripted per-invocation actions."""

    class ScriptedInputView:
        def __init__(
            self,
            owner_id: int,
            record: list[str],
            pay_text: str = "???",
            owe: bool = True,
            paid_text: str = "???",
            amount: str = "0",
            service_charge: bool = False,
            currency: str | None = None,
            reason: str = "",
            *,
            user_discord_map: Any = None,
            base_currency: str = "HKD",
            scopes: Any = None,
            ledger_id: str = "main",
            ledger_name: str = "server",
            is_main: bool = True,
            source_note: str | None = None,
        ) -> None:
            self.owner_id = owner_id
            self.record = list(record)
            self.pay_text = pay_text
            self.owe = owe
            self.paid_text = paid_text
            self.amount_text = str(amount)
            self.service_charge = service_charge
            self.currency = (currency or base_currency).upper()
            self.reason = reason
            self.scopes = scopes
            self.ledger_id = ledger_id
            self.ledger_name = ledger_name
            self.is_main = is_main
            self.source_note = source_note
            self.embed_text = discord.Embed(title="Input", description="")
            self.message: Any = None
            self.finished = False
            self.cancelled = False
            self._index = len(calls_log)
            calls_log.append(
                {
                    "owner_id": owner_id,
                    "record": list(record),
                    "pay_text": pay_text,
                    "owe": owe,
                    "paid_text": paid_text,
                    "amount": str(amount),
                    "service_charge": service_charge,
                    "currency": self.currency,
                    "reason": reason,
                    "scopes": scopes,
                    "ledger_id": ledger_id,
                    "ledger_name": ledger_name,
                    "is_main": is_main,
                    "source_note": source_note,
                }
            )

        def update_description(self) -> None:
            self.embed_text.description = f"{self.pay_text} {self.paid_text} {self.amount_text}"

        async def wait(self) -> bool:
            action = actions[min(self._index, len(actions) - 1)]
            hook = action.get("on_wait")
            if hook is not None:
                res = hook(self)
                if asyncio.iscoroutine(res):
                    await res
            for attr in ("pay_text", "owe", "paid_text", "amount_text", "service_charge", "currency", "reason", "ledger_id"):
                if attr in action:
                    setattr(self, attr, action[attr])
            mode = action.get("mode", "confirm")
            if mode == "cancel":
                self.cancelled = True
                self.finished = False
            elif mode == "timeout":
                self.cancelled = False
                self.finished = False
            else:
                self.cancelled = False
                self.finished = True
            return False

    return ScriptedInputView


def _make_scripted_confirm_batch_view(
    *,
    calls_log: list[dict[str, Any]],
    mode: str = "confirm",
    on_wait=None,
):
    class ScriptedConfirmBatchView:
        def __init__(
            self,
            owner_id: int,
            drafts: list[PaymentDraft],
            *,
            base_currency: str = "HKD",
            ledger_name: str = "server",
            is_main: bool = True,
            source_note: str | None = None,
            warnings: list[str] | None = None,
        ) -> None:
            self.owner_id = owner_id
            self.drafts = list(drafts)
            self.embed_text = discord.Embed(title="Confirm Batch", description="preview")
            self.message: Any = None
            self.confirmed = False
            self.cancelled = False
            calls_log.append(
                {
                    "owner_id": owner_id,
                    "drafts": list(drafts),
                    "base_currency": base_currency,
                    "ledger_name": ledger_name,
                    "is_main": is_main,
                    "source_note": source_note,
                    "warnings": list(warnings or []),
                }
            )

        async def wait(self) -> bool:
            if on_wait is not None:
                res = on_wait(self)
                if asyncio.iscoroutine(res):
                    await res
            if mode == "cancel":
                self.cancelled = True
                self.confirmed = False
            elif mode == "timeout":
                self.cancelled = False
                self.confirmed = False
            else:
                self.cancelled = False
                self.confirmed = True
            return False

    return ScriptedConfirmBatchView


def _make_scripted_undo_view(
    *,
    views_log: list[Any],
    actions: list[str],
    undo_user: str = "alice",
):
    def _factory(owner_id: int, show_edit_btn: bool, response_content: str, *, title: str = ""):
        idx = len(views_log)
        action = actions[min(idx, len(actions) - 1)]

        class ScriptedUndoView:
            def __init__(self) -> None:
                self.owner_id = owner_id
                self.show_edit_btn = show_edit_btn
                self.response_content = response_content
                self.embed_text = discord.Embed(title=title or "Updated", description=response_content)
                self.message: Any = None
                self.undo = False
                self.edit = False
                self.undo_user: str | None = None
                self.cancelled_at: datetime | None = None

            async def wait(self) -> bool:
                if action == "edit":
                    self.undo = True
                    self.edit = True
                    self.undo_user = undo_user
                    self.cancelled_at = datetime(2026, 12, 30, 8, 5, 0, tzinfo=timezone.utc)
                    return False
                if action == "undo":
                    self.undo = True
                    self.edit = False
                    self.undo_user = undo_user
                    self.cancelled_at = datetime(2026, 12, 30, 8, 5, 0, tzinfo=timezone.utc)
                    return False
                return True

        view = ScriptedUndoView()
        views_log.append(view)
        return view

    return _factory


def _get_on_message_listeners(bot: Any) -> list[Any]:
    return list(bot.extra_events.get("on_message", []))


async def _dispatch_on_message(bot: Any, message: Any) -> None:
    listeners = _get_on_message_listeners(bot)
    assert listeners, "Expected at least one @bot.listen('on_message') listener"
    for listener in listeners:
        await listener(message)


def test_pm_with_audio_attachment_routes_to_llm_and_edit_skips_llm():
    repo = _make_repo()
    manager = GuildRuntimeManager(repo)
    guild_state = manager.get_guild(GUILD_ID)
    main_pay_ch = FakeChannel(MAIN_PAY_CH, "payments")
    main_log_ch = FakeChannel(MAIN_LOG_CH, "pay-log")
    japan_log_ch = FakeChannel(JAPAN_LOG_CH, "japan-log")
    bot = FakeBotStub(
        {
            MAIN_PAY_CH: main_pay_ch,
            MAIN_LOG_CH: main_log_ch,
            JAPAN_LOG_CH: japan_log_ch,
        }
    )

    parser_calls: list[dict[str, Any]] = []

    async def fake_parser(**kwargs: Any) -> PaymentParseResult:
        parser_calls.append(dict(kwargs))
        return _make_parse_result(
            [
                ParsedPaymentEntry(
                    ppl_to_pay=["bob"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=150.0,
                    service_charge=False,
                    currency="HKD",
                    reason="dinner",
                )
            ],
            transcript="bob欠我150蚊食飯",
        )

    input_calls: list[dict[str, Any]] = []
    undo_views: list[Any] = []

    # 1st InputView confirms LLM draft; 1st UndoView clicks Edit;
    # 2nd InputView edits amount to 180 and confirms; 2nd UndoView stays idle.
    input_view_cls = _make_scripted_input_view(
        calls_log=input_calls,
        actions=[
            {"mode": "confirm"},
            {"mode": "confirm", "amount_text": "180"},
        ],
    )
    undo_view_cls = _make_scripted_undo_view(
        views_log=undo_views,
        actions=["edit", "none"],
        undo_user="alice",
    )

    def llm_source_factory(ledger: Any, **kwargs: Any) -> LLMSource:
        return LLMSource(
            ledger,
            http_client_factory=lambda **_: FakeAsyncClient(),
            **kwargs,
        )

    pipeline = PaymentPipeline(
        guild_state.main_ledger,
        repo,
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
        undo_view_cls=undo_view_cls,
        input_view_cls=input_view_cls,
    )

    ctx = FakeContext(
        content="!pm dinner note",
        author=FakeAuthor(ALICE_ID, "alice_dc"),
        channel=main_pay_ch,
        guild=SimpleNamespace(id=GUILD_ID),
        msg_id=881001,
        attachments=[_make_audio_attachment()],
    )

    asyncio.run(
        pipeline.run_pm_command(
            bot,
            ctx,
            guild_state=guild_state,
            runtime_manager=manager,
            llm_source_factory=llm_source_factory,
            llm_parser=fake_parser,
        )
    )

    # LLM was called ONCE (never re-called on Edit!)
    assert len(parser_calls) == 1
    assert parser_calls[0]["text"] == "dinner note"
    assert parser_calls[0]["audio_bytes"] == b"OggS-fake-audio"
    assert parser_calls[0]["speaker"] == "alice"

    # InputView opened twice: first from LLM, second from Edit with prev_draft
    assert len(input_calls) == 2
    assert input_calls[0]["pay_text"] == "bob"
    assert input_calls[0]["paid_text"] == "alice"
    assert input_calls[0]["amount"] == "150.0"
    assert "Heard:" in (input_calls[0]["source_note"] or "")
    assert input_calls[1]["pay_text"] == "bob"
    assert input_calls[1]["paid_text"] == "alice"
    assert input_calls[1]["amount"] == "150.0"
    assert input_calls[1]["source_note"] is None

    # UndoView had allows_edit=True; first payment was reversed and replaced by 180
    assert len(undo_views) == 2
    assert undo_views[0].show_edit_btn is True
    assert guild_state.main_ledger.records["alice"] == 180.0
    assert guild_state.main_ledger.records["bob"] == -180.0

    # Payment log wrote "!pm (audio) ..." and source_message_id=ctx.message.id
    payment_logs = [log for log in repo.guild_logs if log["type"] == "payment"]
    assert len(payment_logs) == 2
    assert payment_logs[0]["command"] == "!pm (audio) bob欠我150蚊食飯"
    assert payment_logs[0]["source_message_id"] == 881001
    assert payment_logs[1]["command"] == "!pm (audio) bob欠我150蚊食飯"
    assert payment_logs[1]["source_message_id"] == 881001

    # !pm -g japan + audio locks explicit_target="japan" even if LLM tries target_group="server"
    japan_parser_calls: list[dict[str, Any]] = []

    async def fake_japan_parser(**kwargs: Any) -> PaymentParseResult:
        japan_parser_calls.append(dict(kwargs))
        return _make_parse_result(
            [
                ParsedPaymentEntry(
                    ppl_to_pay=["bob"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=500.0,
                    currency="JPY",
                    reason="ramen",
                )
            ],
            transcript="bob欠我500羊拉麵",
            target_group="server",
        )

    japan_input_calls: list[dict[str, Any]] = []
    japan_undo_views: list[Any] = []
    japan_pipeline = PaymentPipeline(
        guild_state.main_ledger,
        repo,
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
        undo_view_cls=_make_scripted_undo_view(views_log=japan_undo_views, actions=["none"]),
        input_view_cls=_make_scripted_input_view(
            calls_log=japan_input_calls, actions=[{"mode": "confirm"}]
        ),
    )
    ctx_japan = FakeContext(
        content="!pm -g japan",
        author=FakeAuthor(ALICE_ID, "alice_dc"),
        channel=main_pay_ch,
        guild=SimpleNamespace(id=GUILD_ID),
        msg_id=881002,
        attachments=[_make_audio_attachment()],
    )
    asyncio.run(
        japan_pipeline.run_pm_command(
            bot,
            ctx_japan,
            guild_state=guild_state,
            runtime_manager=manager,
            llm_source_factory=llm_source_factory,
            llm_parser=fake_japan_parser,
        )
    )
    assert len(japan_parser_calls) == 1
    assert japan_parser_calls[0]["available_groups"] is None
    assert sorted(japan_parser_calls[0]["valid_users"]) == ["alice", "bob"]
    assert guild_state.groups["grp-japan"].records == {"alice": 500.0, "bob": -500.0}

    # Non-member ("tom") running !pm -g japan + audio is rejected BEFORE calling LLM
    forbidden_calls = 0

    async def forbidden_parser(**kwargs: Any) -> PaymentParseResult:
        nonlocal forbidden_calls
        forbidden_calls += 1
        raise AssertionError("LLM must not be called for non-member -g japan")

    ctx_outsider = FakeContext(
        content="!pm -g japan",
        author=FakeAuthor(TOM_ID, "tom_dc"),
        channel=main_pay_ch,
        guild=SimpleNamespace(id=GUILD_ID),
        msg_id=881003,
        attachments=[_make_audio_attachment()],
    )
    asyncio.run(
        japan_pipeline.run_pm_command(
            bot,
            ctx_outsider,
            guild_state=guild_state,
            runtime_manager=manager,
            llm_source_factory=llm_source_factory,
            llm_parser=forbidden_parser,
        )
    )
    assert forbidden_calls == 0
    assert any("not a member of group 'japan'" in str(r["content"]) for r in ctx_outsider.replies)


def test_on_message_bot_mention_text_and_linked_user_mention_substitution(monkeypatch):
    import main as main_mod
    from payment import payment_logic

    # Direct unit test of substitute_linked_mentions (zero Discord display name usage)
    user_map = {"alice": str(ALICE_ID), "bob": str(BOB_ID), "ghost": None}
    assert (
        main_mod.substitute_linked_mentions(
            f"<@{BOB_ID}> and <@!{ALICE_ID}> and <@{UNLINKED_ID}>", user_map
        )
        == f"bob and alice and <@{UNLINKED_ID}>"
    )

    repo = _make_repo()
    manager = GuildRuntimeManager(repo)
    guild_state = manager.get_guild(GUILD_ID)
    main_pay_ch = FakeChannel(MAIN_PAY_CH, "payments")
    main_log_ch = FakeChannel(MAIN_LOG_CH, "pay-log")
    other_ch = FakeChannel(OTHER_CH, "general")
    guild = SimpleNamespace(id=GUILD_ID)
    unreg_guild = SimpleNamespace(id=UNREG_GUILD_ID)

    bot = main_mod.create_bot(runtime_manager=manager, firebase_mgr=repo)
    bot._connection.user = SimpleNamespace(id=BOT_USER_ID, name="paymentbot", bot=True)
    monkeypatch.setattr(
        bot,
        "get_channel",
        lambda cid: {MAIN_PAY_CH: main_pay_ch, MAIN_LOG_CH: main_log_ch, OTHER_CH: other_ch}.get(cid),
    )

    parser_calls: list[dict[str, Any]] = []

    async def fake_parser(**kwargs: Any) -> PaymentParseResult:
        parser_calls.append(dict(kwargs))
        return _make_parse_result(
            [
                ParsedPaymentEntry(
                    ppl_to_pay=["bob"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=50.0,
                    currency="HKD",
                    reason="lunch",
                )
            ]
        )

    input_calls: list[dict[str, Any]] = []
    undo_views: list[Any] = []
    real_pipeline_cls = payment_logic.PaymentPipeline

    def patched_pipeline_cls(ledger, log_store, **kwargs):
        return real_pipeline_cls(
            ledger,
            log_store,
            exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
            undo_view_cls=_make_scripted_undo_view(views_log=undo_views, actions=["none"]),
            input_view_cls=_make_scripted_input_view(
                calls_log=input_calls, actions=[{"mode": "confirm"}]
            ),
            task_tracker=kwargs.get("task_tracker"),
        )

    monkeypatch.setattr(payment_logic, "PaymentPipeline", patched_pipeline_cls)

    real_nl_payment = payment_logic.natural_language_payment

    async def wrapped_nl_payment(*args, **kwargs):
        kwargs.setdefault("llm_parser", fake_parser)
        return await real_nl_payment(*args, **kwargs)

    monkeypatch.setattr(main_mod, "natural_language_payment", wrapped_nl_payment)

    session_store, _ = _make_in_memory_session_store()
    monkeypatch.setattr(payment_logic, "APP_PUBLIC_URL", "https://pay.example.com")
    monkeypatch.setattr(payment_logic, "get_default_store", lambda: session_store)

    async def _run():
        # 1) @bot <@BOB_ID> owes me 50 -> substitutes linked mention, runs pipeline
        msg = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}> <@{BOB_ID}> owes me 50 for lunch",
            author=FakeAuthor(ALICE_ID, "alice_dc", display_name="SecretAliceNick"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=882001,
        )
        await _dispatch_on_message(bot, msg)
        assert len(parser_calls) == 1
        assert parser_calls[0]["text"] == "bob owes me 50 for lunch"
        assert parser_calls[0]["speaker"] == "alice"
        assert "SecretAliceNick" not in str(parser_calls[0])
        assert guild_state.main_ledger.records["alice"] == 50.0
        assert guild_state.main_ledger.records["bob"] == -50.0
        pay_logs = [log for log in repo.guild_logs if log["type"] == "payment"]
        assert pay_logs[-1]["command"] == f"<@{BOT_USER_ID}> <@{BOB_ID}> owes me 50 for lunch"
        assert pay_logs[-1]["source_message_id"] == 882001

        # 2) Bare @bot (no text, no reply, no audio, no image) -> instant /pay link, 0 new LLM calls
        bare_msg = FakeDiscordMessage(
            content=f"<@!{BOT_USER_ID}>   ",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=882002,
        )
        await _dispatch_on_message(bot, bare_msg)
        assert len(parser_calls) == 1
        assert len(bare_msg.replies) == 1
        bare_reply = str(bare_msg.replies[0]["content"])
        assert "https://pay.example.com/pay/" in bare_reply
        assert "💳 Payment form ready!" in bare_reply
        assert "2 hours" in bare_reply

        # 3) @bot outside payment channel -> redirect message, 0 new LLM calls
        wrong_ch_msg = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}> bob owes me 20",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=other_ch,
            guild=guild,
            msg_id=882003,
        )
        await _dispatch_on_message(bot, wrong_ch_msg)
        assert len(parser_calls) == 1
        assert (
            wrong_ch_msg.replies[0]["content"]
            == f"Please input the record in <#{MAIN_PAY_CH}> or a group's linked payment channel."
        )

        # 4) @bot when paused -> paused message, 0 new LLM calls
        manager.toggle_active(GUILD_ID, datetime(2026, 12, 30, 8, 1, tzinfo=timezone.utc))
        paused_msg = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}> bob owes me 20",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=882004,
        )
        await _dispatch_on_message(bot, paused_msg)
        assert len(parser_calls) == 1
        assert (
            paused_msg.replies[0]["content"]
            == "Bot is currently paused in this server! A server admin can run !switch to start it."
        )

        # 5) @bot when unconfigured -> setup message, 0 new LLM calls
        unreg_msg = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}> bob owes me 20",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=other_ch,
            guild=unreg_guild,
            msg_id=882005,
        )
        await _dispatch_on_message(bot, unreg_msg)
        assert len(parser_calls) == 1
        assert "!setup" in str(unreg_msg.replies[0]["content"])

    asyncio.run(_run())


def test_on_message_ignores_accidental_reply_ping_without_mention_tag(monkeypatch):
    import main as main_mod

    repo = _make_repo()
    manager = GuildRuntimeManager(repo)
    main_pay_ch = FakeChannel(MAIN_PAY_CH, "payments")
    guild = SimpleNamespace(id=GUILD_ID)

    bot = main_mod.create_bot(runtime_manager=manager, firebase_mgr=repo)
    bot_user = SimpleNamespace(id=BOT_USER_ID, name="paymentbot", bot=True)
    bot._connection.user = bot_user

    nl_calls: list[dict[str, Any]] = []

    async def spy_nl_payment(*args, **kwargs):
        nl_calls.append({"args": args, "kwargs": kwargs})

    monkeypatch.setattr(main_mod, "natural_language_payment", spy_nl_payment)

    async def _run():
        # Discord reply-ping puts bot.user in message.mentions, but content has NO <@BOT_USER_ID>
        bot_prev_msg = FakeDiscordMessage(
            content="Payment record successfully updated!",
            author=FakeAuthor(BOT_USER_ID, "paymentbot", bot=True),
            channel=main_pay_ch,
            guild=guild,
            msg_id=883000,
        )
        reply_ping_msg = FakeDiscordMessage(
            content="thanks bro!",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=883001,
            mentions=[bot_user],
            reference=SimpleNamespace(message_id=883000, resolved=bot_prev_msg),
        )
        await _dispatch_on_message(bot, reply_ping_msg)
        assert nl_calls == []
        assert reply_ping_msg.replies == []

        # Similar prefix ID (<@9990001> vs BOT_USER_ID=999000) must also NOT trigger
        prefix_msg = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}1> owes me 50",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=883002,
            mentions=[bot_user],
        )
        await _dispatch_on_message(bot, prefix_msg)
        assert nl_calls == []
        assert prefix_msg.replies == []

    asyncio.run(_run())


def test_on_message_reply_mention_cross_user_dual_speaker_attribution(monkeypatch):
    import main as main_mod
    from payment import payment_logic

    repo = _make_repo()
    manager = GuildRuntimeManager(repo)
    guild_state = manager.get_guild(GUILD_ID)
    main_pay_ch = FakeChannel(MAIN_PAY_CH, "payments")
    main_log_ch = FakeChannel(MAIN_LOG_CH, "pay-log")
    japan_log_ch = FakeChannel(JAPAN_LOG_CH, "japan-log")
    guild = SimpleNamespace(id=GUILD_ID)

    bot = main_mod.create_bot(runtime_manager=manager, firebase_mgr=repo)
    bot._connection.user = SimpleNamespace(id=BOT_USER_ID, name="paymentbot", bot=True)
    monkeypatch.setattr(
        bot,
        "get_channel",
        lambda cid: {
            MAIN_PAY_CH: main_pay_ch,
            MAIN_LOG_CH: main_log_ch,
            JAPAN_LOG_CH: japan_log_ch,
        }.get(cid),
    )

    # Patch LLMSource used inside PaymentPipeline so audio downloads use FakeAsyncClient
    from payment import pipeline as pipeline_mod

    real_llm_source = pipeline_mod.LLMSource
    monkeypatch.setattr(
        pipeline_mod,
        "LLMSource",
        lambda ledger, **kw: real_llm_source(
            ledger,
            http_client_factory=lambda **_: FakeAsyncClient(b"OggS-user-a-voice"),
            **kw,
        ),
    )

    parser_calls: list[dict[str, Any]] = []

    async def fake_parser(**kwargs: Any) -> PaymentParseResult:
        parser_calls.append(dict(kwargs))
        return _make_parse_result(
            [
                ParsedPaymentEntry(
                    ppl_to_pay=["bob"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=300.0,
                    currency="JPY",
                    reason="ramen",
                )
            ],
            transcript="我俾咗300蚊",
            target_group="japan",
        )

    input_calls: list[dict[str, Any]] = []
    undo_views: list[Any] = []
    real_pipeline_cls = payment_logic.PaymentPipeline

    def patched_pipeline_cls(ledger, log_store, **kwargs):
        return real_pipeline_cls(
            ledger,
            log_store,
            exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
            undo_view_cls=_make_scripted_undo_view(views_log=undo_views, actions=["none"]),
            input_view_cls=_make_scripted_input_view(
                calls_log=input_calls, actions=[{"mode": "confirm"}]
            ),
            task_tracker=kwargs.get("task_tracker"),
        )

    monkeypatch.setattr(payment_logic, "PaymentPipeline", patched_pipeline_cls)

    real_nl_payment = payment_logic.natural_language_payment

    async def wrapped_nl_payment(*args, **kwargs):
        kwargs.setdefault("llm_parser", fake_parser)
        return await real_nl_payment(*args, **kwargs)

    monkeypatch.setattr(main_mod, "natural_language_payment", wrapped_nl_payment)

    async def _run():
        # 1) Linked User A (alice) posts voice message, User B (bob) replies "@bot in japan group"
        user_a_voice_att = _make_audio_attachment(filename="alice_voice.ogg")
        user_a_msg = FakeDiscordMessage(
            content="",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=884001,
            attachments=[user_a_voice_att],
            voice_flag=True,
        )
        user_b_reply = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}> in japan group",
            author=FakeAuthor(BOB_ID, "bob_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=884002,
            reference=SimpleNamespace(message_id=884001, resolved=user_a_msg),
        )
        await _dispatch_on_message(bot, user_b_reply)

        assert len(parser_calls) == 1
        assert parser_calls[0]["speaker"] == "bob"
        assert parser_calls[0]["audio_speaker"] == "alice"
        assert parser_calls[0]["referenced_speaker"] == "alice"
        assert parser_calls[0]["text"] == "in japan group"
        assert parser_calls[0]["audio_bytes"] == b"OggS-user-a-voice"

        # User B owns InputView & scopes
        assert len(input_calls) == 1
        assert input_calls[0]["owner_id"] == BOB_ID
        assert input_calls[0]["ledger_id"] == "grp-japan"
        assert guild_state.groups["grp-japan"].records == {"alice": 300.0, "bob": -300.0}

        pay_logs = [log for log in repo.guild_logs if log["type"] == "payment"]
        assert pay_logs[-1]["command"] == "@bot (audio) 我俾咗300蚊"
        assert pay_logs[-1]["source_message_id"] == 884002

        # 2) Unlinked User C posts voice message (fetched via channel.fetch_message when resolved=None);
        #    User B replies "@bot" -> audio_speaker MUST be "" (empty string, NOT None/bob!)
        unlinked_audio_msg = FakeDiscordMessage(
            content="",
            author=FakeAuthor(UNLINKED_ID, "stranger_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=884010,
            attachments=[_make_audio_attachment(filename="stranger.ogg")],
            voice_flag=True,
        )
        main_pay_ch.messages[884010] = unlinked_audio_msg

        captured_unlinked: list[dict[str, Any]] = []

        async def spy_nl_unlinked(bot_arg, ctx_arg, runtime_arg=None, **kwargs):
            captured_unlinked.append(dict(kwargs))

        monkeypatch.setattr(main_mod, "natural_language_payment", spy_nl_unlinked)

        user_b_reply_unlinked = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}>",
            author=FakeAuthor(BOB_ID, "bob_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=884011,
            reference=SimpleNamespace(message_id=884010, resolved=None),
        )
        await _dispatch_on_message(bot, user_b_reply_unlinked)
        assert 884010 in main_pay_ch.fetched_ids
        assert len(captured_unlinked) == 1
        assert captured_unlinked[0]["audio_speaker"] == ""
        assert captured_unlinked[0]["referenced_speaker"] is None
        assert captured_unlinked[0]["text"] is None
        assert captured_unlinked[0]["audio_attachment"] is unlinked_audio_msg.attachments[0]

        # 3) Cross-user text reply with linked <@user> mention in referenced message
        user_a_text_msg = FakeDiscordMessage(
            content=f"I paid 200 for <@{BOB_ID}>",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=884020,
        )
        user_b_text_reply = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}> in japan group",
            author=FakeAuthor(BOB_ID, "bob_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=884021,
            reference=SimpleNamespace(message_id=884020, resolved=user_a_text_msg),
        )
        await _dispatch_on_message(bot, user_b_text_reply)
        assert len(captured_unlinked) == 2
        assert captured_unlinked[1]["referenced_text"] == "I paid 200 for bob"
        assert captured_unlinked[1]["referenced_speaker"] == "alice"
        assert captured_unlinked[1]["text"] == "in japan group"

    asyncio.run(_run())


def test_on_message_native_voice_message_gating(monkeypatch):
    import main as main_mod
    from payment import payment_logic

    repo = _make_repo()
    manager = GuildRuntimeManager(repo)
    guild_state = manager.get_guild(GUILD_ID)
    main_pay_ch = FakeChannel(MAIN_PAY_CH, "payments")
    main_log_ch = FakeChannel(MAIN_LOG_CH, "pay-log")
    japan_pay_ch = FakeChannel(JAPAN_PAY_CH, "japan-pay")
    japan_log_ch = FakeChannel(JAPAN_LOG_CH, "japan-log")
    other_ch = FakeChannel(OTHER_CH, "general")
    guild = SimpleNamespace(id=GUILD_ID)
    unreg_guild = SimpleNamespace(id=UNREG_GUILD_ID)

    bot = main_mod.create_bot(runtime_manager=manager, firebase_mgr=repo)
    bot._connection.user = SimpleNamespace(id=BOT_USER_ID, name="paymentbot", bot=True)
    monkeypatch.setattr(
        bot,
        "get_channel",
        lambda cid: {
            MAIN_PAY_CH: main_pay_ch,
            MAIN_LOG_CH: main_log_ch,
            JAPAN_PAY_CH: japan_pay_ch,
            JAPAN_LOG_CH: japan_log_ch,
            OTHER_CH: other_ch,
        }.get(cid),
    )
    from payment import pipeline as pipeline_mod

    real_llm_source = pipeline_mod.LLMSource
    monkeypatch.setattr(
        pipeline_mod,
        "LLMSource",
        lambda ledger, **kw: real_llm_source(
            ledger,
            http_client_factory=lambda **_: FakeAsyncClient(b"OggS-native-voice"),
            **kw,
        ),
    )

    parser_calls: list[dict[str, Any]] = []

    async def fake_parser(**kwargs: Any) -> PaymentParseResult:
        parser_calls.append(dict(kwargs))
        return _make_parse_result(
            [
                ParsedPaymentEntry(
                    ppl_to_pay=["bob"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=75.0,
                    currency=None,
                    reason="taxi",
                )
            ],
            transcript="bob欠我75蚊搭的士",
        )

    input_calls: list[dict[str, Any]] = []
    undo_views: list[Any] = []
    real_pipeline_cls = payment_logic.PaymentPipeline

    def patched_pipeline_cls(ledger, log_store, **kwargs):
        return real_pipeline_cls(
            ledger,
            log_store,
            exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
            undo_view_cls=_make_scripted_undo_view(views_log=undo_views, actions=["none"]),
            input_view_cls=_make_scripted_input_view(
                calls_log=input_calls, actions=[{"mode": "confirm"}]
            ),
            task_tracker=kwargs.get("task_tracker"),
        )

    monkeypatch.setattr(payment_logic, "PaymentPipeline", patched_pipeline_cls)

    real_nl_payment = payment_logic.natural_language_payment

    async def wrapped_nl_payment(*args, **kwargs):
        kwargs.setdefault("llm_parser", fake_parser)
        return await real_nl_payment(*args, **kwargs)

    monkeypatch.setattr(main_mod, "natural_language_payment", wrapped_nl_payment)

    async def _run():
        # 1) Native voice message in main payment channel -> auto-triggers with trigger_kind="voice"
        voice_main = FakeDiscordMessage(
            content="",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=885001,
            attachments=[_make_audio_attachment()],
            voice_flag=True,
        )
        await _dispatch_on_message(bot, voice_main)
        assert len(parser_calls) == 1
        assert guild_state.main_ledger.records["alice"] == 75.0
        assert guild_state.main_ledger.records["bob"] == -75.0
        pay_logs = [log for log in repo.guild_logs if log["type"] == "payment"]
        assert pay_logs[-1]["command"] == "[voice] bob欠我75蚊搭的士"
        assert pay_logs[-1]["source_message_id"] == 885001

        # 2) Native voice message in linked group payment channel -> auto-triggers targeting japan
        voice_japan = FakeDiscordMessage(
            content="",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=japan_pay_ch,
            guild=guild,
            msg_id=885002,
            attachments=[_make_audio_attachment()],
            voice_flag=True,
        )
        await _dispatch_on_message(bot, voice_japan)
        assert len(parser_calls) == 2
        assert guild_state.groups["grp-japan"].records["alice"] == 75.0
        assert guild_state.groups["grp-japan"].records["bob"] == -75.0

        # 3) Non-payment channel -> silently ignored (0 replies, 0 LLM calls)
        voice_other = FakeDiscordMessage(
            content="",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=other_ch,
            guild=guild,
            msg_id=885003,
            attachments=[_make_audio_attachment()],
            voice_flag=True,
        )
        await _dispatch_on_message(bot, voice_other)
        assert len(parser_calls) == 2
        assert voice_other.replies == []

        # 4) DM (guild=None) -> silently ignored
        voice_dm = FakeDiscordMessage(
            content="",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=FakeChannel(99999, "dm"),
            guild=None,
            msg_id=885004,
            attachments=[_make_audio_attachment()],
            voice_flag=True,
        )
        await _dispatch_on_message(bot, voice_dm)
        assert len(parser_calls) == 2
        assert voice_dm.replies == []

        # 5) Unconfigured server -> silently ignored
        voice_unreg = FakeDiscordMessage(
            content="",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=other_ch,
            guild=unreg_guild,
            msg_id=885005,
            attachments=[_make_audio_attachment()],
            voice_flag=True,
        )
        await _dispatch_on_message(bot, voice_unreg)
        assert len(parser_calls) == 2
        assert voice_unreg.replies == []

        # 6) Prefix command starting with "!" (e.g. !pm + audio) -> ignored by on_message
        pm_audio_msg = FakeDiscordMessage(
            content=f"!pm <@{BOT_USER_ID}>",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=885006,
            attachments=[_make_audio_attachment()],
            voice_flag=True,
        )
        await _dispatch_on_message(bot, pm_audio_msg)
        assert len(parser_calls) == 2
        assert pm_audio_msg.replies == []

        # 7) Paused server -> native voice message silently ignored
        manager.toggle_active(GUILD_ID, datetime(2026, 12, 30, 8, 2, tzinfo=timezone.utc))
        voice_paused = FakeDiscordMessage(
            content="",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=885007,
            attachments=[_make_audio_attachment()],
            voice_flag=True,
        )
        await _dispatch_on_message(bot, voice_paused)
        assert len(parser_calls) == 2
        assert voice_paused.replies == []

    asyncio.run(_run())


def test_confirm_refuses_mutation_when_server_paused_or_group_deleted_mid_preview():
    # Case 1: InputView (single NL payment) paused mid-preview -> refuses mutation
    repo1 = _make_repo()
    mgr1 = GuildRuntimeManager(repo1)
    gs1 = mgr1.get_guild(GUILD_ID)
    pay_ch1 = FakeChannel(MAIN_PAY_CH, "payments")
    bot1 = FakeBotStub({MAIN_PAY_CH: pay_ch1, MAIN_LOG_CH: FakeChannel(MAIN_LOG_CH)})

    async def single_parser(**kwargs: Any) -> PaymentParseResult:
        return _make_parse_result(
            [
                ParsedPaymentEntry(
                    ppl_to_pay=["bob"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=100.0,
                    currency="HKD",
                    reason="coffee",
                )
            ]
        )

    input_calls1: list[dict[str, Any]] = []
    input_view1 = _make_scripted_input_view(
        calls_log=input_calls1,
        actions=[
            {
                "mode": "confirm",
                "on_wait": lambda _view: mgr1.toggle_active(
                    GUILD_ID, datetime(2026, 12, 30, 8, 10, tzinfo=timezone.utc)
                ),
            }
        ],
    )
    pipe1 = PaymentPipeline(
        gs1.main_ledger,
        repo1,
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
        input_view_cls=input_view1,
    )
    ctx1 = FakeContext(
        content=f"<@{BOT_USER_ID}> bob owes me 100",
        author=FakeAuthor(ALICE_ID, "alice_dc"),
        channel=pay_ch1,
        guild=SimpleNamespace(id=GUILD_ID),
        msg_id=886001,
    )
    asyncio.run(
        pipe1.run_nl_payment(
            bot1,
            ctx1,
            text="bob owes me 100",
            guild_state=gs1,
            runtime_manager=mgr1,
            llm_parser=single_parser,
        )
    )
    assert gs1.main_ledger.records == {"alice": 0.0, "bob": 0.0, "tom": 0.0}
    assert repo1.guild_logs == []
    assert any(
        "Bot is currently paused in this server! A server admin can run !switch to start it."
        in str(r["content"])
        for r in ctx1.replies
    )

    # Case 2: ConfirmBatchView (2+ NL payments) paused mid-preview -> refuses mutation
    repo2 = _make_repo()
    mgr2 = GuildRuntimeManager(repo2)
    gs2 = mgr2.get_guild(GUILD_ID)
    pay_ch2 = FakeChannel(MAIN_PAY_CH, "payments")
    bot2 = FakeBotStub({MAIN_PAY_CH: pay_ch2, MAIN_LOG_CH: FakeChannel(MAIN_LOG_CH)})

    async def batch_parser(**kwargs: Any) -> PaymentParseResult:
        return _make_parse_result(
            [
                ParsedPaymentEntry(
                    ppl_to_pay=["bob"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=50.0,
                    currency="HKD",
                    reason="coffee",
                ),
                ParsedPaymentEntry(
                    ppl_to_pay=["tom"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=80.0,
                    currency="HKD",
                    reason="lunch",
                ),
            ]
        )

    batch_calls2: list[dict[str, Any]] = []
    batch_view2 = _make_scripted_confirm_batch_view(
        calls_log=batch_calls2,
        mode="confirm",
        on_wait=lambda _view: mgr2.toggle_active(
            GUILD_ID, datetime(2026, 12, 30, 8, 11, tzinfo=timezone.utc)
        ),
    )
    pipe2 = PaymentPipeline(
        gs2.main_ledger,
        repo2,
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
        confirm_batch_view_cls=batch_view2,
    )
    ctx2 = FakeContext(
        content=f"<@{BOT_USER_ID}> bob owes me 50 and tom owes me 80",
        author=FakeAuthor(ALICE_ID, "alice_dc"),
        channel=pay_ch2,
        guild=SimpleNamespace(id=GUILD_ID),
        msg_id=886002,
    )
    asyncio.run(
        pipe2.run_nl_payment(
            bot2,
            ctx2,
            text="bob owes me 50 and tom owes me 80",
            guild_state=gs2,
            runtime_manager=mgr2,
            llm_parser=batch_parser,
        )
    )
    assert gs2.main_ledger.records == {"alice": 0.0, "bob": 0.0, "tom": 0.0}
    assert repo2.guild_logs == []
    assert any(
        "Bot is currently paused in this server! A server admin can run !switch to start it."
        in str(r["content"])
        for r in ctx2.replies
    )

    # Case 3: ConfirmBatchView targeting japan group deleted mid-preview -> refuses mutation
    repo3 = _make_repo()
    mgr3 = GuildRuntimeManager(repo3)
    gs3 = mgr3.get_guild(GUILD_ID)
    pay_ch3 = FakeChannel(MAIN_PAY_CH, "payments")
    bot3 = FakeBotStub({MAIN_PAY_CH: pay_ch3, JAPAN_LOG_CH: FakeChannel(JAPAN_LOG_CH)})

    async def japan_batch_parser(**kwargs: Any) -> PaymentParseResult:
        return _make_parse_result(
            [
                ParsedPaymentEntry(
                    ppl_to_pay=["bob"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=500.0,
                    currency="JPY",
                    reason="ramen",
                ),
                ParsedPaymentEntry(
                    ppl_to_pay=["bob"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=300.0,
                    currency="JPY",
                    reason="train",
                ),
            ],
            target_group="japan",
        )

    batch_calls3: list[dict[str, Any]] = []
    batch_view3 = _make_scripted_confirm_batch_view(
        calls_log=batch_calls3,
        mode="confirm",
        on_wait=lambda _view: mgr3.delete_group(GUILD_ID, "grp-japan"),
    )
    pipe3 = PaymentPipeline(
        gs3.main_ledger,
        repo3,
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
        confirm_batch_view_cls=batch_view3,
    )
    ctx3 = FakeContext(
        content=f"<@{BOT_USER_ID}> in japan bob owes me 500 ramen and 300 train",
        author=FakeAuthor(ALICE_ID, "alice_dc"),
        channel=pay_ch3,
        guild=SimpleNamespace(id=GUILD_ID),
        msg_id=886003,
    )
    asyncio.run(
        pipe3.run_nl_payment(
            bot3,
            ctx3,
            text="in japan bob owes me 500 ramen and 300 train",
            guild_state=gs3,
            runtime_manager=mgr3,
            llm_parser=japan_batch_parser,
        )
    )
    assert gs3.main_ledger.records == {"alice": 0.0, "bob": 0.0, "tom": 0.0}
    assert "grp-japan" not in gs3.groups
    assert repo3.guild_logs == []
    assert any("Selected group no longer exists." in str(r["content"]) for r in ctx3.replies)


def test_nl_payment_handled_zero_results_and_edit_never_recalls_llm():
    repo = _make_repo()
    manager = GuildRuntimeManager(repo)
    gs = manager.get_guild(GUILD_ID)
    pay_ch = FakeChannel(MAIN_PAY_CH, "payments")
    log_ch = FakeChannel(MAIN_LOG_CH, "pay-log")
    bot = FakeBotStub({MAIN_PAY_CH: pay_ch, MAIN_LOG_CH: log_ch})

    # 1) 0 payments -> result.handled=True -> no duplicate "No valid payment records found." reply
    async def empty_parser(**kwargs: Any) -> PaymentParseResult:
        return _make_parse_result([], notes="Just saying hello")

    pipe_empty = PaymentPipeline(
        gs.main_ledger,
        repo,
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
    )
    ctx_empty = FakeContext(
        content=f"<@{BOT_USER_ID}> hello there",
        author=FakeAuthor(ALICE_ID, "alice_dc"),
        channel=pay_ch,
        guild=SimpleNamespace(id=GUILD_ID),
        msg_id=887001,
    )
    asyncio.run(
        pipe_empty.run_nl_payment(
            bot,
            ctx_empty,
            text="hello there",
            guild_state=gs,
            runtime_manager=manager,
            llm_parser=empty_parser,
        )
    )
    # Only the initial status reply (edited in place by LLMSource); zero extra replies
    assert len(ctx_empty.replies) == 1
    assert any("Couldn't find a payment" in str(e["content"]) for e in ctx_empty.replies[0]["message"].edits)
    assert gs.main_ledger.records == {"alice": 0.0, "bob": 0.0, "tom": 0.0}

    # 2) Single NL mention payment -> Enter -> Edit reopens InputView directly without re-calling LLM
    llm_calls = 0

    async def one_shot_parser(**kwargs: Any) -> PaymentParseResult:
        nonlocal llm_calls
        llm_calls += 1
        return _make_parse_result(
            [
                ParsedPaymentEntry(
                    ppl_to_pay=["bob"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=60.0,
                    currency="HKD",
                    reason="tea",
                )
            ]
        )

    input_calls: list[dict[str, Any]] = []
    undo_views: list[Any] = []
    pipe_edit = PaymentPipeline(
        gs.main_ledger,
        repo,
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
        input_view_cls=_make_scripted_input_view(
            calls_log=input_calls,
            actions=[
                {"mode": "confirm"},
                {"mode": "confirm", "amount_text": "90"},
            ],
        ),
        undo_view_cls=_make_scripted_undo_view(
            views_log=undo_views,
            actions=["edit", "none"],
            undo_user="alice",
        ),
    )
    ctx_edit = FakeContext(
        content=f"<@{BOT_USER_ID}> bob owes me 60 for tea",
        author=FakeAuthor(ALICE_ID, "alice_dc"),
        channel=pay_ch,
        guild=SimpleNamespace(id=GUILD_ID),
        msg_id=887002,
    )
    asyncio.run(
        pipe_edit.run_nl_payment(
            bot,
            ctx_edit,
            text="bob owes me 60 for tea",
            guild_state=gs,
            runtime_manager=manager,
            llm_parser=one_shot_parser,
        )
    )
    assert llm_calls == 1
    assert len(input_calls) == 2
    assert gs.main_ledger.records["alice"] == 90.0
    assert gs.main_ledger.records["bob"] == -90.0


def test_on_message_edge_cases_same_user_reply_deleted_ref_bot_dm_and_notify_error(
    monkeypatch,
):
    import main as main_mod

    repo = _make_repo()
    manager = GuildRuntimeManager(repo)
    main_pay_ch = FakeChannel(MAIN_PAY_CH, "payments")
    guild = SimpleNamespace(id=GUILD_ID)

    bot = main_mod.create_bot(runtime_manager=manager, firebase_mgr=repo)
    bot._connection.user = SimpleNamespace(id=BOT_USER_ID, name="paymentbot", bot=True)

    captured: list[dict[str, Any]] = []

    async def spy_nl(bot_arg, ctx_arg, runtime_arg=None, **kwargs):
        captured.append({"ctx": ctx_arg, **kwargs})

    monkeypatch.setattr(main_mod, "natural_language_payment", spy_nl)

    async def _run():
        # 1) Bot author ignored silently
        bot_msg = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}> bob owes me 50",
            author=FakeAuthor(BOT_USER_ID, "other_bot", bot=True),
            channel=main_pay_ch,
            guild=guild,
            msg_id=888001,
        )
        await _dispatch_on_message(bot, bot_msg)
        assert captured == []
        assert bot_msg.replies == []

        # 2) DM mention ignored silently
        dm_msg = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}> bob owes me 50",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=FakeChannel(99998, "dm"),
            guild=None,
            msg_id=888002,
        )
        await _dispatch_on_message(bot, dm_msg)
        assert captured == []
        assert dm_msg.replies == []

        # 3) Same-user reply preserves caller username as referenced_speaker
        own_text_msg = FakeDiscordMessage(
            content="I paid 250 for sushi",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=888003,
        )
        own_reply = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}> in japan group",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=888004,
            reference=SimpleNamespace(message_id=888003, resolved=own_text_msg),
        )
        await _dispatch_on_message(bot, own_reply)
        assert len(captured) == 1
        assert captured[0]["referenced_text"] == "I paid 250 for sushi"
        assert captured[0]["referenced_speaker"] == "alice"
        assert captured[0]["text"] == "in japan group"
        assert captured[0]["audio_speaker"] is None

        # 4) Deleted referenced message (NotFound) + bare @bot -> quick-web /pay link without crash
        from payment import payment_logic

        session_store, _ = _make_in_memory_session_store()
        monkeypatch.setattr(payment_logic, "APP_PUBLIC_URL", "https://pay.example.com")
        monkeypatch.setattr(payment_logic, "get_default_store", lambda: session_store)
        bare_deleted_ref = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}>",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=888005,
            reference=SimpleNamespace(message_id=999999, resolved=None),
        )
        await _dispatch_on_message(bot, bare_deleted_ref)
        assert len(captured) == 1
        assert len(bare_deleted_ref.replies) == 1
        assert "https://pay.example.com/pay/" in str(bare_deleted_ref.replies[0]["content"])

        # 5) Unexpected error inside natural_language_payment calls notify_error cleanly
        monkeypatch.setattr(main_mod, "BOT_OWNER_ID", 777666)
        dm_errors: list[str] = []

        async def fake_fetch_user(uid: int):
            class _Owner:
                async def send(self, text: str):
                    dm_errors.append(text)

            return _Owner()

        monkeypatch.setattr(bot, "fetch_user", fake_fetch_user)

        async def exploding_nl(*args, **kwargs):
            raise RuntimeError("unexpected boom")

        monkeypatch.setattr(main_mod, "natural_language_payment", exploding_nl)
        boom_msg = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}> bob owes me 50",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=888006,
        )
        await _dispatch_on_message(bot, boom_msg)
        assert any("<@777666>" in str(s["content"]) for s in main_pay_ch.sent)
        assert any("mention/voice" in err and "unexpected boom" in err for err in dm_errors)

    asyncio.run(_run())


def test_nl_batch_confirm_undo_and_pm_audio_and_ui_mid_preview_pause():
    # 1) Multi-payment batch confirm + Undo reverses both payments atomically
    repo = _make_repo()
    mgr = GuildRuntimeManager(repo)
    gs = mgr.get_guild(GUILD_ID)
    pay_ch = FakeChannel(MAIN_PAY_CH, "payments")
    log_ch = FakeChannel(MAIN_LOG_CH, "pay-log")
    bot = FakeBotStub({MAIN_PAY_CH: pay_ch, MAIN_LOG_CH: log_ch})

    async def batch_parser(**kwargs: Any) -> PaymentParseResult:
        return _make_parse_result(
            [
                ParsedPaymentEntry(
                    ppl_to_pay=["bob"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=40.0,
                    currency="HKD",
                    reason="coffee",
                ),
                ParsedPaymentEntry(
                    ppl_to_pay=["tom"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=90.0,
                    currency="HKD",
                    reason="dinner",
                ),
            ]
        )

    batch_calls: list[dict[str, Any]] = []
    undo_views: list[Any] = []
    balances_before_undo: dict[str, float] = {}

    def undo_factory(owner_id: int, show_edit_btn: bool, response_content: str, *, title: str = ""):
        class _BatchUndoView:
            def __init__(self) -> None:
                self.owner_id = owner_id
                self.show_edit_btn = show_edit_btn
                self.embed_text = discord.Embed(title=title, description=response_content)
                self.message: Any = None
                self.undo = False
                self.edit = False
                self.undo_user = "alice"
                self.cancelled_at = datetime(2026, 12, 30, 8, 20, tzinfo=timezone.utc)

            async def wait(self) -> bool:
                balances_before_undo.update(gs.main_ledger.records)
                self.undo = True
                return False

        v = _BatchUndoView()
        undo_views.append(v)
        return v

    pipe = PaymentPipeline(
        gs.main_ledger,
        repo,
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
        confirm_batch_view_cls=_make_scripted_confirm_batch_view(
            calls_log=batch_calls, mode="confirm"
        ),
        undo_view_cls=undo_factory,
    )
    ctx_batch = FakeContext(
        content=f"<@{BOT_USER_ID}> bob owes me 40 and tom owes me 90",
        author=FakeAuthor(ALICE_ID, "alice_dc"),
        channel=pay_ch,
        guild=SimpleNamespace(id=GUILD_ID),
        msg_id=889001,
    )
    asyncio.run(
        pipe.run_nl_payment(
            bot,
            ctx_batch,
            text="bob owes me 40 and tom owes me 90",
            guild_state=gs,
            runtime_manager=mgr,
            llm_parser=batch_parser,
        )
    )
    assert len(batch_calls) == 1
    assert undo_views[0].show_edit_btn is False
    assert balances_before_undo == {"alice": 130.0, "bob": -40.0, "tom": -90.0}
    assert gs.main_ledger.records == {"alice": 0.0, "bob": 0.0, "tom": 0.0}

    # 2) !pm + audio with 0 payments handled cleanly without extra reply
    async def empty_audio_parser(**kwargs: Any) -> PaymentParseResult:
        return _make_parse_result([], transcript="testing mic")

    ctx_empty_audio = FakeContext(
        content="!pm",
        author=FakeAuthor(ALICE_ID, "alice_dc"),
        channel=pay_ch,
        guild=SimpleNamespace(id=GUILD_ID),
        msg_id=889002,
        attachments=[_make_audio_attachment()],
    )
    asyncio.run(
        pipe.run_pm_command(
            bot,
            ctx_empty_audio,
            guild_state=gs,
            runtime_manager=mgr,
            llm_source_factory=lambda ledger, **kw: LLMSource(
                ledger, http_client_factory=lambda **_: FakeAsyncClient(), **kw
            ),
            llm_parser=empty_audio_parser,
        )
    )
    assert len(ctx_empty_audio.replies) == 1
    assert any(
        "Couldn't find a payment" in str(e["content"])
        for e in ctx_empty_audio.replies[0]["message"].edits
    )

    # 3) !pm + audio paused mid-preview refuses mutation
    audio_input_calls: list[dict[str, Any]] = []
    pipe_audio_pause = PaymentPipeline(
        gs.main_ledger,
        repo,
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
        input_view_cls=_make_scripted_input_view(
            calls_log=audio_input_calls,
            actions=[
                {
                    "mode": "confirm",
                    "on_wait": lambda _v: mgr.toggle_active(
                        GUILD_ID, datetime(2026, 12, 30, 8, 25, tzinfo=timezone.utc)
                    ),
                }
            ],
        ),
    )

    async def single_audio_parser(**kwargs: Any) -> PaymentParseResult:
        return _make_parse_result(
            [
                ParsedPaymentEntry(
                    ppl_to_pay=["bob"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=55.0,
                    currency="HKD",
                    reason="noodles",
                )
            ],
            transcript="bob欠我55蚊食麵",
        )

    ctx_audio_pause = FakeContext(
        content="!pm",
        author=FakeAuthor(ALICE_ID, "alice_dc"),
        channel=pay_ch,
        guild=SimpleNamespace(id=GUILD_ID),
        msg_id=889003,
        attachments=[_make_audio_attachment()],
    )
    asyncio.run(
        pipe_audio_pause.run_pm_command(
            bot,
            ctx_audio_pause,
            guild_state=gs,
            runtime_manager=mgr,
            llm_source_factory=lambda ledger, **kw: LLMSource(
                ledger, http_client_factory=lambda **_: FakeAsyncClient(), **kw
            ),
            llm_parser=single_audio_parser,
        )
    )
    assert gs.main_ledger.records == {"alice": 0.0, "bob": 0.0, "tom": 0.0}
    assert any(
        "Bot is currently paused in this server!" in str(r["content"])
        for r in ctx_audio_pause.replies
    )


def test_edit_preserves_command_text_override_for_voice_and_pm_audio():
    def llm_source_factory(ledger: Any, **kwargs: Any) -> LLMSource:
        return LLMSource(
            ledger,
            http_client_factory=lambda **_: FakeAsyncClient(),
            **kwargs,
        )

    # 1) Native Voice Message (content="") -> confirm -> Edit -> Edit again preserves "[voice] ..."
    repo_voice = _make_repo()
    mgr_voice = GuildRuntimeManager(repo_voice)
    gs_voice = mgr_voice.get_guild(GUILD_ID)
    pay_ch = FakeChannel(MAIN_PAY_CH, "payments")
    log_ch = FakeChannel(MAIN_LOG_CH, "pay-log")
    bot = FakeBotStub({MAIN_PAY_CH: pay_ch, MAIN_LOG_CH: log_ch})

    voice_llm_calls = 0

    async def voice_parser(**kwargs: Any) -> PaymentParseResult:
        nonlocal voice_llm_calls
        voice_llm_calls += 1
        return _make_parse_result(
            [
                ParsedPaymentEntry(
                    ppl_to_pay=["bob"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=75.0,
                    currency="HKD",
                    reason="taxi",
                )
            ],
            transcript="bob欠我75蚊搭的士",
        )

    voice_inputs: list[dict[str, Any]] = []
    voice_undos: list[Any] = []
    voice_pipe = PaymentPipeline(
        gs_voice.main_ledger,
        repo_voice,
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
        input_view_cls=_make_scripted_input_view(
            calls_log=voice_inputs,
            actions=[
                {"mode": "confirm"},
                {"mode": "confirm", "amount_text": "95"},
                {"mode": "confirm", "amount_text": "100"},
            ],
        ),
        undo_view_cls=_make_scripted_undo_view(
            views_log=voice_undos,
            actions=["edit", "edit", "none"],
            undo_user="alice",
        ),
    )
    ctx_voice = FakeContext(
        content="",
        author=FakeAuthor(ALICE_ID, "alice_dc"),
        channel=pay_ch,
        guild=SimpleNamespace(id=GUILD_ID),
        msg_id=890001,
        attachments=[_make_audio_attachment()],
    )
    asyncio.run(
        voice_pipe.run_nl_payment(
            bot,
            ctx_voice,
            audio_attachment=ctx_voice.message.attachments[0],
            trigger_kind="voice",
            guild_state=gs_voice,
            runtime_manager=mgr_voice,
            llm_source_factory=llm_source_factory,
            llm_parser=voice_parser,
        )
    )
    assert voice_llm_calls == 1
    assert len(voice_inputs) == 3
    assert gs_voice.main_ledger.records == {"alice": 100.0, "bob": -100.0, "tom": 0.0}
    voice_pay_logs = [log for log in repo_voice.guild_logs if log["type"] == "payment"]
    assert len(voice_pay_logs) == 3
    assert [log["command"] for log in voice_pay_logs] == [
        "[voice] bob欠我75蚊搭的士",
        "[voice] bob欠我75蚊搭的士",
        "[voice] bob欠我75蚊搭的士",
    ]

    # 2) Bare "!pm" + audio -> confirm -> Edit preserves "!pm (audio) ..." (not plain "!pm")
    repo_pm = _make_repo()
    mgr_pm = GuildRuntimeManager(repo_pm)
    gs_pm = mgr_pm.get_guild(GUILD_ID)
    pm_llm_calls = 0

    async def pm_audio_parser(**kwargs: Any) -> PaymentParseResult:
        nonlocal pm_llm_calls
        pm_llm_calls += 1
        return _make_parse_result(
            [
                ParsedPaymentEntry(
                    ppl_to_pay=["bob"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=120.0,
                    currency="HKD",
                    reason="dinner",
                )
            ],
            transcript="bob欠我120蚊食飯",
        )

    pm_inputs: list[dict[str, Any]] = []
    pm_undos: list[Any] = []
    pm_pipe = PaymentPipeline(
        gs_pm.main_ledger,
        repo_pm,
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
        input_view_cls=_make_scripted_input_view(
            calls_log=pm_inputs,
            actions=[
                {"mode": "confirm"},
                {"mode": "confirm", "amount_text": "140"},
            ],
        ),
        undo_view_cls=_make_scripted_undo_view(
            views_log=pm_undos,
            actions=["edit", "none"],
            undo_user="alice",
        ),
    )
    ctx_pm = FakeContext(
        content="!pm",
        author=FakeAuthor(ALICE_ID, "alice_dc"),
        channel=pay_ch,
        guild=SimpleNamespace(id=GUILD_ID),
        msg_id=890002,
        attachments=[_make_audio_attachment()],
    )
    asyncio.run(
        pm_pipe.run_pm_command(
            bot,
            ctx_pm,
            guild_state=gs_pm,
            runtime_manager=mgr_pm,
            llm_source_factory=llm_source_factory,
            llm_parser=pm_audio_parser,
        )
    )
    assert pm_llm_calls == 1
    assert len(pm_inputs) == 2
    assert gs_pm.main_ledger.records == {"alice": 140.0, "bob": -140.0, "tom": 0.0}
    pm_pay_logs = [log for log in repo_pm.guild_logs if log["type"] == "payment"]
    assert len(pm_pay_logs) == 2
    assert [log["command"] for log in pm_pay_logs] == [
        "!pm (audio) bob欠我120蚊食飯",
        "!pm (audio) bob欠我120蚊食飯",
    ]

    # 3) Bare "@bot" reply-to-audio -> confirm -> Edit preserves "@bot (audio) ..."
    repo_reply = _make_repo()
    mgr_reply = GuildRuntimeManager(repo_reply)
    gs_reply = mgr_reply.get_guild(GUILD_ID)
    reply_inputs: list[dict[str, Any]] = []
    reply_undos: list[Any] = []
    reply_pipe = PaymentPipeline(
        gs_reply.main_ledger,
        repo_reply,
        exchange_fn=lambda cur, amt, *, to_cur="HKD": (amt, 1.0),
        input_view_cls=_make_scripted_input_view(
            calls_log=reply_inputs,
            actions=[
                {"mode": "confirm"},
                {"mode": "confirm", "amount_text": "60"},
            ],
        ),
        undo_view_cls=_make_scripted_undo_view(
            views_log=reply_undos,
            actions=["edit", "none"],
            undo_user="alice",
        ),
    )

    async def reply_audio_parser(**kwargs: Any) -> PaymentParseResult:
        return _make_parse_result(
            [
                ParsedPaymentEntry(
                    ppl_to_pay=["bob"],
                    operation="owe",
                    ppl_get_paid="alice",
                    amount=50.0,
                    currency="HKD",
                    reason="coffee",
                )
            ],
            transcript="bob欠我50蚊咖啡",
        )

    ctx_reply = FakeContext(
        content=f"<@{BOT_USER_ID}>",
        author=FakeAuthor(ALICE_ID, "alice_dc"),
        channel=pay_ch,
        guild=SimpleNamespace(id=GUILD_ID),
        msg_id=890003,
    )
    asyncio.run(
        reply_pipe.run_nl_payment(
            bot,
            ctx_reply,
            audio_attachment=_make_audio_attachment(),
            trigger_kind="mention",
            guild_state=gs_reply,
            runtime_manager=mgr_reply,
            llm_source_factory=llm_source_factory,
            llm_parser=reply_audio_parser,
        )
    )
    reply_pay_logs = [log for log in repo_reply.guild_logs if log["type"] == "payment"]
    assert len(reply_pay_logs) == 2
    assert [log["command"] for log in reply_pay_logs] == [
        "@bot (audio) bob欠我50蚊咖啡",
        "@bot (audio) bob欠我50蚊咖啡",
    ]


def test_on_message_bare_mention_returns_instant_pay_link(monkeypatch):
    import re
    import threading

    import constants
    import main as main_mod
    from payment import payment_logic

    repo = _make_repo()
    manager = GuildRuntimeManager(repo)
    main_pay_ch = FakeChannel(MAIN_PAY_CH, "payments")
    japan_pay_ch = FakeChannel(JAPAN_PAY_CH, "japan-pay")
    guild = SimpleNamespace(id=GUILD_ID)

    bot = main_mod.create_bot(runtime_manager=manager, firebase_mgr=repo)
    bot._connection.user = SimpleNamespace(id=BOT_USER_ID, name="paymentbot", bot=True)

    nl_calls: list[dict[str, Any]] = []

    async def forbidden_nl_payment(*args, **kwargs):
        nl_calls.append({"args": args, "kwargs": kwargs})
        raise AssertionError("natural_language_payment must not be called for bare @bot")

    monkeypatch.setattr(main_mod, "natural_language_payment", forbidden_nl_payment)

    # Gate Firestore writes behind an event to prove ctx.reply completes with zero Firestore wait.
    write_gate = threading.Event()
    session_store, backing = _make_in_memory_session_store(block_writes_event=write_gate)
    monkeypatch.setattr(payment_logic, "APP_PUBLIC_URL", "https://pay.example.com/")
    monkeypatch.setattr(payment_logic, "get_default_store", lambda: session_store)

    url_re = re.compile(r"https://pay\.example\.com/pay/([0-9a-f-]+)")

    async def _run():
        # 1) Bare @bot in main payment channel -> instant /pay/{sid} reply, READY quick_web session in cache
        main_msg = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}>",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=891001,
        )
        await _dispatch_on_message(bot, main_msg)

        assert nl_calls == []
        assert len(main_msg.replies) == 1
        main_reply = str(main_msg.replies[0]["content"])
        match = url_re.search(main_reply)
        assert match is not None, f"Expected /pay/<sid> URL in reply: {main_reply}"
        main_sid = match.group(1)
        assert main_reply == (
            f"💳 Payment form ready! Open this link to enter:\n"
            f"https://pay.example.com/pay/{main_sid}\n"
            f"-# This link expires in 2 hours."
        )
        # Replied before Firestore write was unblocked
        assert main_sid not in backing.docs

        cached_main = session_store.get_cached_session(main_sid)
        assert cached_main is not None
        assert cached_main["status"] == "READY"
        assert cached_main["mode"] == "quick_web"
        assert cached_main["defaultLedgerId"] == "main"
        assert cached_main["defaultPayer"] == "alice"
        assert cached_main["guildId"] == str(GUILD_ID)
        assert cached_main["imageUrl"] is None
        assert sorted(cached_main["users"]) == ["alice", "bob", "tom"]

        # 2) Bare @bot in linked group channel ("japan") -> defaultLedgerId == "grp-japan", group note in reply
        japan_msg = FakeDiscordMessage(
            content=f"  <@!{BOT_USER_ID}>  ",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=japan_pay_ch,
            guild=guild,
            msg_id=891002,
        )
        await _dispatch_on_message(bot, japan_msg)

        assert nl_calls == []
        assert len(japan_msg.replies) == 1
        japan_reply = str(japan_msg.replies[0]["content"])
        jmatch = url_re.search(japan_reply)
        assert jmatch is not None, f"Expected /pay/<sid> URL in reply: {japan_reply}"
        japan_sid = jmatch.group(1)
        assert japan_reply == (
            f"💳 Payment form ready (Group: **japan** · JPY)! Open this link to enter:\n"
            f"https://pay.example.com/pay/{japan_sid}\n"
            f"-# This link expires in 2 hours."
        )
        cached_japan = session_store.get_cached_session(japan_sid)
        assert cached_japan is not None
        assert cached_japan["status"] == "READY"
        assert cached_japan["mode"] == "quick_web"
        assert cached_japan["defaultLedgerId"] == "grp-japan"
        assert cached_japan["defaultPayer"] == "alice"
        assert sorted(cached_japan["users"]) == ["alice", "bob"]

        # Release background Firestore flush gate and let tasks drain cleanly
        write_gate.set()
        import session_service

        loop = asyncio.get_running_loop()
        pending = [
            t
            for t in list(session_service._background_tasks)
            if t.get_loop() is loop and not t.done()
        ]
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending), timeout=2.0)
        assert main_sid in backing.docs
        assert japan_sid in backing.docs

        # 3) Bare @bot when APP_PUBLIC_URL is empty -> config error, creates no session
        cache_before_empty_url = len(session_store._cache)
        monkeypatch.setattr(payment_logic, "APP_PUBLIC_URL", "")
        no_url_msg = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}>",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=891003,
        )
        await _dispatch_on_message(bot, no_url_msg)
        assert len(no_url_msg.replies) == 1
        assert "APP_PUBLIC_URL is not set." in str(no_url_msg.replies[0]["content"])
        assert len(session_store._cache) == cache_before_empty_url

        # 4) Bare @bot when ledger has no registered users -> no-users notice, creates no session
        monkeypatch.setattr(payment_logic, "APP_PUBLIC_URL", "https://pay.example.com")
        empty_repo = InMemoryGuildRepo(
            {
                str(GUILD_ID): {
                    "config": {"active": True, "setupComplete": True},
                    "users": {},
                    "ledgers": {
                        "main": {
                            "name": "server",
                            "isMain": True,
                            "baseCurrency": "HKD",
                            "paymentChannelId": MAIN_PAY_CH,
                            "logChannelId": MAIN_LOG_CH,
                            "balances": {},
                        }
                    },
                }
            }
        )
        empty_mgr = GuildRuntimeManager(empty_repo)
        empty_bot = main_mod.create_bot(runtime_manager=empty_mgr, firebase_mgr=empty_repo)
        empty_bot._connection.user = SimpleNamespace(id=BOT_USER_ID, name="paymentbot", bot=True)
        cache_before_empty_users = len(session_store._cache)
        empty_users_msg = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}>",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=891004,
        )
        await _dispatch_on_message(empty_bot, empty_users_msg)
        assert len(empty_users_msg.replies) == 1
        assert "No registered users" in str(empty_users_msg.replies[0]["content"])
        assert len(session_store._cache) == cache_before_empty_users

        # 5) Unexpected error in start_quick_web_flow is caught and forwarded to notify_error
        async def boom_quick_web(*args, **kwargs):
            raise RuntimeError("quick web boom")

        monkeypatch.setattr(main_mod, "start_quick_web_flow", boom_quick_web)
        boom_bot = main_mod.create_bot(runtime_manager=manager, firebase_mgr=repo)
        boom_bot._connection.user = SimpleNamespace(id=BOT_USER_ID, name="paymentbot", bot=True)
        monkeypatch.setattr(main_mod, "BOT_OWNER_ID", None)

        async def fake_app_info():
            return SimpleNamespace(owner=None)

        boom_bot.application_info = fake_app_info
        boom_ch = FakeChannel(MAIN_PAY_CH, "payments")
        boom_msg = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}>",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=boom_ch,
            guild=guild,
            msg_id=891005,
        )
        await _dispatch_on_message(boom_bot, boom_msg)
        assert len(boom_ch.sent) == 1
        assert "unexpected error" in str(boom_ch.sent[0]["content"]).lower()

    asyncio.run(_run())

    # Verify !info Payment section documents bare @bot and @bot + image while staying < 4096 chars
    payment_help = dict(constants.BOT_INFO_SECTIONS)["Payment"]
    assert "`@bot`" in payment_help
    assert "image" in payment_help.lower()
    assert len(constants.build_help_embed_text()) < 4096


def test_on_message_mention_with_image_routes_to_receipt_flow(monkeypatch):
    import re

    import main as main_mod
    from payment import payment_logic

    repo = _make_repo()
    manager = GuildRuntimeManager(repo)
    main_pay_ch = FakeChannel(MAIN_PAY_CH, "payments")
    japan_pay_ch = FakeChannel(JAPAN_PAY_CH, "japan-pay")
    guild = SimpleNamespace(id=GUILD_ID)

    bot = main_mod.create_bot(runtime_manager=manager, firebase_mgr=repo)
    bot._connection.user = SimpleNamespace(id=BOT_USER_ID, name="paymentbot", bot=True)

    nl_calls: list[dict[str, Any]] = []

    async def spy_nl_payment(*args, **kwargs):
        nl_calls.append({"args": args, "kwargs": kwargs})

    monkeypatch.setattr(main_mod, "natural_language_payment", spy_nl_payment)

    session_store, _ = _make_in_memory_session_store()
    process_calls: list[dict[str, Any]] = []

    async def fake_process_receipt_session(*args, **kwargs):
        process_calls.append({"args": args, "kwargs": kwargs})

    monkeypatch.setattr(payment_logic, "APP_PUBLIC_URL", "https://pay.example.com")
    monkeypatch.setattr(payment_logic, "get_default_store", lambda: session_store)
    monkeypatch.setattr(
        payment_logic, "process_receipt_session", fake_process_receipt_session
    )

    session_url_re = re.compile(r"https://pay\.example\.com/session/([0-9a-f-]+)")

    async def _run():
        # 1) @bot + direct image attachment (no text/audio/reply) -> routes to start_receipt_image_flow (/session/{sid}), 0 NL LLM calls
        img_att = _make_image_attachment(
            filename="dinner.jpg",
            content_type="image/jpeg",
            url="https://cdn.discordapp.com/attachments/1/2/dinner.jpg",
        )
        img_msg = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}>",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=892001,
            attachments=[img_att],
        )
        await _dispatch_on_message(bot, img_msg)
        await asyncio.sleep(0)

        assert nl_calls == []
        assert len(img_msg.replies) == 1
        img_reply = str(img_msg.replies[0]["content"])
        m = session_url_re.search(img_reply)
        assert m is not None, f"Expected /session/<sid> URL in reply: {img_reply}"
        sid = m.group(1)
        assert len(process_calls) == 1
        assert process_calls[0]["kwargs"]["session_id"] == sid
        assert process_calls[0]["kwargs"]["image_url"] == img_att.url
        assert process_calls[0]["kwargs"]["title_hint"] == ""
        assert process_calls[0]["kwargs"]["fallback_currency"] == "HKD"

        # 2) @bot + image in linked group channel ("japan") -> picks grp-japan and JPY
        japan_img_msg = FakeDiscordMessage(
            content=f"<@!{BOT_USER_ID}>",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=japan_pay_ch,
            guild=guild,
            msg_id=892002,
            attachments=[img_att],
        )
        await _dispatch_on_message(bot, japan_img_msg)
        await asyncio.sleep(0)

        assert nl_calls == []
        assert len(japan_img_msg.replies) == 1
        japan_img_reply = str(japan_img_msg.replies[0]["content"])
        assert session_url_re.search(japan_img_reply) is not None
        assert "(Group: **japan** · JPY)" in japan_img_reply
        assert len(process_calls) == 2
        assert process_calls[1]["kwargs"]["fallback_currency"] == "JPY"

        # 3) @bot <text> + reply-to-message still routes to natural_language_payment unchanged
        orig_msg = FakeDiscordMessage(
            content="I paid 100 for lunch",
            author=FakeAuthor(BOB_ID, "bob_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=892010,
        )
        reply_text_msg = FakeDiscordMessage(
            content=f"<@{BOT_USER_ID}> split equally",
            author=FakeAuthor(ALICE_ID, "alice_dc"),
            channel=main_pay_ch,
            guild=guild,
            msg_id=892011,
            attachments=[img_att],
            reference=SimpleNamespace(message_id=892010, resolved=orig_msg),
        )
        await _dispatch_on_message(bot, reply_text_msg)
        assert len(nl_calls) == 1
        assert nl_calls[0]["kwargs"]["text"] == "split equally"
        assert nl_calls[0]["kwargs"]["referenced_text"] == "I paid 100 for lunch"
        assert nl_calls[0]["kwargs"]["trigger_kind"] == "mention"
        assert len(process_calls) == 2

    asyncio.run(_run())

