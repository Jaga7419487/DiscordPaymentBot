import asyncio
import copy
import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import discord
import httpx
import pytest
from fastapi.testclient import TestClient

import backend
import session_service
from constants import LOG_CHANNEL_ID, PAYMENT_CHANNEL_ID, SUPPORTED_CURRENCY
from llm.models import ExtractedItem, ExtractionResult, LLMError, ReceiptExtraction
from session_service import (
    COMMON_CURRENCIES,
    create_receipt_session,
    process_receipt_session,
    serialize_session,
    session_cleanup_loop,
    submit_session,
)
from session_store import SessionEventBus, SessionStore
from test_session_store import (
    FakeCollectionReference,
    FakeTransaction,
    MutableClock,
)


def _make_store(start: datetime | None = None):
    base = start or datetime(2026, 12, 25, 14, 0, 0, tzinfo=timezone.utc)
    clock = MutableClock(base)
    collection = FakeCollectionReference()
    store = SessionStore(
        collection,
        ttl_seconds=7200,
        stale_processing_seconds=75.0,
        clock=clock,
        transaction_runner=lambda fn: fn(FakeTransaction()),
    )
    return store, collection, clock


def _seed_session(
    store: SessionStore,
    session_id: str = "sess-1",
    *,
    status: str = "PROCESSING",
    title_hint: str = "Ichiran Ramen",
) -> dict:
    doc = store.create_session(
        session_id=session_id,
        discord_info={
            "userId": "635760265975169044",
            "userName": "jaga",
            "channelId": str(PAYMENT_CHANNEL_ID),
            "messageId": "1455212140129685574",
        },
        image_url="https://cdn.discordapp.com/attachments/1/2/receipt.jpg",
        users=["jaga", "larry", "741"],
        default_payer="jaga",
        title_hint=title_hint,
    )
    if status == "READY":
        doc = store.mark_ready(
            session_id,
            payload={
                "title": "Ichiran Ramen",
                "currency": "HKD",
                "serviceChargeDetected": True,
                "items": [
                    {"id": "item_1", "name": "Tonkotsu Ramen", "price": 98.0},
                    {"id": "item_2", "name": "Gyoza", "price": 42.0},
                ],
            },
            llm_meta={
                "provider": "gemini",
                "model": "gemini-3.5-flash-lite",
                "reasoningEffort": "low",
                "latencyMs": 1200,
            },
        )
    elif status == "ERROR":
        doc = store.mark_error(session_id, "LLM failed")
    return doc


class FakeDiscordMessage:
    def __init__(self, msg_id: int = 999):
        self.id = msg_id
        self.replies: list[dict] = []

    async def reply(self, content=None, *, view=None, embed=None):
        reply_msg = FakeDiscordMessage(msg_id=self.id + 100 + len(self.replies))
        self.replies.append({"content": content, "view": view, "embed": embed, "message": reply_msg})
        return reply_msg


class FakeDiscordChannel:
    def __init__(
        self,
        channel_id: int,
        *,
        original_message: FakeDiscordMessage | None = None,
        fetch_message_error: Exception | None = None,
        send_error: Exception | None = None,
    ):
        self.id = channel_id
        self.original_message = original_message
        self.fetch_message_error = fetch_message_error
        self.send_error = send_error
        self.sent: list[dict] = []

    async def fetch_message(self, message_id: int):
        if self.fetch_message_error is not None:
            raise self.fetch_message_error
        if self.original_message is not None:
            return self.original_message
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")

    async def send(self, content=None, *, view=None, embed=None):
        if self.send_error is not None:
            raise self.send_error
        msg = FakeDiscordMessage(msg_id=2000 + len(self.sent))
        self.sent.append({"content": content, "view": view, "embed": embed, "message": msg})
        return msg


class FakeDiscordBot:
    def __init__(self, channels: dict[int, FakeDiscordChannel]):
        self._channels = channels

    def get_channel(self, channel_id: int):
        return self._channels.get(channel_id)

    async def fetch_channel(self, channel_id: int):
        if channel_id not in self._channels:
            raise RuntimeError(f"Channel {channel_id} not found")
        return self._channels[channel_id]


class FakeUndoView:
    instances: list["FakeUndoView"] = []

    def __init__(self, owner_id: int, show_edit_btn: bool, response_content: str):
        self.owner_id = owner_id
        self.show_edit_btn = show_edit_btn
        self.response_content = response_content
        self.embed_text = discord.Embed(
            title="Payment record successfully updated!",
            description=response_content,
        )
        self.message = None
        self.undo = False
        self.edit = False
        self.undo_user = None
        self.cancelled_at = None
        self._event = asyncio.Event()
        FakeUndoView.instances.append(self)

    def trigger_undo(self, user_name: str = "jaga", cancelled_at: datetime | None = None):
        self.undo = True
        self.undo_user = user_name
        self.cancelled_at = cancelled_at or datetime(2026, 12, 25, 14, 10, 0, tzinfo=timezone.utc)
        self._event.set()

    def finish_without_undo(self):
        self._event.set()

    async def wait(self):
        await self._event.wait()
        return not self.undo


async def _drain_background_tasks(timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    tasks = [
        task
        for task in list(session_service._background_tasks)
        if task.get_loop() is loop and not task.done()
    ]
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=timeout)


def _make_payment_ops(*, rate: float = 0.052, users: list[str] | None = None):
    calls = {
        "exchange": [],
        "payment_handling": [],
        "write_log": [],
        "update_log": [],
    }

    def exchange_currency(from_cur: str, amount: float) -> tuple[float, float]:
        calls["exchange"].append((from_cur, amount))
        return amount * rate, rate

    def payment_handling(ppl_to_pay: str, ppl_get_paid: str, amount: float, timestamp) -> str:
        calls["payment_handling"].append((ppl_to_pay, ppl_get_paid, amount, timestamp))
        return f"-# **{ppl_to_pay}** needs to pay ${amount}\n-# **{ppl_get_paid}** should receive ${amount}\n"

    def write_log(log_type, channel, entered_by, cmd, timestamp, **kwargs):
        ref = f"log-ref-{len(calls['write_log']) + 1}"
        calls["write_log"].append(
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

    def update_log(doc_ref, **kwargs):
        calls["update_log"].append((doc_ref, copy.deepcopy(kwargs)))

    ops = SimpleNamespace(
        user_list=list(users if users is not None else ["jaga", "larry", "741"]),
        user_discord_map={
            "jaga": "635760265975169044",
            "larry": "641546398764105759",
            "741": "688994217745580067",
        },
        exchange_currency=exchange_currency,
        payment_handling=payment_handling,
        write_log=write_log,
        update_log=update_log,
        undo_view_cls=FakeUndoView,
    )
    return ops, calls


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict]]:
    events = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip() or block.strip().startswith(":"):
            continue
        event_name = None
        data_lines = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:"):].strip())
        if event_name is not None and data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def test_get_session_200_404_410_and_supported_currencies():
    store, _, clock = _make_store()
    bus = SessionEventBus()
    _seed_session(store, "sess-ready", status="READY")
    backend.configure_app(backend.app, bot=None, store=store, event_bus=bus, payment_ops=_make_payment_ops()[0])

    with TestClient(backend.app) as client:
        # Existing health routes remain intact
        assert client.get("/").status_code == 200
        assert client.get("/keep_alive").status_code == 200

        resp = client.get("/api/sessions/sess-ready")
        assert resp.status_code == 200
        data = resp.json()
        assert data["sessionId"] == "sess-ready"
        assert data["status"] == "READY"
        # ISO-8601 timestamps
        assert isinstance(data["createdAt"], str)
        assert isinstance(data["expiresAt"], str)
        datetime.fromisoformat(data["createdAt"])
        datetime.fromisoformat(data["expiresAt"])
        # supportedCurrencies ordering
        currencies = data["supportedCurrencies"]
        assert currencies[:3] == ["HKD", "JPY", "CNY"]
        assert currencies[: len(COMMON_CURRENCIES)] == COMMON_CURRENCIES
        remaining = currencies[len(COMMON_CURRENCIES) :]
        assert remaining == sorted(remaining)
        assert set(currencies) == set(SUPPORTED_CURRENCY.keys())
        assert len(currencies) == len(SUPPORTED_CURRENCY)

        # Missing session -> 404
        assert client.get("/api/sessions/does-not-exist").status_code == 404

        # Expired session -> 410
        clock.advance(hours=2, seconds=1)
        assert client.get("/api/sessions/sess-ready").status_code == 410


def test_sse_events_ready_closes_immediately_and_missing_expired_return_json():
    store, _, clock = _make_store()
    bus = SessionEventBus()
    _seed_session(store, "sess-ready", status="READY")
    backend.configure_app(backend.app, bot=None, store=store, event_bus=bus, payment_ops=_make_payment_ops()[0])

    with TestClient(backend.app) as client:
        assert client.get("/api/sessions/missing/events").status_code == 404

        resp = client.get("/api/sessions/sess-ready/events")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        events = _parse_sse_events(resp.text)
        assert len(events) == 1
        assert events[0][0] == "session"
        assert events[0][1]["status"] == "READY"
        assert events[0][1]["supportedCurrencies"][:3] == ["HKD", "JPY", "CNY"]

        clock.advance(hours=2, seconds=1)
        expired_resp = client.get("/api/sessions/sess-ready/events")
        assert expired_resp.status_code == 410
        assert "expired" in expired_resp.json()["detail"].lower()


def test_sse_events_transitions_from_processing_to_ready_on_publish():
    async def _run():
        store, _, _ = _make_store()
        bus = SessionEventBus()
        _seed_session(store, "sess-stream", status="PROCESSING")

        loop = asyncio.get_running_loop()
        initial_fetched = asyncio.Event()
        original_get_session = store.get_session

        def tracked_get_session(session_id: str) -> dict:
            doc = original_get_session(session_id)
            loop.call_soon_threadsafe(initial_fetched.set)
            return doc

        store.get_session = tracked_get_session
        backend.configure_app(backend.app, bot=None, store=store, event_bus=bus, payment_ops=_make_payment_ops()[0])

        async def _publish_after_subscribe():
            await asyncio.wait_for(initial_fetched.wait(), timeout=2.0)
            ready_doc = store.mark_ready(
                "sess-stream",
                payload={
                    "title": "Sushi",
                    "currency": "JPY",
                    "serviceChargeDetected": False,
                    "items": [{"id": "item_1", "name": "Salmon", "price": 500.0}],
                },
                llm_meta={
                    "provider": "gemini",
                    "model": "gemini-3.5-flash-lite",
                    "reasoningEffort": None,
                    "latencyMs": 800,
                },
            )
            bus.publish("sess-stream", ready_doc)

        publisher = asyncio.create_task(_publish_after_subscribe())
        transport = httpx.ASGITransport(app=backend.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await asyncio.wait_for(
                client.get("/api/sessions/sess-stream/events"),
                timeout=3.0,
            )
        await publisher

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        received = _parse_sse_events(response.text)
        assert [evt[1]["status"] for evt in received] == ["PROCESSING", "READY"]
        assert received[1][1]["payload"]["title"] == "Sushi"
        assert "sess-stream" not in bus._subscribers

    asyncio.run(_run())


def test_process_receipt_session_success_fallbacks_and_publish():
    async def _run():
        store, _, _ = _make_store()
        bus = SessionEventBus()
        doc = await create_receipt_session(
            store,
            bus,
            discord_info={
                "userId": "635760265975169044",
                "userName": "jaga",
                "channelId": str(PAYMENT_CHANNEL_ID),
                "messageId": "111",
            },
            image_url="https://cdn.discordapp.com/attachments/receipt.png",
            users=["jaga", "larry"],
            default_payer="jaga",
            title_hint="Fallback Dinner",
        )
        session_id = doc["sessionId"]
        queue = bus.subscribe(session_id)

        downloaded_urls = []

        class FakeResponse:
            content = b"\x89PNG\r\n\x1a\nfake-image"
            headers = {"content-type": "image/png; charset=binary"}

            def raise_for_status(self):
                return None

        class FakeAsyncClient:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def get(self, url: str):
                downloaded_urls.append(url)
                return FakeResponse()

        extractor_calls = []

        async def fake_extractor(image_bytes: bytes, mime_type: str) -> ExtractionResult:
            extractor_calls.append((image_bytes, mime_type))
            return ExtractionResult(
                extraction=ReceiptExtraction(
                    title="",
                    currency="XYZ",
                    service_charge_detected=True,
                    items=[
                        ExtractedItem(id="item_1", name="Ramen", price=98.0),
                        ExtractedItem(id="item_2", name="Coupon", price=-10.0),
                    ],
                ),
                provider="gemini",
                model="gemini-3.5-flash-lite",
                reasoning_effort="low",
                latency_ms=1450,
            )

        await process_receipt_session(
            session_id=session_id,
            image_url="https://cdn.discordapp.com/attachments/receipt.png",
            attachment_content_type="image/jpeg",
            title_hint="Fallback Dinner",
            store=store,
            event_bus=bus,
            extractor=fake_extractor,
            http_client_factory=FakeAsyncClient,
        )

        assert downloaded_urls == ["https://cdn.discordapp.com/attachments/receipt.png"]
        assert extractor_calls == [(b"\x89PNG\r\n\x1a\nfake-image", "image/png")]

        stored = store.get_session(session_id)
        assert stored["status"] == "READY"
        assert stored["payload"]["title"] == "Fallback Dinner"
        assert stored["payload"]["currency"] == "HKD"
        assert stored["payload"]["serviceChargeDetected"] is True
        assert stored["payload"]["items"] == [
            {"id": "item_1", "name": "Ramen", "price": 98.0},
            {"id": "item_2", "name": "Coupon", "price": -10.0},
        ]
        assert stored["llmMeta"] == {
            "provider": "gemini",
            "model": "gemini-3.5-flash-lite",
            "reasoningEffort": "low",
            "latencyMs": 1450,
        }

        published = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert published["status"] == "READY"
        assert published["llmMeta"]["reasoningEffort"] == "low"

    asyncio.run(_run())


def test_process_receipt_session_sanitizes_secrets_on_error():
    async def _run():
        store, _, _ = _make_store()
        bus = SessionEventBus()
        _seed_session(store, "sess-err-secret", status="PROCESSING")
        queue = bus.subscribe("sess-err-secret")

        class FakeResponse:
            content = b"jpeg-bytes"
            headers = {"content-type": "image/jpeg"}

            def raise_for_status(self):
                return None

        class FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def get(self, url: str):
                return FakeResponse()

        secret_openai = "sk-proj-superSecretKey9876543210"
        secret_gemini = "AIzaSySecretGeminiKey1234567890abcd"

        async def failing_extractor(image_bytes: bytes, mime_type: str):
            raise LLMError(
                f"Upstream 401 unauthorized for key={secret_gemini} and Bearer {secret_openai}"
            )

        await process_receipt_session(
            session_id="sess-err-secret",
            image_url="https://cdn.discordapp.com/attachments/receipt.jpg",
            attachment_content_type="image/jpeg",
            title_hint="Lunch",
            store=store,
            event_bus=bus,
            extractor=failing_extractor,
            http_client_factory=FakeAsyncClient,
        )

        stored = store.get_session("sess-err-secret")
        assert stored["status"] == "ERROR"
        assert stored["error"]
        assert secret_openai not in stored["error"]
        assert secret_gemini not in stored["error"]
        assert "sk-proj-" not in stored["error"]
        assert "AIzaSy" not in stored["error"]

        published = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert published["status"] == "ERROR"
        assert secret_openai not in published["error"]
        assert secret_gemini not in published["error"]

    asyncio.run(_run())


def test_submit_valid_non_hkd_posts_discord_embed_and_rejects_second_submit():
    FakeUndoView.instances.clear()
    store, _, _ = _make_store()
    bus = SessionEventBus()
    _seed_session(store, "sess-jpy", status="READY")

    orig_msg = FakeDiscordMessage(msg_id=1455212140129685574)
    payment_ch = FakeDiscordChannel(PAYMENT_CHANNEL_ID, original_message=orig_msg)
    log_ch = FakeDiscordChannel(LOG_CHANNEL_ID)
    bot = FakeDiscordBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})
    ops, calls = _make_payment_ops(rate=0.05)

    backend.configure_app(backend.app, bot=bot, store=store, event_bus=bus, payment_ops=ops)

    payload = {
        "sessionId": "sess-jpy",
        "payer": "jaga",
        "title": "Ichiran Tokyo",
        "currency": "JPY",
        "serviceCharge": True,
        "items": [
            {"name": "Ramen", "price": 1000.0, "owners": ["jaga", "larry"]},
            {"name": "Gyoza", "price": 400.0, "owners": ["larry", "741"]},
        ],
    }

    with TestClient(backend.app) as client:
        resp = client.post("/api/submit", json=payload)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "SUBMITTED"
        assert body["submittedResult"]["payer"] == "jaga"
        assert body["submittedResult"]["currency"] == "JPY"
        assert body["submittedResult"]["serviceCharge"] is True
        assert body["submittedResult"]["exchangeRate"] == 0.05
        # 741: 200 * 1.1 * 0.05 = 11.0; larry: (500 + 200) * 1.1 * 0.05 = 38.5
        assert body["submittedResult"]["records"] == [
            {"debtor": "741", "amount": 11.0},
            {"debtor": "larry", "amount": 38.5},
        ]

        # exchange_currency called exactly once
        assert calls["exchange"] == [("JPY", 1.0)]

        # payment_handling called once per debtor in deterministic alphabetical order
        assert [(c[0], c[1], c[2]) for c in calls["payment_handling"]] == [
            ("741", "jaga", 11.0),
            ("larry", "jaga", 38.5),
        ]

        # write_log called with sessionId and source_message_id for each debtor
        assert len(calls["write_log"]) == 2
        for entry in calls["write_log"]:
            assert entry["log_type"] == "payment"
            assert entry["kwargs"]["sessionId"] == "sess-jpy"
            assert entry["kwargs"]["source_message_id"] == 1455212140129685574
            assert entry["kwargs"]["cancelled"] is False
            assert entry["kwargs"]["operation"] == "owe"

        # Log channel received 2 audit lines
        assert len(log_ch.sent) == 2
        assert "741 owe jaga $11.0" in log_ch.sent[0]["content"]
        assert "[JPY(1) -> HKD(0.05)]" in log_ch.sent[0]["content"]

        # Discord confirmation replied to original message with image embed + UndoView
        assert len(orig_msg.replies) == 1
        confirm = orig_msg.replies[0]
        assert isinstance(confirm["view"], FakeUndoView)
        assert confirm["view"].show_edit_btn is False
        assert confirm["embed"].image.url == "https://cdn.discordapp.com/attachments/1/2/receipt.jpg"
        assert "<@635760265975169044>" in confirm["embed"].description

        # Second submit -> 409 Conflict, no extra charges
        resp2 = client.post("/api/submit", json=payload)
        assert resp2.status_code == 409
        assert len(calls["payment_handling"]) == 2


def test_submit_negative_net_debtor_reverts_claim_and_returns_400():
    store, _, _ = _make_store()
    bus = SessionEventBus()
    _seed_session(store, "sess-neg", status="READY")
    ops, calls = _make_payment_ops()
    backend.configure_app(backend.app, bot=None, store=store, event_bus=bus, payment_ops=ops)

    with TestClient(backend.app) as client:
        resp = client.post(
            "/api/submit",
            json={
                "sessionId": "sess-neg",
                "payer": "jaga",
                "title": "Bad discount",
                "currency": "JPY",
                "serviceCharge": False,
                "items": [
                    {"name": "Tea", "price": 20.0, "owners": ["larry"]},
                    {"name": "Coupon", "price": -50.0, "owners": ["larry"]},
                ],
            },
        )
        assert resp.status_code == 400
        assert "larry" in resp.json()["detail"].lower()
        # Claim reverted to READY, no external exchange or payment calls made
        assert store.get_session("sess-neg")["status"] == "READY"
        assert calls["exchange"] == []
        assert calls["payment_handling"] == []


def test_submit_from_error_status_succeeds_and_normalizes_title():
    FakeUndoView.instances.clear()
    store, _, _ = _make_store()
    bus = SessionEventBus()
    _seed_session(store, "sess-manual", status="ERROR")

    # Also test reply fallback to channel.send when fetch_message raises NotFound
    payment_ch = FakeDiscordChannel(
        PAYMENT_CHANNEL_ID,
        fetch_message_error=discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "deleted"),
    )
    log_ch = FakeDiscordChannel(LOG_CHANNEL_ID)
    bot = FakeDiscordBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})
    ops, calls = _make_payment_ops()

    backend.configure_app(backend.app, bot=bot, store=store, event_bus=bus, payment_ops=ops)

    with TestClient(backend.app) as client:
        resp = client.post(
            "/api/submit",
            json={
                "sessionId": "sess-manual",
                "payer": "jaga",
                "title": "   ",
                "currency": "HKD",
                "serviceCharge": False,
                "items": [{"name": "Manual Item", "price": 60.0, "owners": ["larry"]}],
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "SUBMITTED"
        assert data["submittedResult"]["title"] == "receipt split"
        assert store.get_session("sess-manual")["status"] == "SUBMITTED"
        # Fell back to channel.send
        assert len(payment_ch.sent) == 1
        assert calls["exchange"] == []


def test_submit_marks_submitted_with_warning_when_discord_confirmation_raises():
    FakeUndoView.instances.clear()
    store, _, _ = _make_store()
    bus = SessionEventBus()
    _seed_session(store, "sess-discord-fail", status="READY")

    payment_ch = FakeDiscordChannel(
        PAYMENT_CHANNEL_ID,
        fetch_message_error=discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "deleted"),
        send_error=RuntimeError("Discord gateway down"),
    )
    log_ch = FakeDiscordChannel(LOG_CHANNEL_ID)
    bot = FakeDiscordBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})
    ops, calls = _make_payment_ops()

    backend.configure_app(backend.app, bot=bot, store=store, event_bus=bus, payment_ops=ops)

    payload = {
        "sessionId": "sess-discord-fail",
        "payer": "jaga",
        "title": "Cafe",
        "currency": "HKD",
        "serviceCharge": False,
        "items": [{"name": "Coffee", "price": 45.0, "owners": ["larry"]}],
    }

    with TestClient(backend.app) as client:
        resp = client.post("/api/submit", json=payload)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "SUBMITTED"
        assert body.get("warning")

        stored = store.get_session("sess-discord-fail")
        assert stored["status"] == "SUBMITTED"
        assert stored.get("warning")

        # Retrying must return 409 and NOT double-charge
        resp2 = client.post("/api/submit", json=payload)
        assert resp2.status_code == 409
        assert len(calls["payment_handling"]) == 1


@pytest.mark.parametrize(
    ("items", "expected_reply"),
    [
        (
            [
                {"name": "Ramen", "price": 100.0, "owners": ["larry"]},
                {"name": "Sushi", "price": 80.0, "owners": ["741"]},
            ],
            "**All records have been undone!**",
        ),
        (
            [{"name": "Coffee", "price": 40.0, "owners": ["larry"]}],
            "**Undo has been executed!**",
        ),
    ],
)
def test_undo_view_callback_reverses_transactions_and_logs(items, expected_reply):
    async def _run():
        FakeUndoView.instances.clear()
        store, _, _ = _make_store()
        bus = SessionEventBus()
        _seed_session(store, "sess-undo", status="READY")

        orig_msg = FakeDiscordMessage(msg_id=500)
        payment_ch = FakeDiscordChannel(PAYMENT_CHANNEL_ID, original_message=orig_msg)
        log_ch = FakeDiscordChannel(LOG_CHANNEL_ID)
        bot = FakeDiscordBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})
        ops, calls = _make_payment_ops()

        result = await submit_session(
            {
                "sessionId": "sess-undo",
                "payer": "jaga",
                "title": "Dinner",
                "currency": "HKD",
                "serviceCharge": False,
                "items": items,
            },
            bot,
            store,
            bus,
            payment_ops=ops,
        )
        assert result["status"] == "SUBMITTED"
        assert len(FakeUndoView.instances) == 1
        undo_view = FakeUndoView.instances[0]

        applied_count = len(calls["payment_handling"])
        applied_order = [(c[0], c[1], c[2]) for c in calls["payment_handling"]]
        payment_log_refs = [e["ref"] for e in calls["write_log"]]

        undo_view.trigger_undo(user_name="jaga")
        # Let background undo task complete
        await _drain_background_tasks()

        # Reversals happened in reverse order with payer/debtor swapped
        reversals = [(c[0], c[1], c[2]) for c in calls["payment_handling"][applied_count:]]
        expected_reversals = [(payer, debtor, amt) for (debtor, payer, amt) in reversed(applied_order)]
        assert reversals == expected_reversals

        # update_log called with cancelled=True for each log ref in reverse order
        assert calls["update_log"] == [(ref, {"cancelled": True}) for ref in reversed(payment_log_refs)]

        # __UNDO__ lines sent to log_channel
        undo_sent = log_ch.sent[applied_count:]
        assert len(undo_sent) == applied_count
        assert all("__UNDO__" in msg["content"] for msg in undo_sent)

        # manage undo logs written
        manage_logs = [e for e in calls["write_log"] if e["log_type"] == "manage"]
        assert len(manage_logs) == applied_count
        assert all(e["cmd"] == "undo" for e in manage_logs)
        assert all("cancelledRecord" in e["kwargs"] for e in manage_logs)

        # Reply message on confirmation message
        assert len(undo_view.message.replies) == 1
        assert undo_view.message.replies[0]["content"] == expected_reply

    asyncio.run(_run())


def test_submit_status_codes_and_title_truncation():
    FakeUndoView.instances.clear()
    store, _, clock = _make_store()
    bus = SessionEventBus()
    _seed_session(store, "sess-proc", status="PROCESSING")
    _seed_session(store, "sess-long", status="READY")
    _seed_session(store, "sess-exp", status="READY")

    orig_msg = FakeDiscordMessage(msg_id=777)
    payment_ch = FakeDiscordChannel(PAYMENT_CHANNEL_ID, original_message=orig_msg)
    log_ch = FakeDiscordChannel(LOG_CHANNEL_ID)
    bot = FakeDiscordBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})
    ops, _ = _make_payment_ops()
    backend.configure_app(backend.app, bot=bot, store=store, event_bus=bus, payment_ops=ops)

    base_items = [{"name": "Item", "price": 25.0, "owners": ["larry"]}]

    with TestClient(backend.app) as client:
        # Missing -> 404
        r404 = client.post(
            "/api/submit",
            json={"sessionId": "nope", "payer": "jaga", "title": "x", "currency": "HKD", "serviceCharge": False, "items": base_items},
        )
        assert r404.status_code == 404

        # Still PROCESSING -> 409
        r409 = client.post(
            "/api/submit",
            json={"sessionId": "sess-proc", "payer": "jaga", "title": "x", "currency": "HKD", "serviceCharge": False, "items": base_items},
        )
        assert r409.status_code == 409

        # Title truncated to 120 chars
        long_title = "A" * 150
        r200 = client.post(
            "/api/submit",
            json={"sessionId": "sess-long", "payer": "jaga", "title": long_title, "currency": "HKD", "serviceCharge": False, "items": base_items},
        )
        assert r200.status_code == 200
        assert len(r200.json()["submittedResult"]["title"]) == 120

        # Expired -> 410
        clock.advance(hours=2, seconds=5)
        r410 = client.post(
            "/api/submit",
            json={"sessionId": "sess-exp", "payer": "jaga", "title": "x", "currency": "HKD", "serviceCharge": False, "items": base_items},
        )
        assert r410.status_code == 410


def test_get_session_html_shell_200_and_404_when_missing(tmp_path):
    store, _, _ = _make_store()
    bus = SessionEventBus()
    ops, _ = _make_payment_ops()

    # Missing index.html -> 404
    empty_dir = tmp_path / "empty_frontend"
    empty_dir.mkdir()
    backend.configure_app(
        backend.app,
        bot=None,
        store=store,
        event_bus=bus,
        payment_ops=ops,
        frontend_dir=empty_dir,
    )
    with TestClient(backend.app) as client:
        assert client.get("/session/any-id").status_code == 404

    # Present index.html + static asset -> 200
    frontend_dir = tmp_path / "frontend"
    frontend_dir.mkdir()
    (frontend_dir / "index.html").write_text(
        "<!doctype html><html><body><h1>Receipt Splitter</h1></body></html>",
        encoding="utf-8",
    )
    (frontend_dir / "app.js").write_text("console.log('ready');", encoding="utf-8")
    backend.configure_app(
        backend.app,
        bot=None,
        store=store,
        event_bus=bus,
        payment_ops=ops,
        frontend_dir=frontend_dir,
    )
    with TestClient(backend.app) as client:
        resp = client.get("/session/any-id")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        assert "Receipt Splitter" in resp.text

        static_resp = client.get("/static/app.js")
        assert static_resp.status_code == 200
        assert "console.log('ready');" in static_resp.text


def test_session_cleanup_loop_continues_after_error():
    async def _run():
        attempts = 0
        loop = asyncio.get_running_loop()
        second_attempt = asyncio.Event()

        class FlakyStore:
            def cleanup_expired_and_stale(self):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("transient firestore error")
                loop.call_soon_threadsafe(second_attempt.set)
                return (1, 0)

        task = asyncio.create_task(session_cleanup_loop(FlakyStore(), interval_seconds=0.01))
        await asyncio.wait_for(second_attempt.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert attempts >= 2

    asyncio.run(_run())


@pytest.mark.parametrize("failure_mode", ["fetch_error", "send_error"])
def test_submit_log_channel_failure_still_posts_confirmation_and_undo_works(failure_mode):
    async def _run():
        FakeUndoView.instances.clear()
        store, _, _ = _make_store()
        bus = SessionEventBus()
        _seed_session(store, "sess-log-fail", status="READY")

        orig_msg = FakeDiscordMessage(msg_id=888)
        payment_ch = FakeDiscordChannel(PAYMENT_CHANNEL_ID, original_message=orig_msg)
        channels = {PAYMENT_CHANNEL_ID: payment_ch}
        if failure_mode == "send_error":
            channels[LOG_CHANNEL_ID] = FakeDiscordChannel(
                LOG_CHANNEL_ID, send_error=RuntimeError("Missing Permissions")
            )
        bot = FakeDiscordBot(channels)
        ops, calls = _make_payment_ops()

        result = await submit_session(
            {
                "sessionId": "sess-log-fail",
                "payer": "jaga",
                "title": "Noodles",
                "currency": "HKD",
                "serviceCharge": False,
                "items": [{"name": "Wonton", "price": 50.0, "owners": ["larry"]}],
            },
            bot,
            store,
            bus,
            payment_ops=ops,
        )

        assert result["status"] == "SUBMITTED"
        assert "log channel" in result.get("warning", "").lower()

        # Payment channel confirmation + UndoView were still posted
        assert len(orig_msg.replies) == 1
        assert len(FakeUndoView.instances) == 1
        undo_view = FakeUndoView.instances[0]
        assert orig_msg.replies[0]["view"] is undo_view

        # Undo callback still reverses balances, updates logs, and replies despite log channel failure
        undo_view.trigger_undo(user_name="jaga")
        await _drain_background_tasks()

        assert [(c[0], c[1], c[2]) for c in calls["payment_handling"]] == [
            ("larry", "jaga", 50.0),
            ("jaga", "larry", 50.0),
        ]
        assert calls["update_log"] == [("log-ref-1", {"cancelled": True})]
        manage_logs = [e for e in calls["write_log"] if e["log_type"] == "manage"]
        assert len(manage_logs) == 1
        assert len(undo_view.message.replies) == 1
        assert undo_view.message.replies[0]["content"] == "**Undo has been executed!**"

    asyncio.run(_run())


def test_sse_events_survives_transient_poll_error_and_receives_publish(monkeypatch):
    monkeypatch.setattr(backend, "SSE_POLL_INTERVAL_SECONDS", 0.02)

    async def _run():
        store, _, _ = _make_store()
        bus = SessionEventBus()
        _seed_session(store, "sess-poll-err", status="PROCESSING")

        original_get_session = store.get_session
        loop = asyncio.get_running_loop()
        poll_error_hit = asyncio.Event()
        get_calls = 0

        def flaky_get_session(session_id: str) -> dict:
            nonlocal get_calls
            get_calls += 1
            if get_calls == 2:
                loop.call_soon_threadsafe(poll_error_hit.set)
                raise RuntimeError("transient firestore 503")
            return original_get_session(session_id)

        store.get_session = flaky_get_session
        backend.configure_app(
            backend.app,
            bot=None,
            store=store,
            event_bus=bus,
            payment_ops=_make_payment_ops()[0],
        )

        async def _publish_after_poll_error():
            await asyncio.wait_for(poll_error_hit.wait(), timeout=2.0)
            ready_doc = store.mark_ready(
                "sess-poll-err",
                payload={
                    "title": "Cafe",
                    "currency": "HKD",
                    "serviceChargeDetected": False,
                    "items": [{"id": "item_1", "name": "Latte", "price": 42.0}],
                },
                llm_meta={
                    "provider": "gemini",
                    "model": "gemini-3.5-flash-lite",
                    "reasoningEffort": None,
                    "latencyMs": 500,
                },
            )
            bus.publish("sess-poll-err", ready_doc)

        publisher = asyncio.create_task(_publish_after_poll_error())
        transport = httpx.ASGITransport(app=backend.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await asyncio.wait_for(
                client.get("/api/sessions/sess-poll-err/events"),
                timeout=3.0,
            )
        await publisher

        assert poll_error_hit.is_set()
        assert response.status_code == 200
        received = _parse_sse_events(response.text)
        assert [evt[1]["status"] for evt in received] == ["PROCESSING", "READY"]
        assert received[1][1]["payload"]["title"] == "Cafe"
        assert "sess-poll-err" not in bus._subscribers

    asyncio.run(_run())


def test_submit_exchange_rate_failure_returns_502_reverts_claim_and_redacts_secret(
    caplog, monkeypatch
):
    store, _, _ = _make_store()
    bus = SessionEventBus()
    _seed_session(store, "sess-fx-fail", status="READY")
    ops, calls = _make_payment_ops()

    secret = "super-secret-oxr-key"

    def failing_exchange(from_cur: str, amount: float):
        raise RuntimeError(
            f"HTTPSConnectionPool: GET https://openexchangerates.org/api/latest.json?app_id={secret}&symbols=HKD%2C{from_cur} timed out"
        )

    ops.exchange_currency = failing_exchange
    backend.configure_app(backend.app, bot=None, store=store, event_bus=bus, payment_ops=ops)

    # Enable propagation on DiscordPaymentBot logger so caplog captures emitted records
    monkeypatch.setattr(logging.getLogger("DiscordPaymentBot"), "propagate", True)

    with caplog.at_level(logging.ERROR, logger="DiscordPaymentBot"):
        with TestClient(backend.app) as client:
            resp = client.post(
                "/api/submit",
                json={
                    "sessionId": "sess-fx-fail",
                    "payer": "jaga",
                    "title": "Tokyo Dinner",
                    "currency": "JPY",
                    "serviceCharge": False,
                    "items": [{"name": "Ramen", "price": 1200.0, "owners": ["larry"]}],
                },
            )

    assert resp.status_code == 502
    assert "exchange rate" in resp.json()["detail"].lower()
    assert secret not in resp.text
    assert store.get_session("sess-fx-fail")["status"] == "READY"
    assert calls["payment_handling"] == []

    # Verify log record was emitted, redacted, and never leaks the secret
    assert any("Exchange rate lookup failed" in rec.getMessage() for rec in caplog.records)
    assert "app_id=[REDACTED]" in caplog.text
    assert secret not in caplog.text


@pytest.mark.parametrize("bad_id", ["a/b", "a/b/c", "..", "."])
def test_invalid_session_ids_return_404_across_api_endpoints(bad_id):
    store, _, _ = _make_store()
    bus = SessionEventBus()
    ops, _ = _make_payment_ops()
    backend.configure_app(backend.app, bot=None, store=store, event_bus=bus, payment_ops=ops)

    encoded = quote(bad_id, safe="")
    with TestClient(backend.app) as client:
        assert client.get(f"/api/sessions/{encoded}").status_code == 404
        assert client.get(f"/api/sessions/{encoded}/events").status_code == 404
        resp = client.post(
            "/api/submit",
            json={
                "sessionId": bad_id,
                "payer": "jaga",
                "title": "Dinner",
                "currency": "HKD",
                "serviceCharge": False,
                "items": [{"name": "Item", "price": 50.0, "owners": ["larry"]}],
            },
        )
        assert resp.status_code == 404


def test_process_receipt_session_shared_deadline_and_follow_redirects(monkeypatch):
    monkeypatch.setattr(session_service, "LLM_TIMEOUT_SECONDS", 45.0)

    async def _run():
        # Case 1: Image download uses follow_redirects=True and shares deadline with extractor
        store, _, _ = _make_store()
        bus = SessionEventBus()
        _seed_session(store, "sess-budget", status="PROCESSING")

        clock_now = [1000.0]
        monkeypatch.setattr(session_service.time, "monotonic", lambda: clock_now[0])

        client_kwargs = []
        received_timeouts = []

        class FakeResponse:
            content = b"img-bytes"
            headers = {"content-type": "image/jpeg"}

            def raise_for_status(self):
                return None

        class SlowDownloadClient:
            def __init__(self, **kwargs):
                client_kwargs.append(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def get(self, url: str):
                clock_now[0] += 20.0
                return FakeResponse()

        async def budget_extractor(
            image_bytes: bytes, mime_type: str, timeout_seconds: float | None = None
        ) -> ExtractionResult:
            received_timeouts.append(timeout_seconds)
            return ExtractionResult(
                extraction=ReceiptExtraction(
                    title="Cafe",
                    currency="HKD",
                    service_charge_detected=False,
                    items=[ExtractedItem(id="item_1", name="Latte", price=40.0)],
                ),
                provider="gemini",
                model="gemini-3.5-flash-lite",
                reasoning_effort=None,
                latency_ms=300,
            )

        await process_receipt_session(
            session_id="sess-budget",
            image_url="https://cdn.discordapp.com/attachments/receipt.jpg",
            attachment_content_type="image/jpeg",
            title_hint="Cafe",
            store=store,
            event_bus=bus,
            extractor=budget_extractor,
            http_client_factory=SlowDownloadClient,
        )

        assert client_kwargs == [{"timeout": 45.0, "follow_redirects": True}]
        assert received_timeouts == [25.0]
        assert store.get_session("sess-budget")["status"] == "READY"

        # Case 2: Download exhausts entire deadline -> times out before invoking extractor
        _seed_session(store, "sess-exhausted", status="PROCESSING")
        extractor_called = False

        class ExhaustingDownloadClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def get(self, url: str):
                clock_now[0] += 50.0
                return FakeResponse()

        async def should_not_be_called(
            image_bytes: bytes, mime_type: str, timeout_seconds: float | None = None
        ):
            nonlocal extractor_called
            extractor_called = True
            raise AssertionError("Extractor must not run after budget exhaustion")

        await process_receipt_session(
            session_id="sess-exhausted",
            image_url="https://cdn.discordapp.com/attachments/receipt.jpg",
            attachment_content_type="image/jpeg",
            title_hint="Cafe",
            store=store,
            event_bus=bus,
            extractor=should_not_be_called,
            http_client_factory=ExhaustingDownloadClient,
        )

        assert extractor_called is False
        exhausted_doc = store.get_session("sess-exhausted")
        assert exhausted_doc["status"] == "ERROR"
        assert "timed out" in exhausted_doc["error"].lower()

    asyncio.run(_run())


def test_submit_collapses_title_whitespace_and_newlines():
    FakeUndoView.instances.clear()
    store, _, _ = _make_store()
    bus = SessionEventBus()
    _seed_session(store, "sess-title-ws", status="READY")

    orig_msg = FakeDiscordMessage(msg_id=612)
    payment_ch = FakeDiscordChannel(PAYMENT_CHANNEL_ID, original_message=orig_msg)
    log_ch = FakeDiscordChannel(LOG_CHANNEL_ID)
    bot = FakeDiscordBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})
    ops, _ = _make_payment_ops()
    backend.configure_app(backend.app, bot=bot, store=store, event_bus=bus, payment_ops=ops)

    with TestClient(backend.app) as client:
        resp = client.post(
            "/api/submit",
            json={
                "sessionId": "sess-title-ws",
                "payer": "jaga",
                "title": "  Ichiran\n\t  Ramen\r\n   Shibuya  ",
                "currency": "HKD",
                "serviceCharge": False,
                "items": [{"name": "Ramen", "price": 80.0, "owners": ["larry"]}],
            },
        )
        assert resp.status_code == 200
        assert resp.json()["submittedResult"]["title"] == "Ichiran Ramen Shibuya"


def test_submit_session_with_real_payment_pipeline_and_ledger():
    from payment.ledger import PaymentLedger
    from payment.pipeline import PaymentPipeline

    async def _run():
        FakeUndoView.instances.clear()
        store, _, _ = _make_store()
        bus = SessionEventBus()
        _seed_session(store, "sess-real-pipeline", status="READY")

        orig_msg = FakeDiscordMessage(msg_id=1455212140129685574)
        payment_ch = FakeDiscordChannel(PAYMENT_CHANNEL_ID, original_message=orig_msg)
        log_ch = FakeDiscordChannel(LOG_CHANNEL_ID)
        bot = FakeDiscordBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})

        ledger = PaymentLedger(initial_records={"jaga": 0.0, "larry": 0.0, "741": 0.0})
        log_writes: list[dict] = []
        log_updates: list[tuple] = []

        class FakeLogStore:
            def write_log(self, log_type, channel, entered_by, cmd, timestamp, **kwargs):
                ref = f"real-log-{len(log_writes) + 1}"
                log_writes.append(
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
                log_updates.append((doc_ref, copy.deepcopy(kwargs)))

        pipeline = PaymentPipeline(
            ledger,
            FakeLogStore(),
            undo_view_cls=FakeUndoView,
            task_tracker=session_service.track_background_task,
        )

        result = await submit_session(
            {
                "sessionId": "sess-real-pipeline",
                "payer": "jaga",
                "title": "Izakaya",
                "currency": "HKD",
                "serviceCharge": False,
                "items": [
                    {"name": "Yakitori", "price": 60.0, "owners": ["larry"]},
                    {"name": "Sashimi", "price": 40.0, "owners": ["741"]},
                ],
            },
            bot,
            store,
            bus,
            payment_pipeline=pipeline,
        )

        assert result["status"] == "SUBMITTED"
        assert ledger.records == {"jaga": 100.0, "larry": -60.0, "741": -40.0}

        payment_logs = [entry for entry in log_writes if entry["log_type"] == "payment"]
        assert len(payment_logs) == 2
        for entry in payment_logs:
            assert entry["kwargs"]["sessionId"] == "sess-real-pipeline"
            assert entry["kwargs"]["source_message_id"] == 1455212140129685574
            assert entry["kwargs"]["cancelled"] is False

        assert len(FakeUndoView.instances) == 1
        undo_view = FakeUndoView.instances[0]
        undo_view.trigger_undo(user_name="jaga")
        await _drain_background_tasks()

        assert ledger.records == {"jaga": 0.0, "larry": 0.0, "741": 0.0}
        assert log_updates == [
            ("real-log-2", {"cancelled": True}),
            ("real-log-1", {"cancelled": True}),
        ]
        manage_logs = [entry for entry in log_writes if entry["log_type"] == "manage"]
        assert len(manage_logs) == 2
        assert undo_view.message.replies[-1]["content"] == "**All records have been undone!**"

    asyncio.run(_run())


def test_backend_lifespan_stops_configured_ledger():
    stop_calls = 0

    class FakeLedger:
        def stop_worker(self):
            nonlocal stop_calls
            stop_calls += 1

    store, _, _ = _make_store()
    bus = SessionEventBus()
    backend.configure_app(
        backend.app,
        bot=None,
        store=store,
        event_bus=bus,
        ledger=FakeLedger(),
    )
    try:
        with TestClient(backend.app) as client:
            assert client.get("/keep_alive").status_code == 200
            assert stop_calls == 0
        assert stop_calls == 1
    finally:
        backend.configure_app(backend.app)


def test_backend_submit_endpoint_forwards_configured_payment_pipeline():
    from payment.ledger import PaymentLedger
    from payment.pipeline import PaymentPipeline

    FakeUndoView.instances.clear()
    store, _, _ = _make_store()
    bus = SessionEventBus()
    _seed_session(store, "sess-http-pipeline", status="READY")

    orig_msg = FakeDiscordMessage(msg_id=1455212140129685574)
    payment_ch = FakeDiscordChannel(PAYMENT_CHANNEL_ID, original_message=orig_msg)
    log_ch = FakeDiscordChannel(LOG_CHANNEL_ID)
    bot = FakeDiscordBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})

    ledger = PaymentLedger(initial_records={"jaga": 0.0, "larry": 0.0, "741": 0.0})
    log_writes: list[dict] = []

    class FakeLogStore:
        def write_log(self, log_type, channel, entered_by, cmd, timestamp, **kwargs):
            log_writes.append({"log_type": log_type, "kwargs": copy.deepcopy(kwargs)})
            return f"http-log-{len(log_writes)}"

        def update_log(self, doc_ref, **kwargs):
            return None

    pipeline = PaymentPipeline(
        ledger,
        FakeLogStore(),
        undo_view_cls=FakeUndoView,
    )
    backend.configure_app(
        backend.app,
        bot=bot,
        store=store,
        event_bus=bus,
        payment_pipeline=pipeline,
        ledger=ledger,
    )
    try:
        with TestClient(backend.app) as client:
            resp = client.post(
                "/api/submit",
                json={
                    "sessionId": "sess-http-pipeline",
                    "payer": "jaga",
                    "title": "Coffee",
                    "currency": "HKD",
                    "serviceCharge": False,
                    "items": [{"name": "Latte", "price": 45.0, "owners": ["larry"]}],
                },
            )
            assert resp.status_code == 200
            assert resp.json()["status"] == "SUBMITTED"
            assert ledger.records == {"jaga": 45.0, "larry": -45.0, "741": 0.0}
            assert len(log_writes) == 1
            assert log_writes[0]["kwargs"]["source_message_id"] == 1455212140129685574
            assert log_writes[0]["kwargs"]["sessionId"] == "sess-http-pipeline"
    finally:
        backend.configure_app(backend.app)


def test_no_eager_firebase_or_payment_logic_imports():
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    code = (
        "import sys\n"
        "import backend\n"
        "import session_service\n"
        "assert 'firebase_manager' not in sys.modules, 'firebase_manager imported eagerly'\n"
        "assert 'payment.payment_logic' not in sys.modules, 'payment.payment_logic imported eagerly'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


class _FakeGuildRepo:
    """In-memory Firestore repository double for multi-guild receipt submission tests."""

    def __init__(self, guild_data: dict[str, dict]):
        self._guilds = copy.deepcopy(guild_data)
        self.balance_updates: list[tuple] = []
        self.guild_logs: list[dict] = []
        self.log_updates: list[tuple] = []

    def load_guild(self, guild_id: str):
        return copy.deepcopy(self._guilds.get(str(guild_id)))

    def update_ledger_balance(self, guild_id: str, ledger_id: str, deltas: dict, timestamp):
        self.balance_updates.append((guild_id, ledger_id, copy.deepcopy(deltas), timestamp))

    def set_guild_active(self, guild_id: str, active: bool, timestamp):
        self._guilds[str(guild_id)]["config"]["active"] = active

    def delete_guild_ledger(self, guild_id: str, ledger_id: str):
        self._guilds[str(guild_id)]["ledgers"].pop(ledger_id, None)

    def update_guild_ledger(self, guild_id: str, ledger_id: str, updates: dict, *, remove_members=None):
        ledger = self._guilds[str(guild_id)]["ledgers"][ledger_id]
        for key, value in updates.items():
            if key.startswith("balances."):
                ledger["balances"][key.split(".", 1)[1]] = value
            else:
                ledger[key] = value
        for member in remove_members or ():
            ledger["balances"].pop(member, None)

    def write_guild_log(
        self,
        guild_id: str,
        log_type: str,
        channel_label: str,
        channel_id: int,
        entered_by: str,
        cmd: str,
        timestamp,
        *,
        ledger_id: str = "main",
        ledger_name: str = "server",
        **kwargs,
    ):
        ref = f"guild-log-{len(self.guild_logs) + 1}"
        self.guild_logs.append(
            {
                "ref": ref,
                "guild_id": guild_id,
                "log_type": log_type,
                "channel_label": channel_label,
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

    def update_log(self, doc_ref, **kwargs):
        self.log_updates.append((doc_ref, copy.deepcopy(kwargs)))


def _make_multi_guild_runtime(*, active: bool = True):
    from payment.guild_runtime import GuildRuntimeManager

    guild_id = "guild-100"
    group_id = "grp-japan"
    repo = _FakeGuildRepo(
        {
            guild_id: {
                "config": {
                    "active": active,
                    "setupComplete": True,
                },
                "users": {
                    "jaga": {"discordId": "635760265975169044"},
                    "larry": {"discordId": "641546398764105759"},
                    "741": {"discordId": "688994217745580067"},
                },
                "ledgers": {
                    "main": {
                        "name": "server",
                        "isMain": True,
                        "baseCurrency": "HKD",
                        "paymentChannelId": 5001,
                        "logChannelId": 5002,
                        "balances": {"jaga": 0.0, "larry": 0.0, "741": 0.0},
                    },
                    group_id: {
                        "name": "japan",
                        "isMain": False,
                        "baseCurrency": "JPY",
                        "paymentChannelId": 6001,
                        "logChannelId": 6002,
                        "balances": {"jaga": 0.0, "larry": 0.0},
                    },
                },
            }
        }
    )
    runtime_manager = GuildRuntimeManager(firebase_mgr=repo)
    return runtime_manager, repo, guild_id, group_id


def _seed_guild_session(
    store: SessionStore,
    runtime_manager,
    guild_id: str,
    *,
    session_id: str = "sess-guild",
    default_ledger_id: str = "grp-japan",
    channel_id: int = 6001,
    status: str = "READY",
    scopes_override: list[dict] | None = None,
) -> dict:
    guild_state = runtime_manager.get_guild(guild_id)
    scopes = (
        scopes_override
        if scopes_override is not None
        else guild_state.build_scopes_for_discord_user("635760265975169044")
    )
    active_scope = next(
        (s for s in scopes if s["ledgerId"] == default_ledger_id),
        scopes[0],
    )
    doc = store.create_session(
        session_id=session_id,
        discord_info={
            "userId": "635760265975169044",
            "userName": "jaga",
            "channelId": str(channel_id),
            "messageId": "1455212140129685574",
        },
        image_url="https://cdn.discordapp.com/attachments/1/2/receipt.jpg",
        users=list(active_scope["users"]),
        default_payer=active_scope["defaultPayer"],
        title_hint="Tokyo Dinner",
        guild_id=guild_id,
        default_ledger_id=default_ledger_id,
        scopes=scopes,
    )
    if status == "READY":
        doc = store.mark_ready(
            session_id,
            payload={
                "title": "Tokyo Dinner",
                "currency": active_scope["baseCurrency"],
                "serviceChargeDetected": False,
                "items": [{"id": "item_1", "name": "Ramen", "price": 100.0}],
            },
            llm_meta={
                "provider": "gemini",
                "model": "gemini-3.5-flash-lite",
                "reasoningEffort": "low",
                "latencyMs": 900,
            },
        )
    return doc


def test_process_receipt_session_falls_back_to_default_scope_base_currency():
    async def _run():
        store, _, _ = _make_store()
        bus = SessionEventBus()
        scopes = [
            {
                "ledgerId": "main",
                "name": "server",
                "isMain": True,
                "baseCurrency": "HKD",
                "users": ["jaga", "larry", "741"],
                "defaultPayer": "jaga",
            },
            {
                "ledgerId": "grp-japan",
                "name": "japan",
                "isMain": False,
                "baseCurrency": "JPY",
                "users": ["jaga", "larry"],
                "defaultPayer": "jaga",
            },
        ]
        doc = await create_receipt_session(
            store,
            bus,
            discord_info={
                "userId": "635760265975169044",
                "userName": "jaga",
                "channelId": "6001",
                "messageId": "222",
            },
            image_url="https://cdn.discordapp.com/attachments/receipt.png",
            users=["jaga", "larry"],
            default_payer="jaga",
            title_hint="Shibuya Izakaya",
            guild_id="guild-100",
            default_ledger_id="grp-japan",
            scopes=scopes,
        )
        session_id = doc["sessionId"]

        class FakeResponse:
            content = b"img-bytes"
            headers = {"content-type": "image/jpeg"}

            def raise_for_status(self):
                return None

        class FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def get(self, url: str):
                return FakeResponse()

        async def extractor_with_unsupported_currency(image_bytes: bytes, mime_type: str):
            return ExtractionResult(
                extraction=ReceiptExtraction(
                    title="Izakaya",
                    currency="XYZ",
                    service_charge_detected=False,
                    items=[ExtractedItem(id="item_1", name="Yakitori", price=1200.0)],
                ),
                provider="gemini",
                model="gemini-3.5-flash-lite",
                reasoning_effort=None,
                latency_ms=400,
            )

        await process_receipt_session(
            session_id=session_id,
            image_url="https://cdn.discordapp.com/attachments/receipt.png",
            attachment_content_type="image/jpeg",
            title_hint="Shibuya Izakaya",
            store=store,
            event_bus=bus,
            extractor=extractor_with_unsupported_currency,
            http_client_factory=FakeAsyncClient,
        )

        stored = store.get_session(session_id)
        assert stored["status"] == "READY"
        assert stored["payload"]["currency"] == "JPY"

        # Explicit fallback_currency parameter takes precedence when LLM omits currency
        doc2 = await create_receipt_session(
            store,
            bus,
            discord_info={
                "userId": "635760265975169044",
                "userName": "jaga",
                "channelId": "6001",
                "messageId": "223",
            },
            image_url="https://cdn.discordapp.com/attachments/receipt2.png",
            users=["jaga", "larry"],
            default_payer="jaga",
            title_hint="Cafe",
        )

        async def extractor_omitting_currency(image_bytes: bytes, mime_type: str):
            return SimpleNamespace(
                extraction=SimpleNamespace(
                    title="Cafe",
                    currency=None,
                    service_charge_detected=False,
                    items=[SimpleNamespace(id="item_1", name="Coffee", price=5.0)],
                ),
                provider="gemini",
                model="gemini-3.5-flash-lite",
                reasoning_effort=None,
                latency_ms=250,
            )

        await process_receipt_session(
            session_id=doc2["sessionId"],
            image_url="https://cdn.discordapp.com/attachments/receipt2.png",
            attachment_content_type="image/jpeg",
            title_hint="Cafe",
            store=store,
            event_bus=bus,
            extractor=extractor_omitting_currency,
            http_client_factory=FakeAsyncClient,
            fallback_currency="USD",
        )
        stored2 = store.get_session(doc2["sessionId"])
        assert stored2["status"] == "READY"
        assert stored2["payload"]["currency"] == "USD"

    asyncio.run(_run())


def test_submit_runtime_manager_rejects_tampered_ledger_deleted_group_and_removed_uploader():
    store, _, _ = _make_store()
    bus = SessionEventBus()
    rm, _, guild_id, group_id = _make_multi_guild_runtime(active=True)

    try:
        # 1) Tampered ledgerId not in session["scopes"] -> 400 + revert to READY
        _seed_guild_session(
            store,
            rm,
            guild_id,
            session_id="sess-tampered",
            default_ledger_id="main",
            scopes_override=[
                {
                    "ledgerId": "main",
                    "name": "server",
                    "isMain": True,
                    "baseCurrency": "HKD",
                    "users": ["jaga", "larry", "741"],
                    "defaultPayer": "jaga",
                }
            ],
        )

        # 2) Deleted group ledger -> 400 + revert to READY
        _seed_guild_session(
            store,
            rm,
            guild_id,
            session_id="sess-deleted-grp",
            default_ledger_id=group_id,
        )

        # 3) Uploader removed from custom group mid-session -> 400 + revert to READY
        _seed_guild_session(
            store,
            rm,
            guild_id,
            session_id="sess-removed-uploader",
            default_ledger_id=group_id,
        )

        backend.configure_app(
            backend.app,
            bot=None,
            store=store,
            event_bus=bus,
            runtime_manager=rm,
        )

        with TestClient(backend.app) as client:
            r_tampered = client.post(
                "/api/submit",
                json={
                    "sessionId": "sess-tampered",
                    "ledgerId": group_id,
                    "payer": "jaga",
                    "title": "Dinner",
                    "currency": "JPY",
                    "serviceCharge": False,
                    "items": [{"name": "Ramen", "price": 500.0, "owners": ["larry"]}],
                },
            )
            assert r_tampered.status_code == 400
            assert store.get_session("sess-tampered")["status"] == "READY"

            # Remove uploader "jaga" from japan mid-session
            ok, msg = rm.leave_group(
                guild_id,
                group_id,
                "jaga",
                datetime(2026, 12, 25, 14, 5, 0, tzinfo=timezone.utc),
            )
            assert ok, msg

            r_removed = client.post(
                "/api/submit",
                json={
                    "sessionId": "sess-removed-uploader",
                    "ledgerId": group_id,
                    "payer": "larry",
                    "title": "Dinner",
                    "currency": "JPY",
                    "serviceCharge": False,
                    "items": [{"name": "Ramen", "price": 500.0, "owners": ["larry"]}],
                },
            )
            assert r_removed.status_code == 400
            assert store.get_session("sess-removed-uploader")["status"] == "READY"

            # Delete japan group completely
            ok_del, msg_del = rm.delete_group(guild_id, group_id)
            assert ok_del, msg_del

            r_deleted = client.post(
                "/api/submit",
                json={
                    "sessionId": "sess-deleted-grp",
                    "ledgerId": group_id,
                    "payer": "jaga",
                    "title": "Dinner",
                    "currency": "JPY",
                    "serviceCharge": False,
                    "items": [{"name": "Ramen", "price": 500.0, "owners": ["larry"]}],
                },
            )
            assert r_deleted.status_code == 400
            assert store.get_session("sess-deleted-grp")["status"] == "READY"
    finally:
        rm.stop_worker(timeout=2.0)
        backend.configure_app(backend.app)


def test_submit_runtime_manager_paused_guild_returns_409_reverts_claim_and_retries_after_resume():
    store, _, _ = _make_store()
    bus = SessionEventBus()
    rm, _, guild_id, group_id = _make_multi_guild_runtime(active=False)
    _seed_guild_session(
        store,
        rm,
        guild_id,
        session_id="sess-paused",
        default_ledger_id=group_id,
    )

    orig_msg = FakeDiscordMessage(msg_id=1455212140129685574)
    pay_ch = FakeDiscordChannel(6001, original_message=orig_msg)
    grp_log_ch = FakeDiscordChannel(6002)
    bot = FakeDiscordBot({6001: pay_ch, 6002: grp_log_ch})

    backend.configure_app(
        backend.app,
        bot=bot,
        store=store,
        event_bus=bus,
        runtime_manager=rm,
    )
    payload = {
        "sessionId": "sess-paused",
        "ledgerId": group_id,
        "payer": "jaga",
        "title": "Ramen",
        "currency": "JPY",
        "serviceCharge": False,
        "items": [{"name": "Ramen", "price": 1000.0, "owners": ["larry"]}],
    }

    try:
        with TestClient(backend.app) as client:
            r409 = client.post("/api/submit", json=payload)
            assert r409.status_code == 409
            assert "paused" in r409.json()["detail"].lower()
            assert "!switch" in r409.json()["detail"]
            # Claim reverted so session remains retryable
            assert store.get_session("sess-paused")["status"] == "READY"
            assert rm.get_guild(guild_id).get_ledger(group_id).records == {
                "jaga": 0.0,
                "larry": 0.0,
            }

            # Resume guild with toggle_active -> retry succeeds!
            new_active = rm.toggle_active(
                guild_id, datetime(2026, 12, 25, 14, 6, 0, tzinfo=timezone.utc)
            )
            assert new_active is True

            r200 = client.post("/api/submit", json=payload)
            assert r200.status_code == 200
            data = r200.json()
            assert data["status"] == "SUBMITTED"
            assert data["submittedResult"]["ledgerId"] == group_id
            assert data["submittedResult"]["baseCurrency"] == "JPY"
            assert rm.get_guild(guild_id).get_ledger(group_id).records == {
                "jaga": 1000.0,
                "larry": -1000.0,
            }
    finally:
        rm.stop_worker(timeout=2.0)
        backend.configure_app(backend.app)


def test_submit_runtime_manager_group_converts_currency_routes_logs_and_returns_metadata(
    monkeypatch,
):
    store, _, _ = _make_store()
    bus = SessionEventBus()
    rm, repo, guild_id, group_id = _make_multi_guild_runtime(active=True)
    _seed_guild_session(
        store,
        rm,
        guild_id,
        session_id="sess-japan-fx",
        default_ledger_id=group_id,
        channel_id=6001,
    )

    orig_msg = FakeDiscordMessage(msg_id=1455212140129685574)
    main_pay_ch = FakeDiscordChannel(5001)
    main_log_ch = FakeDiscordChannel(5002)
    grp_pay_ch = FakeDiscordChannel(6001, original_message=orig_msg)
    grp_log_ch = FakeDiscordChannel(6002)
    bot = FakeDiscordBot(
        {
            5001: main_pay_ch,
            5002: main_log_ch,
            6001: grp_pay_ch,
            6002: grp_log_ch,
        }
    )

    fx_calls: list[tuple[str, float, str]] = []

    def fake_exchange(from_cur: str, amount: float, *, to_cur: str = "HKD"):
        fx_calls.append((from_cur, amount, to_cur))
        assert from_cur == "HKD"
        assert to_cur == "JPY"
        return amount * 20.0, 20.0

    monkeypatch.setattr(session_service, "exchange_currency", fake_exchange)

    backend.configure_app(
        backend.app,
        bot=bot,
        store=store,
        event_bus=bus,
        runtime_manager=rm,
    )

    try:
        with TestClient(backend.app) as client:
            resp = client.post(
                "/api/submit",
                json={
                    "sessionId": "sess-japan-fx",
                    "ledgerId": group_id,
                    "payer": "jaga",
                    "title": "Airport Express",
                    "currency": "HKD",
                    "serviceCharge": False,
                    "items": [
                        {"name": "Ticket", "price": 100.0, "owners": ["larry"]},
                    ],
                },
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "SUBMITTED"
            sr = body["submittedResult"]
            assert sr["ledgerId"] == group_id
            assert sr["ledgerName"] == "japan"
            assert sr["baseCurrency"] == "JPY"
            assert sr["currency"] == "HKD"
            assert sr["exchangeRate"] == 20.0
            assert sr["records"] == [{"debtor": "larry", "amount": 2000.0}]

            # FX called with to_cur="JPY"
            assert fx_calls == [("HKD", 1.0, "JPY")]

            # Group ledger updated; main ledger untouched
            guild_state = rm.get_guild(guild_id)
            assert guild_state.get_ledger(group_id).records == {
                "jaga": 2000.0,
                "larry": -2000.0,
            }
            assert guild_state.main_ledger.records == {
                "jaga": 0.0,
                "larry": 0.0,
                "741": 0.0,
            }

            # Audit log sent to group's log channel (6002), NOT main log channel (5002)
            assert len(main_log_ch.sent) == 0
            assert len(grp_log_ch.sent) == 1
            audit_line = grp_log_ch.sent[0]["content"]
            assert audit_line.startswith("[japan] ")
            assert "larry owe jaga $2000.0 JPY" in audit_line
            assert "[HKD(1) -> JPY(20.0)]" in audit_line

            # write_guild_log called with group metadata & currency
            assert len(repo.guild_logs) == 1
            glog = repo.guild_logs[0]
            assert glog["guild_id"] == guild_id
            assert glog["log_type"] == "payment"
            assert glog["ledger_id"] == group_id
            assert glog["ledger_name"] == "japan"
            assert glog["kwargs"]["currency"] == "JPY"
            assert glog["kwargs"]["source_message_id"] == 1455212140129685574
            assert glog["kwargs"]["sessionId"] == "sess-japan-fx"

            # Confirmation embed shows group scope + dynamic mentions
            assert len(orig_msg.replies) == 1
            embed = orig_msg.replies[0]["embed"]
            assert "[japan · JPY]" in embed.title
            assert "<@635760265975169044>" in embed.description
            assert "<@641546398764105759>" in embed.description
    finally:
        rm.stop_worker(timeout=2.0)
        backend.configure_app(backend.app)


def test_backend_lifespan_stops_configured_runtime_manager():
    stop_calls = 0

    class FakeRuntimeManager:
        def stop_worker(self):
            nonlocal stop_calls
            stop_calls += 1

    store, _, _ = _make_store()
    bus = SessionEventBus()
    backend.configure_app(
        backend.app,
        bot=None,
        store=store,
        event_bus=bus,
        runtime_manager=FakeRuntimeManager(),
    )
    try:
        with TestClient(backend.app) as client:
            assert client.get("/keep_alive").status_code == 200
            assert stop_calls == 0
        assert stop_calls == 1
    finally:
        backend.configure_app(backend.app)


def test_submit_runtime_manager_wires_undo_validator_guard(monkeypatch):
    import payment.pipeline as pipeline_mod

    async def _run():
        FakeUndoView.instances.clear()
        store, _, _ = _make_store()
        bus = SessionEventBus()
        rm, _, guild_id, group_id = _make_multi_guild_runtime(active=True)
        _seed_guild_session(
            store,
            rm,
            guild_id,
            session_id="sess-undo-guard",
            default_ledger_id=group_id,
            channel_id=6001,
        )

        orig_msg = FakeDiscordMessage(msg_id=1455212140129685574)
        grp_pay_ch = FakeDiscordChannel(6001, original_message=orig_msg)
        grp_log_ch = FakeDiscordChannel(6002)
        bot = FakeDiscordBot({6001: grp_pay_ch, 6002: grp_log_ch})

        orig_pipeline_cls = pipeline_mod.PaymentPipeline

        def _pipeline_with_fake_undo(*args, **kwargs):
            kwargs.setdefault("undo_view_cls", FakeUndoView)
            return orig_pipeline_cls(*args, **kwargs)

        monkeypatch.setattr(session_service, "PaymentPipeline", _pipeline_with_fake_undo)

        try:
            result = await submit_session(
                {
                    "sessionId": "sess-undo-guard",
                    "ledgerId": group_id,
                    "payer": "jaga",
                    "title": "Izakaya",
                    "currency": "JPY",
                    "serviceCharge": False,
                    "items": [{"name": "Ramen", "price": 800.0, "owners": ["larry"]}],
                },
                bot,
                store,
                bus,
                runtime_manager=rm,
            )
            assert result["status"] == "SUBMITTED"
            assert len(FakeUndoView.instances) == 1
            undo_view = FakeUndoView.instances[0]

            # Remove group from GuildState post-confirmation to simulate deletion
            rm.get_guild(guild_id).groups.pop(group_id, None)

            undo_view.trigger_undo(user_name="jaga")
            await _drain_background_tasks()

            assert len(undo_view.message.replies) == 1
            assert "cannot undo" in undo_view.message.replies[0]["content"].lower()
        finally:
            rm.stop_worker(timeout=2.0)

    asyncio.run(_run())


def test_submit_session_fallback_uses_get_runtime_manager_and_dead_pipeline_removed(monkeypatch):
    import payment.payment_logic as pl

    with pytest.raises(RuntimeError):
        session_service._resolve_payment_pipeline(None, None)

    async def _run():
        FakeUndoView.instances.clear()
        store, _, _ = _make_store()
        bus = SessionEventBus()
        rm, repo, guild_id, group_id = _make_multi_guild_runtime(active=True)
        # Seed session in a non-payment channel (9999) to also verify channel_label == "others"
        _seed_guild_session(
            store,
            rm,
            guild_id,
            session_id="sess-fallback-rm",
            default_ledger_id="main",
            channel_id=9999,
        )

        orig_msg = FakeDiscordMessage(msg_id=1455212140129685574)
        other_ch = FakeDiscordChannel(9999, original_message=orig_msg)
        main_log_ch = FakeDiscordChannel(5002)
        bot = FakeDiscordBot({9999: other_ch, 5002: main_log_ch})

        prev_rm = pl._runtime_manager
        pl.set_runtime_manager(rm)
        try:
            result = await submit_session(
                {
                    "sessionId": "sess-fallback-rm",
                    "ledgerId": "main",
                    "payer": "jaga",
                    "title": "Fallback Test",
                    "currency": "HKD",
                    "serviceCharge": False,
                    "items": [{"name": "Coffee", "price": 40.0, "owners": ["larry"]}],
                },
                bot,
                store,
                bus,
                # runtime_manager, payment_pipeline, payment_ops ALL None -> calls get_runtime_manager()
            )
            assert result["status"] == "SUBMITTED"
            assert rm.get_guild(guild_id).main_ledger.records["jaga"] == 40.0
            assert repo.guild_logs[-1]["channel_label"] == "others"
        finally:
            pl.set_runtime_manager(prev_rm)
            rm.stop_worker(timeout=2.0)

    asyncio.run(_run())


def test_submit_validation_guards_setup_incomplete_missing_userid_and_malformed_scopes():
    store, collection, _ = _make_store()
    bus = SessionEventBus()
    rm, repo, guild_id, group_id = _make_multi_guild_runtime(active=True)
    backend.configure_app(
        backend.app,
        bot=FakeDiscordBot({}),
        store=store,
        event_bus=bus,
        runtime_manager=rm,
    )

    try:
        with TestClient(backend.app) as client:
            # 1. Missing userId on a custom group session -> fail closed with 400 + claim reverted
            _seed_guild_session(
                store,
                rm,
                guild_id,
                session_id="sess-no-uid",
                default_ledger_id=group_id,
            )
            collection._docs["sess-no-uid"]["discordInfo"].pop("userId", None)

            r_uid = client.post(
                "/api/submit",
                json={
                    "sessionId": "sess-no-uid",
                    "ledgerId": group_id,
                    "payer": "jaga",
                    "title": "No UID",
                    "currency": "JPY",
                    "serviceCharge": False,
                    "items": [{"name": "Ramen", "price": 500.0, "owners": ["larry"]}],
                },
            )
            assert r_uid.status_code == 400
            assert "no longer a member" in r_uid.json()["detail"].lower()
            assert store.get_session("sess-no-uid")["status"] == "READY"

            # 2. Malformed non-list scopes -> 400 + claim reverted
            _seed_guild_session(
                store,
                rm,
                guild_id,
                session_id="sess-bad-scopes",
                default_ledger_id="main",
            )
            collection._docs["sess-bad-scopes"]["scopes"] = "not-a-list"

            r_scopes = client.post(
                "/api/submit",
                json={
                    "sessionId": "sess-bad-scopes",
                    "ledgerId": "main",
                    "payer": "jaga",
                    "title": "Bad Scopes",
                    "currency": "HKD",
                    "serviceCharge": False,
                    "items": [{"name": "Tea", "price": 20.0, "owners": ["larry"]}],
                },
            )
            assert r_scopes.status_code == 400
            assert "malformed" in r_scopes.json()["detail"].lower()
            assert store.get_session("sess-bad-scopes")["status"] == "READY"

            # 3. Guild with setup_complete=False -> 400 + claim reverted
            _seed_guild_session(
                store,
                rm,
                guild_id,
                session_id="sess-unconfigured",
                default_ledger_id="main",
            )
            rm.get_guild(guild_id).setup_complete = False

            r_setup = client.post(
                "/api/submit",
                json={
                    "sessionId": "sess-unconfigured",
                    "ledgerId": "main",
                    "payer": "jaga",
                    "title": "Unconfigured",
                    "currency": "HKD",
                    "serviceCharge": False,
                    "items": [{"name": "Tea", "price": 20.0, "owners": ["larry"]}],
                },
            )
            assert r_setup.status_code == 400
            assert "!setup" in r_setup.json()["detail"].lower()
            assert store.get_session("sess-unconfigured")["status"] == "READY"
    finally:
        rm.stop_worker(timeout=2.0)
        backend.configure_app(backend.app)



