import ast
import asyncio
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from payment.guild_runtime import GuildRuntimeManager
from payment.pipeline import PaymentPipeline

TEST_GUILD_ID = 111222333444
TEST_MAIN_PAY_CH = 1001
TEST_MAIN_LOG_CH = 1002
TEST_GROUP_PAY_CH = 2001
TEST_GROUP_LOG_CH = 2002

TEST_USER_IDS = {
    "jaga": "500000000000000001",
    "larry": "500000000000000002",
    "741": "500000000000000003",
    "tom": "500000000000000004",
}


class FakeGuildRepo:
    """In-memory repository implementing the GuildRuntimeManager + log_store contract."""

    def __init__(self, guilds: dict[str, dict] | None = None):
        self.guilds: dict[str, dict] = dict(guilds or {})
        self.guild_logs: list[dict] = []
        self.log_updates: list[tuple] = []
        self.balance_updates: list[tuple] = []
        self.created_users: list[tuple] = []
        self.deleted_users: list[tuple] = []
        self.link_updates: list[tuple] = []

    def load_guild(self, guild_id: str) -> dict | None:
        return self.guilds.get(str(guild_id))

    def get_guild_ledger(self, guild_id: str, ledger_id: str) -> dict | None:
        guild = self.guilds.get(str(guild_id))
        if not guild:
            return None
        return (guild.get("ledgers") or {}).get(ledger_id)

    def create_guild_user_batch(self, guild_id, username, discord_id, timestamp):
        self.created_users.append((str(guild_id), username, discord_id))
        g = self.guilds[str(guild_id)]
        g["users"][username] = {"discordId": discord_id}
        g["ledgers"]["main"]["balances"][username] = 0.0

    def delete_guild_user_batch(self, guild_id, username, group_ids, timestamp):
        self.deleted_users.append((str(guild_id), username, list(group_ids)))
        g = self.guilds[str(guild_id)]
        g["users"].pop(username, None)
        g["ledgers"]["main"]["balances"].pop(username, None)
        for lid in group_ids:
            if lid in g["ledgers"]:
                g["ledgers"][lid]["balances"].pop(username, None)

    def update_guild_user_link(self, guild_id, username, discord_id, timestamp):
        self.link_updates.append((str(guild_id), username, discord_id))
        self.guilds[str(guild_id)]["users"][username]["discordId"] = discord_id

    def update_ledger_balances(self, guild_id, ledger_id, balances, timestamp):
        self.balance_updates.append((str(guild_id), ledger_id, dict(balances)))
        g = self.guilds.get(str(guild_id))
        if g and ledger_id in g.get("ledgers", {}):
            g["ledgers"][ledger_id]["balances"].update(balances)

    def write_guild_log(
        self,
        guild_id,
        log_type,
        channel,
        channel_id,
        entered_by,
        cmd,
        timestamp,
        *,
        ledger_id="main",
        ledger_name="server",
        **kwargs,
    ):
        ref = f"guild-log-ref-{len(self.guild_logs) + 1}"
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

    def update_log(self, doc_ref, **kwargs):
        self.log_updates.append((doc_ref, dict(kwargs)))


def _make_default_repo() -> FakeGuildRepo:
    return FakeGuildRepo(
        {
            str(TEST_GUILD_ID): {
                "config": {"active": True, "setupComplete": True},
                "users": {
                    "jaga": {"discordId": TEST_USER_IDS["jaga"]},
                    "larry": {"discordId": TEST_USER_IDS["larry"]},
                    "741": {"discordId": TEST_USER_IDS["741"]},
                },
                "ledgers": {
                    "main": {
                        "name": "server",
                        "isMain": True,
                        "baseCurrency": "HKD",
                        "paymentChannelId": TEST_MAIN_PAY_CH,
                        "logChannelId": TEST_MAIN_LOG_CH,
                        "balances": {"jaga": 0.0, "larry": 0.0, "741": 0.0},
                    },
                    "grp-japan-uuid": {
                        "name": "japan",
                        "isMain": False,
                        "baseCurrency": "JPY",
                        "paymentChannelId": TEST_GROUP_PAY_CH,
                        "logChannelId": TEST_GROUP_LOG_CH,
                        "balances": {"jaga": 0.0, "larry": 0.0},
                    },
                },
            }
        }
    )


@pytest.fixture
def payment_runtime():
    """Import payment_logic and main and wire an isolated GuildRuntimeManager."""
    import main as main_mod
    from payment import payment_logic

    repo = _make_default_repo()
    manager = GuildRuntimeManager(repo)
    try:
        manager.start_worker()
        payment_logic.set_runtime_manager(manager)
        guild_state = manager.get_guild(TEST_GUILD_ID)
        yield SimpleNamespace(
            payment_logic=payment_logic,
            main=main_mod,
            repo=repo,
            manager=manager,
            guild_state=guild_state,
            main_ledger=guild_state.main_ledger,
            japan_ledger=guild_state.groups["grp-japan-uuid"],
        )
    finally:
        manager.stop_worker(timeout=2.0)
        payment_logic.set_runtime_manager(None)


class FakeReplyMessage:
    def __init__(self, content=None):
        self.content = content
        self.edits: list[dict] = []
        self.replies: list[str] = []

    async def edit(self, content=None, *, view=None, embed=None):
        self.edits.append({"content": content, "view": view, "embed": embed})
        return self

    async def reply(self, content=None, **kwargs):
        self.replies.append(content)
        return FakeReplyMessage(content)


class FakeContext:
    def __init__(
        self,
        *,
        content: str,
        attachments: list | None = None,
        author_id: int | None = None,
        author_name: str = "jaga_user",
        channel_id: int = TEST_MAIN_PAY_CH,
        guild_id: int = TEST_GUILD_ID,
        message_id: int = 999888777,
    ):
        resolved_author_id = (
            author_id if author_id is not None else int(TEST_USER_IDS["jaga"])
        )
        self.author = SimpleNamespace(id=resolved_author_id, name=author_name)
        self.channel = SimpleNamespace(id=channel_id, name="payments")
        self.guild = SimpleNamespace(id=guild_id)
        self.message = SimpleNamespace(
            id=message_id,
            content=content,
            attachments=list(attachments or []),
            created_at=datetime(2026, 12, 26, 2, 0, 0, tzinfo=timezone.utc),
        )
        self.replies: list[dict] = []

    async def reply(self, content=None, *, view=None, embed=None):
        reply_msg = FakeReplyMessage(content)
        self.replies.append(
            {"content": content, "view": view, "embed": embed, "message": reply_msg}
        )
        return reply_msg


class FakeLogChannel:
    def __init__(self):
        self.sent: list[str] = []

    async def send(self, content):
        self.sent.append(content)


class FakeBot:
    def __init__(self):
        self.log_channel = FakeLogChannel()
        self.group_log_channel = FakeLogChannel()
        self.loop = SimpleNamespace(create_task=self._create_task)
        self.created_tasks: list[object] = []

    def _create_task(self, coro):
        self.created_tasks.append(coro)
        if asyncio.iscoroutine(coro):
            coro.close()
        return SimpleNamespace(coro=coro)

    def get_channel(self, channel_id: int):
        if channel_id == TEST_MAIN_LOG_CH:
            return self.log_channel
        if channel_id == TEST_GROUP_LOG_CH:
            return self.group_log_channel
        return None


def test_find_first_image_attachment(payment_runtime):
    pl = payment_runtime.payment_logic

    assert pl.IMAGE_EXTENSIONS == frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})

    pdf = SimpleNamespace(
        content_type="application/pdf",
        filename="statement.pdf",
        url="https://cdn.discordapp.com/attachments/1/2/statement.pdf",
    )
    png = SimpleNamespace(
        content_type="image/png",
        filename="receipt.bin",
        url="https://cdn.discordapp.com/attachments/1/2/receipt.bin",
    )
    webp_no_ct = SimpleNamespace(
        content_type=None,
        filename="bill.WEBP",
        url="https://cdn.discordapp.com/attachments/1/2/bill.WEBP",
    )

    assert pl.find_first_image_attachment([pdf, png]) is png
    assert pl.find_first_image_attachment([pdf]) is None
    assert pl.find_first_image_attachment([pdf, webp_no_ct]) is webp_no_ct
    assert pl.find_first_image_attachment([]) is None


def test_bare_pm_with_image_creates_session_passes_scopes_and_fallback_currency(
    payment_runtime, monkeypatch
):
    pl = payment_runtime.payment_logic
    fake_store = SimpleNamespace(name="fake-store")
    fake_bus = SimpleNamespace(name="fake-bus")

    created_calls: list[dict] = []
    process_calls: list[dict] = []
    tracked_tasks: list[object] = []

    async def fake_create_receipt_session(store, event_bus, **kwargs):
        created_calls.append({"store": store, "event_bus": event_bus, **kwargs})
        return {"sessionId": "sess-abc-123"}

    async def fake_process_receipt_session(*args, **kwargs):
        process_calls.append({"args": args, "kwargs": kwargs})

    def fake_track_background_task(coro):
        tracked_tasks.append(coro)
        return asyncio.create_task(coro)

    monkeypatch.setattr(pl, "APP_PUBLIC_URL", "https://pay.example.com/")
    monkeypatch.setattr(pl, "get_default_store", lambda: fake_store)
    monkeypatch.setattr(pl, "default_event_bus", fake_bus)
    monkeypatch.setattr(pl, "create_receipt_session", fake_create_receipt_session)
    monkeypatch.setattr(pl, "process_receipt_session", fake_process_receipt_session)
    monkeypatch.setattr(pl, "track_background_task", fake_track_background_task)

    att = SimpleNamespace(
        content_type="image/jpeg",
        filename="receipt.jpg",
        url="https://cdn.discordapp.com/attachments/1/2/receipt.jpg",
    )
    ctx = FakeContext(content="!pm", attachments=[att], author_name="jaga_discord")
    bot = FakeBot()

    async def run():
        await pl.payment_system(bot, ctx)
        await asyncio.sleep(0)

    asyncio.run(run())

    assert len(created_calls) == 1
    call = created_calls[0]
    assert call["store"] is fake_store
    assert call["event_bus"] is fake_bus
    assert call["title_hint"] == ""
    assert call["default_payer"] == "jaga"
    assert call["image_url"] == att.url
    assert call["users"] == ["jaga", "larry", "741"]
    assert call["guild_id"] == str(TEST_GUILD_ID)
    assert call["default_ledger_id"] == "main"
    assert [s["ledgerId"] for s in call["scopes"]] == ["main", "grp-japan-uuid"]
    assert call["discord_info"] == {
        "userId": TEST_USER_IDS["jaga"],
        "userName": "jaga_discord",
        "channelId": str(TEST_MAIN_PAY_CH),
        "messageId": "999888777",
    }

    assert len(ctx.replies) == 1
    reply_text = ctx.replies[0]["content"]
    assert "https://pay.example.com/session/sess-abc-123" in reply_text
    assert "2 hour" in reply_text.lower()

    assert len(tracked_tasks) == 1
    assert len(process_calls) == 1
    proc_kwargs = process_calls[0]["kwargs"]
    assert proc_kwargs["session_id"] == "sess-abc-123"
    assert proc_kwargs["image_url"] == att.url
    assert proc_kwargs["attachment_content_type"] == "image/jpeg"
    assert proc_kwargs["title_hint"] == ""
    assert proc_kwargs["store"] is fake_store
    assert proc_kwargs["event_bus"] is fake_bus
    assert proc_kwargs["fallback_currency"] == "HKD"


def test_pm_with_group_flag_and_image_prepicks_group_scope_and_currency(
    payment_runtime, monkeypatch
):
    pl = payment_runtime.payment_logic
    fake_store = SimpleNamespace(name="fake-store")
    fake_bus = SimpleNamespace(name="fake-bus")

    created_calls: list[dict] = []
    process_calls: list[dict] = []

    async def fake_create_receipt_session(store, event_bus, **kwargs):
        created_calls.append(kwargs)
        return {"sessionId": "sess-japan-789"}

    async def fake_process_receipt_session(*args, **kwargs):
        process_calls.append(kwargs)

    def fake_track_background_task(coro):
        return asyncio.create_task(coro)

    monkeypatch.setattr(pl, "APP_PUBLIC_URL", "https://pay.example.com")
    monkeypatch.setattr(pl, "get_default_store", lambda: fake_store)
    monkeypatch.setattr(pl, "default_event_bus", fake_bus)
    monkeypatch.setattr(pl, "create_receipt_session", fake_create_receipt_session)
    monkeypatch.setattr(pl, "process_receipt_session", fake_process_receipt_session)
    monkeypatch.setattr(pl, "track_background_task", fake_track_background_task)

    att = SimpleNamespace(
        content_type="image/png",
        filename="ichiran.png",
        url="https://cdn.discordapp.com/attachments/1/2/ichiran.png",
    )
    ctx = FakeContext(content="!pm -g japan Ichiran", attachments=[att])
    bot = FakeBot()

    async def run():
        await pl.payment_system(bot, ctx)
        await asyncio.sleep(0)

    asyncio.run(run())

    assert len(created_calls) == 1
    call = created_calls[0]
    assert call["guild_id"] == str(TEST_GUILD_ID)
    assert call["default_ledger_id"] == "grp-japan-uuid"
    assert call["users"] == ["jaga", "larry"]
    assert call["default_payer"] == "jaga"
    assert call["title_hint"] == "Ichiran"
    assert [s["ledgerId"] for s in call["scopes"]] == ["main", "grp-japan-uuid"]

    assert len(process_calls) == 1
    assert process_calls[0]["fallback_currency"] == "JPY"

    assert len(ctx.replies) == 1
    reply_text = ctx.replies[0]["content"]
    assert "japan" in reply_text.lower()
    assert "https://pay.example.com/session/sess-japan-789" in reply_text


def test_pm_with_unmapped_author_sets_default_payer_none_and_main_scope_only(
    payment_runtime, monkeypatch
):
    pl = payment_runtime.payment_logic
    fake_store = SimpleNamespace()
    fake_bus = SimpleNamespace()
    created_calls: list[dict] = []

    async def fake_create_receipt_session(store, event_bus, **kwargs):
        created_calls.append(kwargs)
        return {"sessionId": "sess-unmapped"}

    async def fake_process_receipt_session(*args, **kwargs):
        return None

    def fake_track_background_task(coro):
        if asyncio.iscoroutine(coro):
            coro.close()
        return SimpleNamespace()

    monkeypatch.setattr(pl, "APP_PUBLIC_URL", "https://pay.example.com")
    monkeypatch.setattr(pl, "get_default_store", lambda: fake_store)
    monkeypatch.setattr(pl, "default_event_bus", fake_bus)
    monkeypatch.setattr(pl, "create_receipt_session", fake_create_receipt_session)
    monkeypatch.setattr(pl, "process_receipt_session", fake_process_receipt_session)
    monkeypatch.setattr(pl, "track_background_task", fake_track_background_task)

    att = SimpleNamespace(
        content_type="image/png",
        filename="receipt.png",
        url="https://cdn.discordapp.com/attachments/1/2/receipt.png",
    )
    # tom is NOT registered in this guild
    ctx = FakeContext(
        content="!pm",
        attachments=[att],
        author_id=int(TEST_USER_IDS["tom"]),
        author_name="tom_discord",
    )
    asyncio.run(pl.payment_system(FakeBot(), ctx))

    assert len(created_calls) == 1
    assert created_calls[0]["default_payer"] is None
    assert [s["ledgerId"] for s in created_calls[0]["scopes"]] == ["main"]


def test_pm_with_title_hint_and_image_passes_title_hint(
    payment_runtime, monkeypatch
):
    pl = payment_runtime.payment_logic
    fake_store = SimpleNamespace()
    fake_bus = SimpleNamespace()
    created_calls: list[dict] = []

    async def fake_create_receipt_session(store, event_bus, **kwargs):
        created_calls.append(kwargs)
        return {"sessionId": "sess-hint-456"}

    async def fake_process_receipt_session(*args, **kwargs):
        return None

    def fake_track_background_task(coro):
        if asyncio.iscoroutine(coro):
            coro.close()
        return SimpleNamespace()

    monkeypatch.setattr(pl, "APP_PUBLIC_URL", "https://pay.example.com")
    monkeypatch.setattr(pl, "get_default_store", lambda: fake_store)
    monkeypatch.setattr(pl, "default_event_bus", fake_bus)
    monkeypatch.setattr(pl, "create_receipt_session", fake_create_receipt_session)
    monkeypatch.setattr(pl, "process_receipt_session", fake_process_receipt_session)
    monkeypatch.setattr(pl, "track_background_task", fake_track_background_task)

    att = SimpleNamespace(
        content_type="image/png",
        filename="ramen.png",
        url="https://cdn.discordapp.com/attachments/1/2/ramen.png",
    )
    ctx = FakeContext(content="!pm dinner ichiran", attachments=[att])

    asyncio.run(pl.payment_system(FakeBot(), ctx))

    assert len(created_calls) == 1
    assert created_calls[0]["title_hint"] == "dinner ichiran"
    assert "https://pay.example.com/session/sess-hint-456" in ctx.replies[0]["content"]


def test_pm_with_image_when_app_public_url_empty_replies_error_and_creates_no_session(
    payment_runtime, monkeypatch
):
    pl = payment_runtime.payment_logic
    created_calls: list[dict] = []
    tracked_calls: list[object] = []

    async def fake_create_receipt_session(*args, **kwargs):
        created_calls.append(kwargs)
        return {"sessionId": "should-not-happen"}

    def fake_track_background_task(coro):
        tracked_calls.append(coro)
        if asyncio.iscoroutine(coro):
            coro.close()
        return SimpleNamespace()

    monkeypatch.setattr(pl, "APP_PUBLIC_URL", "")
    monkeypatch.setattr(pl, "create_receipt_session", fake_create_receipt_session)
    monkeypatch.setattr(pl, "track_background_task", fake_track_background_task)

    att = SimpleNamespace(
        content_type="image/png",
        filename="receipt.png",
        url="https://cdn.discordapp.com/attachments/1/2/receipt.png",
    )
    ctx = FakeContext(content="!pm", attachments=[att])

    asyncio.run(pl.payment_system(FakeBot(), ctx))

    assert created_calls == []
    assert tracked_calls == []
    assert len(ctx.replies) == 1
    assert "APP_PUBLIC_URL" in ctx.replies[0]["content"]


def test_full_inline_pm_with_image_continues_normal_text_path(
    payment_runtime, monkeypatch
):
    pl = payment_runtime.payment_logic
    image_flow_calls: list[tuple] = []

    async def fake_start_receipt_image_flow(message, attachment, title_hint, **kwargs):
        image_flow_calls.append((message, attachment, title_hint, kwargs))

    class ImmediateUndoView:
        def __init__(self, author_id, show_edit_btn, response_content, *, title=None):
            self.author_id = author_id
            self.show_edit_btn = show_edit_btn
            self.response_content = response_content
            self.embed_text = SimpleNamespace(title=title or "Payment Updated")
            self.undo = False
            self.edit = False
            self.message = None

        async def wait(self):
            return None

    class FastPipeline(PaymentPipeline):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("undo_view_cls", ImmediateUndoView)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(pl, "start_receipt_image_flow", fake_start_receipt_image_flow)
    monkeypatch.setattr(pl, "PaymentPipeline", FastPipeline)

    att = SimpleNamespace(
        content_type="image/png",
        filename="receipt.png",
        url="https://cdn.discordapp.com/attachments/1/2/receipt.png",
    )
    ctx = FakeContext(content="!pm larry owe jaga 50 dinner", attachments=[att])
    bot = FakeBot()

    asyncio.run(pl.payment_system(bot, ctx))

    assert image_flow_calls == []
    assert payment_runtime.main_ledger.records["larry"] == -50.0
    assert payment_runtime.main_ledger.records["jaga"] == 50.0
    assert len(bot.log_channel.sent) == 1
    assert "larry owe jaga $50.0 (dinner)" in bot.log_channel.sent[0]
    assert len(payment_runtime.repo.guild_logs) == 1
    assert payment_runtime.repo.guild_logs[0]["ledgerId"] == "main"
    assert payment_runtime.repo.guild_logs[0]["source_message_id"] == 999888777


def test_start_background_tasks_idempotent_on_reconnect(
    payment_runtime, monkeypatch
):
    main_mod = payment_runtime.main
    fake_store = SimpleNamespace(name="store-instance")

    ping_calls = 0
    fastapi_calls: list[object] = []
    cleanup_calls: list[object] = []

    async def fake_ping_bot():
        nonlocal ping_calls
        ping_calls += 1

    async def fake_start_fastapi(bot=None, **kwargs):
        fastapi_calls.append((bot, kwargs))

    async def fake_session_cleanup_loop(store):
        cleanup_calls.append(store)

    monkeypatch.setattr(main_mod, "ping_bot", fake_ping_bot)
    monkeypatch.setattr(main_mod, "start_fastapi", fake_start_fastapi)
    monkeypatch.setattr(main_mod, "session_cleanup_loop", fake_session_cleanup_loop)
    monkeypatch.setattr(main_mod, "get_default_store", lambda: fake_store)

    bot = FakeBot()
    scheduled_names: list[str] = []

    def record_task(coro):
        scheduled_names.append(coro.__name__)
        coro.close()
        return SimpleNamespace(name=coro.__name__)

    bot.loop = SimpleNamespace(create_task=record_task)

    async def run():
        await main_mod.start_background_tasks(bot)
        await main_mod.start_background_tasks(bot)

    asyncio.run(run())

    assert getattr(bot, "_background_tasks_started", False) is True
    assert scheduled_names == [
        "fake_ping_bot",
        "fake_start_fastapi",
        "fake_session_cleanup_loop",
    ]

    bot2 = FakeBot()
    coros: list = []
    bot2.loop = SimpleNamespace(create_task=lambda coro: coros.append(coro) or coro)

    async def run_and_execute():
        await main_mod.start_background_tasks(bot2)
        await main_mod.start_background_tasks(bot2)
        for coro in coros:
            await coro

    asyncio.run(run_and_execute())

    assert ping_calls == 1
    assert fastapi_calls == [(bot2, {})]
    assert cleanup_calls == [fake_store]


def test_start_background_tasks_forwards_runtime_manager_to_fastapi(
    payment_runtime, monkeypatch
):
    main_mod = payment_runtime.main
    fake_store = SimpleNamespace(name="store-instance")
    fastapi_calls: list[dict] = []

    async def fake_ping_bot():
        return None

    async def fake_start_fastapi(bot=None, *, runtime_manager=None):
        fastapi_calls.append({"bot": bot, "runtime_manager": runtime_manager})

    async def fake_session_cleanup_loop(store):
        return None

    monkeypatch.setattr(main_mod, "ping_bot", fake_ping_bot)
    monkeypatch.setattr(main_mod, "start_fastapi", fake_start_fastapi)
    monkeypatch.setattr(main_mod, "session_cleanup_loop", fake_session_cleanup_loop)
    monkeypatch.setattr(main_mod, "get_default_store", lambda: fake_store)

    bot = FakeBot()
    coros: list = []
    bot.loop = SimpleNamespace(create_task=lambda coro: coros.append(coro) or coro)

    async def run():
        await main_mod.start_background_tasks(
            bot,
            runtime_manager=payment_runtime.manager,
        )
        for coro in coros:
            await coro

    asyncio.run(run())

    assert fastapi_calls == [
        {
            "bot": bot,
            "runtime_manager": payment_runtime.manager,
        }
    ]


def test_exchange_currency_passes_timeout_to_requests_get(
    payment_runtime, monkeypatch
):
    import payment.currency as currency_mod

    pl = payment_runtime.payment_logic
    captured = {}

    class FakeResp:
        def json(self):
            return {"rates": {"HKD": 7.8, "JPY": 156.0}}

    def fake_get(url, *, headers=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["timeout"] = timeout
        return FakeResp()

    monkeypatch.setattr(currency_mod.requests, "get", fake_get)
    converted, rate = pl.exchange_currency("JPY", 100.0)
    assert captured["timeout"] == 15
    assert rate == 0.05
    assert converted == pytest.approx(5.0)


def test_runtime_manager_getter_raises_when_unset():
    from payment import payment_logic

    payment_logic.set_runtime_manager(None)
    with pytest.raises(RuntimeError):
        payment_logic.get_runtime_manager()


def test_payment_logic_does_not_import_amt_parser_or_is_valid_amount():
    logic_path = (
        Path(__file__).resolve().parent.parent / "src" / "payment" / "payment_logic.py"
    )
    tree = ast.parse(logic_path.read_text(encoding="utf-8"))
    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imported_names.add(alias.name)
    assert "amt_parser" not in imported_names
    assert "is_valid_amount" not in imported_names


def test_clean_import_without_legacy_env_vars_and_without_user_mapping(tmp_path):
    """Review Focus #5: clean subprocess import with env vars unset and USER_MAPPING deleted."""
    env = dict(os.environ)
    for var in ("PAYMENT_CHANNEL_ID", "LOG_CHANNEL_ID", "BOT_OWNER_ID"):
        env.pop(var, None)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    script = (
        "import threading, firebase_admin\n"
        "before = threading.active_count()\n"
        "import constants, payment.payment_logic, main\n"
        "after = threading.active_count()\n"
        "assert not hasattr(constants, 'USER_MAPPING'), 'USER_MAPPING must be deleted from constants'\n"
        "assert after == before, f'Expected {before} threads, got {after}'\n"
        "assert not firebase_admin._apps, 'firebase_admin initialized at import time'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / "discord-payment-bot-firebase-adminsdk.json").exists()
    assert list(tmp_path.iterdir()) == []


def test_create_and_delete_user_only_log_to_discord_on_success(payment_runtime):
    pl = payment_runtime.payment_logic
    mgr = payment_runtime.manager
    bot = FakeBot()

    async def run():
        # Duplicate user fails -> no Discord log
        dup_resp = await pl.create_user(bot, FakeContext(content="!create jaga"), mgr)
        assert "already exists" in dup_resp.lower()
        assert bot.log_channel.sent == []

        # New user succeeds -> sends Discord log
        ok_resp = await pl.create_user(bot, FakeContext(content="!create alice"), mgr)
        assert "alice" in ok_resp.lower()
        assert len(bot.log_channel.sent) == 1
        assert "Created new person: alice" in bot.log_channel.sent[0]

        # Delete missing user fails -> no extra Discord log
        miss_resp = await pl.delete_user(bot, FakeContext(content="!delete nobody"), mgr)
        assert "does not exist" in miss_resp.lower()
        assert len(bot.log_channel.sent) == 1

        # Delete user with debt fails -> no extra Discord log
        payment_runtime.main_ledger.apply_transfer(
            "alice", "jaga", 10.0, datetime(2026, 12, 26, 2, 0, 0, tzinfo=timezone.utc)
        )
        debt_resp = await pl.delete_user(bot, FakeContext(content="!delete alice"), mgr)
        assert "non-zero" in debt_resp.lower()
        assert len(bot.log_channel.sent) == 1

        # Clear debt and delete -> sends Discord log
        payment_runtime.main_ledger.apply_transfer(
            "jaga", "alice", 10.0, datetime(2026, 12, 26, 2, 1, 0, tzinfo=timezone.utc)
        )
        del_resp = await pl.delete_user(bot, FakeContext(content="!delete alice"), mgr)
        assert "deleted" in del_resp.lower()
        assert len(bot.log_channel.sent) == 2
        assert "Deleted person: alice" in bot.log_channel.sent[1]

    asyncio.run(run())


def test_init_payment_runtime_wires_guild_runtime_manager(monkeypatch):
    from payment import payment_logic

    fake_fm = FakeGuildRepo()
    monkeypatch.setattr(payment_logic, "get_firebase_manager", lambda: fake_fm)

    manager = None
    try:
        manager = payment_logic.init_payment_runtime()
        assert isinstance(manager, GuildRuntimeManager)
        assert payment_logic.get_runtime_manager() is manager
        assert manager._firebase_mgr is fake_fm
        assert manager.sync_worker.is_alive is True
    finally:
        if manager is not None:
            manager.stop_worker(timeout=2.0)
        payment_logic.set_runtime_manager(None)
