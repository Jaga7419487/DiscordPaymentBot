import ast
import asyncio
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from constants import LOG_CHANNEL_ID, PAYMENT_CHANNEL_ID, USER_MAPPING
from payment.ledger import PaymentLedger
from payment.pipeline import PaymentPipeline


class FakeLogStore:
    def __init__(self):
        self.writes: list[dict] = []
        self.updates: list[tuple] = []

    def write_log(self, log_type, channel, entered_by, cmd, timestamp, **kwargs):
        ref = f"fake-log-ref-{len(self.writes) + 1}"
        self.writes.append(
            {
                "ref": ref,
                "log_type": log_type,
                "channel": channel,
                "entered_by": entered_by,
                "cmd": cmd,
                "timestamp": timestamp,
                "kwargs": dict(kwargs),
            }
        )
        return ref

    def update_log(self, doc_ref, **kwargs):
        self.updates.append((doc_ref, dict(kwargs)))


@pytest.fixture
def payment_runtime():
    """Import payment_logic and main directly and wire an isolated in-memory runtime."""
    import main as main_mod
    from payment import payment_logic

    ledger = PaymentLedger(initial_records={"jaga": 0.0, "larry": 0.0, "741": 0.0})
    log_store = FakeLogStore()
    pipeline = PaymentPipeline(ledger, log_store)
    payment_logic.set_default_runtime(ledger, pipeline)
    try:
        yield SimpleNamespace(
            payment_logic=payment_logic,
            main=main_mod,
            ledger=ledger,
            pipeline=pipeline,
            log_store=log_store,
        )
    finally:
        payment_logic.set_default_runtime(None, None)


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
        channel_id: int = PAYMENT_CHANNEL_ID,
        message_id: int = 999888777,
    ):
        resolved_author_id = (
            author_id if author_id is not None else int(USER_MAPPING["jaga"])
        )
        self.author = SimpleNamespace(id=resolved_author_id, name=author_name)
        self.channel = SimpleNamespace(id=channel_id)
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
        self.loop = SimpleNamespace(create_task=self._create_task)
        self.created_tasks: list[object] = []

    def _create_task(self, coro):
        self.created_tasks.append(coro)
        if asyncio.iscoroutine(coro):
            coro.close()
        return SimpleNamespace(coro=coro)

    def get_channel(self, channel_id: int):
        if channel_id == LOG_CHANNEL_ID:
            return self.log_channel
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


def test_bare_pm_with_image_creates_session_replies_and_schedules_task(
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
        # Yield once so scheduled background coroutine executes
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
    assert call["discord_info"] == {
        "userId": USER_MAPPING["jaga"],
        "userName": "jaga_discord",
        "channelId": str(PAYMENT_CHANNEL_ID),
        "messageId": "999888777",
    }

    assert len(ctx.replies) == 1
    reply_text = ctx.replies[0]["content"]
    assert "https://pay.example.com/session/sess-abc-123" in reply_text
    assert "2 hour" in reply_text.lower()

    assert len(tracked_tasks) == 1
    assert len(process_calls) == 1
    proc_args = process_calls[0]["args"]
    proc_kwargs = process_calls[0]["kwargs"]
    if proc_args:
        assert proc_args[0] == "sess-abc-123"
        assert proc_args[1] == att.url
        assert proc_args[2] == "image/jpeg"
        assert proc_args[3] == ""
        assert proc_args[4] is fake_store
        assert proc_args[5] is fake_bus
    else:
        assert proc_kwargs["session_id"] == "sess-abc-123"
        assert proc_kwargs["image_url"] == att.url
        assert proc_kwargs["attachment_content_type"] == "image/jpeg"
        assert proc_kwargs["title_hint"] == ""
        assert proc_kwargs["store"] is fake_store
        assert proc_kwargs["event_bus"] is fake_bus


def test_pm_with_unmapped_or_non_member_author_sets_default_payer_none(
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
    # "tom" is in USER_MAPPING but NOT in ledger users (["jaga", "larry", "741"])
    ctx = FakeContext(
        content="!pm",
        attachments=[att],
        author_id=int(USER_MAPPING["tom"]),
        author_name="tom_discord",
    )
    asyncio.run(pl.payment_system(FakeBot(), ctx))

    assert len(created_calls) == 1
    assert created_calls[0]["default_payer"] is None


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

    async def fake_start_receipt_image_flow(message, attachment, title_hint):
        image_flow_calls.append((message, attachment, title_hint))

    class ImmediateUndoView:
        def __init__(self, author_id, show_edit_btn, response_content):
            self.author_id = author_id
            self.show_edit_btn = show_edit_btn
            self.response_content = response_content
            self.embed_text = SimpleNamespace(title="Payment Updated")
            self.undo = False
            self.edit = False
            self.message = None

        async def wait(self):
            return None

    monkeypatch.setattr(pl, "start_receipt_image_flow", fake_start_receipt_image_flow)
    monkeypatch.setattr(payment_runtime.pipeline, "undo_view_cls", ImmediateUndoView)

    att = SimpleNamespace(
        content_type="image/png",
        filename="receipt.png",
        url="https://cdn.discordapp.com/attachments/1/2/receipt.png",
    )
    ctx = FakeContext(content="!pm larry owe jaga 50 dinner", attachments=[att])
    bot = FakeBot()

    asyncio.run(pl.payment_system(bot, ctx))

    assert image_flow_calls == []
    assert payment_runtime.ledger.records["larry"] == -50.0
    assert payment_runtime.ledger.records["jaga"] == 50.0
    assert len(bot.log_channel.sent) == 1
    assert "larry owe jaga $50.0 (dinner)" in bot.log_channel.sent[0]
    assert len(payment_runtime.log_store.writes) == 1
    assert payment_runtime.log_store.writes[0]["kwargs"]["source_message_id"] == 999888777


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

    async def fake_start_fastapi(bot=None):
        fastapi_calls.append(bot)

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

    # Verify the actual arguments passed to start_fastapi and session_cleanup_loop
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
    assert fastapi_calls == [bot2]
    assert cleanup_calls == [fake_store]


def test_start_background_tasks_forwards_ledger_and_pipeline_to_fastapi(
    payment_runtime, monkeypatch
):
    main_mod = payment_runtime.main
    fake_store = SimpleNamespace(name="store-instance")
    fastapi_calls: list[dict] = []

    async def fake_ping_bot():
        return None

    async def fake_start_fastapi(bot=None, *, ledger=None, payment_pipeline=None):
        fastapi_calls.append(
            {"bot": bot, "ledger": ledger, "payment_pipeline": payment_pipeline}
        )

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
            ledger=payment_runtime.ledger,
            payment_pipeline=payment_runtime.pipeline,
        )
        for coro in coros:
            await coro

    asyncio.run(run())

    assert fastapi_calls == [
        {
            "bot": bot,
            "ledger": payment_runtime.ledger,
            "payment_pipeline": payment_runtime.pipeline,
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


def test_default_runtime_getters_raise_when_unset():
    from payment import payment_logic

    payment_logic.set_default_runtime(None, None)
    with pytest.raises(RuntimeError):
        payment_logic.get_default_ledger()
    with pytest.raises(RuntimeError):
        payment_logic.get_default_pipeline()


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


def test_importing_payment_logic_and_main_spawns_no_threads_or_firebase_key(tmp_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    script = (
        "import threading, firebase_admin\n"
        "before = threading.active_count()\n"
        "import payment.payment_logic, main\n"
        "after = threading.active_count()\n"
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


def test_create_and_delete_user_only_log_to_discord_on_success(payment_runtime):
    pl = payment_runtime.payment_logic
    bot = FakeBot()

    async def run():
        # Duplicate user fails -> no Discord log
        dup_resp = await pl.create_user(bot, FakeContext(content="!create jaga"))
        assert "already exists" in dup_resp.lower()
        assert bot.log_channel.sent == []

        # New user succeeds -> sends Discord log
        ok_resp = await pl.create_user(bot, FakeContext(content="!create alice"))
        assert "alice created" in ok_resp.lower()
        assert len(bot.log_channel.sent) == 1
        assert "Created new person: alice" in bot.log_channel.sent[0]

        # Delete missing user fails -> no extra Discord log
        miss_resp = await pl.delete_user(bot, FakeContext(content="!delete nobody"))
        assert "does not exist" in miss_resp.lower()
        assert len(bot.log_channel.sent) == 1

        # Delete user with debt fails -> no extra Discord log
        payment_runtime.ledger.apply_transfer(
            "alice", "jaga", 10.0, datetime(2026, 12, 26, 2, 0, 0, tzinfo=timezone.utc)
        )
        debt_resp = await pl.delete_user(bot, FakeContext(content="!delete alice"))
        assert "has debts" in debt_resp.lower()
        assert len(bot.log_channel.sent) == 1

        # Clear debt and delete -> sends Discord log
        payment_runtime.ledger.apply_transfer(
            "jaga", "alice", 10.0, datetime(2026, 12, 26, 2, 1, 0, tzinfo=timezone.utc)
        )
        del_resp = await pl.delete_user(bot, FakeContext(content="!delete alice"))
        assert "alice deleted" in del_resp.lower()
        assert len(bot.log_channel.sent) == 2
        assert "Deleted person: alice" in bot.log_channel.sent[1]

    asyncio.run(run())


def test_init_payment_runtime_wires_ledger_pipeline_and_task_tracker(monkeypatch):
    from payment import payment_logic

    fake_fm = SimpleNamespace(
        fetch_payment_list=lambda: {"jaga": 10.0, "larry": -10.0},
        write_log=lambda *args, **kwargs: "fake-ref",
        update_log=lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(payment_logic, "get_firebase_manager", lambda: fake_fm)

    ledger = None
    try:
        ledger, pipeline = payment_logic.init_payment_runtime()
        assert payment_logic.get_default_ledger() is ledger
        assert payment_logic.get_default_pipeline() is pipeline
        assert ledger.records == {"jaga": 10.0, "larry": -10.0}
        assert pipeline.ledger is ledger
        assert pipeline.log_store is fake_fm
        assert pipeline._task_tracker is payment_logic.track_background_task
        assert ledger._worker_thread is not None
        assert ledger._worker_thread.is_alive()
    finally:
        if ledger is not None:
            ledger.stop_worker(timeout=2.0)
        payment_logic.set_default_runtime(None, None)
