import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from constants import LOG_CHANNEL_ID, PAYMENT_CHANNEL_ID
from llm.models import ExtractedItem, ExtractionResult, LLMError, ReceiptExtraction
from payment.models import ExecutionResult
from session_service import (
    MAX_BATCH_ENTRIES,
    MAX_DISCORD_ATTACHMENT_BYTES,
    MAX_UPLOAD_IMAGE_BYTES,
    MAX_UPLOADS_PER_SESSION,
    ExchangeRateError,
    UploadBuffer,
    create_quick_web_session,
    default_upload_buffer,
    parse_session_receipt,
    submit_batch_session,
)
from session_store import (
    SessionConflictError,
    SessionEventBus,
    SessionStore,
)
from split_math import SplitValidationError
from test_backend_sessions import (
    FakeDiscordBot,
    FakeDiscordChannel,
    FakeDiscordMessage,
    FakeUndoView,
    _drain_background_tasks,
    _make_payment_ops,
)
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


def _make_quick_web_session(
    store: SessionStore,
    *,
    users: list[str] | None = None,
    default_payer: str = "alice",
    base_currency: str = "HKD",
    ledger_id: str = "main",
) -> dict:
    user_list = users or ["alice", "bob", "charlie"]
    return create_quick_web_session(
        store,
        discord_info={
            "userId": "635760265975169044",
            "userName": default_payer,
            "channelId": str(PAYMENT_CHANNEL_ID),
            "messageId": "1455212140129685574",
        },
        users=user_list,
        default_payer=default_payer,
        guild_id="999888777",
        default_ledger_id=ledger_id,
        scopes=[
            {
                "ledgerId": ledger_id,
                "name": "server" if ledger_id == "main" else "japan",
                "isMain": ledger_id == "main",
                "baseCurrency": base_currency,
                "users": list(user_list),
                "defaultPayer": default_payer,
            }
        ],
    )


def test_quick_web_constants_and_default_buffer():
    assert MAX_BATCH_ENTRIES == 15
    assert MAX_UPLOAD_IMAGE_BYTES == 10 * 1024 * 1024
    assert MAX_UPLOADS_PER_SESSION == 5
    assert MAX_DISCORD_ATTACHMENT_BYTES == 8 * 1024 * 1024
    assert isinstance(default_upload_buffer, UploadBuffer)


def test_upload_buffer_bounds_eviction_and_pruning():
    now = [1000.0]
    buf = UploadBuffer(max_per_session=MAX_UPLOADS_PER_SESSION, clock=lambda: now[0])

    # Put 6 uploads for sess-a -> oldest ("u1") is evicted, keeping max 5
    for i in range(1, 7):
        now[0] += 10.0
        buf.put("sess-a", f"u{i}", f"r{i}.jpg", "image/jpeg", f"bytes-{i}".encode())

    kept = buf.get_many("sess-a", ["u1", "u2", "u3", "u4", "u5", "u6", "u2"])
    assert [entry.upload_id for entry in kept] == ["u2", "u3", "u4", "u5", "u6"]
    assert kept[0].filename == "r2.jpg"
    assert kept[0].data == b"bytes-2"

    # Put an upload for sess-b later
    now[0] += 100.0
    buf.put("sess-b", "b1", "b1.png", "image/png", b"png-data")

    # Advance clock so sess-a entries expire (created at 1020..1060) while sess-b (1160) stays fresh
    now[0] = 1060.0 + 7200.0
    pruned = buf.prune_expired(7200.0)
    assert pruned == 5
    assert buf.get_many("sess-a", ["u2", "u6"]) == []
    assert [entry.upload_id for entry in buf.get_many("sess-b", ["b1"])] == ["b1"]

    # clear_session empties sess-b
    buf.clear_session("sess-b")
    assert buf.get_many("sess-b", ["b1"]) == []


def test_create_quick_web_session_sync_and_background_flush():
    # Works outside an event loop without raising RuntimeError
    store_sync, collection_sync, _ = _make_store()
    doc_sync = _make_quick_web_session(store_sync)
    assert doc_sync["status"] == "READY"
    assert doc_sync["mode"] == "quick_web"
    assert collection_sync._docs == {}

    # Inside an event loop, schedules background flush without awaiting Firestore
    async def _run():
        store, collection, _ = _make_store()
        doc = _make_quick_web_session(store)
        sid = doc["sessionId"]
        assert collection._docs == {}
        assert store.get_cached_session(sid)["mode"] == "quick_web"

        # Let background flush task finish
        await _drain_background_tasks()
        assert sid in collection._docs
        assert collection._docs[sid]["status"] == "READY"

    asyncio.run(_run())


def test_parse_session_receipt_success_error_and_post_submit_no_leak():
    async def _run():
        store, _, _ = _make_store()
        buf = UploadBuffer()
        doc = _make_quick_web_session(store, base_currency="JPY", ledger_id="grp_japan")
        sid = doc["sessionId"]

        # 1) Success stores image in UploadBuffer and falls back to scope currency when LLM currency unsupported
        async def ok_extractor(image_bytes: bytes, mime_type: str):
            return ExtractionResult(
                extraction=ReceiptExtraction(
                    title="Ichiran Ramen",
                    currency="ZZZ",
                    service_charge_detected=True,
                    items=[
                        ExtractedItem(id="item_1", name="Ramen", price=980.0),
                        ExtractedItem(id="", name="Egg", price=120.0),
                    ],
                ),
                provider="gemini",
                model="gemini-3.5-flash-lite",
                reasoning_effort="low",
                latency_ms=420,
            )

        res_ok = await parse_session_receipt(
            sid,
            b"\xff\xd8\xffjpeg-data",
            "image/jpeg; charset=binary",
            "../weird path/my receipt.jpg",
            store,
            buf,
            extractor=ok_extractor,
        )
        assert res_ok["parsed"] is True
        assert res_ok["uploadId"]
        assert res_ok["title"] == "Ichiran Ramen"
        assert res_ok["currency"] == "JPY"
        assert res_ok["serviceChargeDetected"] is True
        assert res_ok["items"] == [
            {"id": "item_1", "name": "Ramen", "price": 980.0},
            {"id": "item_2", "name": "Egg", "price": 120.0},
        ]
        stored_uploads = buf.get_many(sid, [res_ok["uploadId"]])
        assert len(stored_uploads) == 1
        assert stored_uploads[0].data == b"\xff\xd8\xffjpeg-data"
        assert ".." not in stored_uploads[0].filename
        assert "/" not in stored_uploads[0].filename

        # 2) Vision LLM error returns parsed=False + sanitized error, while still retaining image
        async def failing_extractor(image_bytes: bytes, mime_type: str):
            raise LLMError("401 failed with key=AIzaSySuperSecretKey1234567890")

        res_err = await parse_session_receipt(
            sid,
            b"\x89PNGmanual-photo",
            "image/png",
            "manual.png",
            store,
            buf,
            extractor=failing_extractor,
        )
        assert res_err["parsed"] is False
        assert res_err["uploadId"]
        assert "AIzaSy" not in res_err["error"]
        assert len(buf.get_many(sid, [res_err["uploadId"]])) == 1

        # 3) Post-submit leak guard (Review Focus #5): session becomes SUBMITTED while extractor awaits
        buf.clear_session(sid)
        extractor_started = asyncio.Event()
        release_extractor = asyncio.Event()

        async def slow_extractor(image_bytes: bytes, mime_type: str):
            extractor_started.set()
            await release_extractor.wait()
            return ExtractionResult(
                extraction=ReceiptExtraction(
                    title="Late",
                    currency="JPY",
                    service_charge_detected=False,
                    items=[ExtractedItem(id="item_1", name="Tea", price=200.0)],
                ),
                provider="gemini",
                model="gemini-3.5-flash-lite",
                reasoning_effort=None,
                latency_ms=100,
            )

        parse_task = asyncio.create_task(
            parse_session_receipt(
                sid,
                b"late-bytes-should-not-leak",
                "image/jpeg",
                "late.jpg",
                store,
                buf,
                extractor=slow_extractor,
            )
        )
        await extractor_started.wait()
        store.claim_for_submit(sid)
        store.mark_submitted(sid, submitted_result={"mode": "quick_web", "entries": []})
        release_extractor.set()

        late_res = await parse_task
        assert buf.get_many(sid, [late_res["uploadId"]]) == []
        assert sid not in buf._sessions

        # Calling parse_session_receipt on already-submitted session raises SessionConflictError
        with pytest.raises(SessionConflictError):
            await parse_session_receipt(
                sid,
                b"after-submit",
                "image/jpeg",
                "after.jpg",
                store,
                buf,
                extractor=ok_extractor,
            )

    asyncio.run(_run())


def test_submit_batch_session_mixed_owe_and_payback_dedup_fx_and_attachments():
    async def _run():
        FakeUndoView.instances.clear()
        store, _, _ = _make_store()
        bus = SessionEventBus()
        buf = UploadBuffer()
        doc = _make_quick_web_session(store, users=["alice", "bob", "charlie"], default_payer="alice")
        sid = doc["sessionId"]

        buf.put(sid, "up-1", "dinner.jpg", "image/jpeg", b"fake-jpeg-bytes")

        orig_msg = FakeDiscordMessage(msg_id=1455212140129685574)
        payment_ch = FakeDiscordChannel(PAYMENT_CHANNEL_ID, original_message=orig_msg)
        log_ch = FakeDiscordChannel(LOG_CHANNEL_ID)
        bot = FakeDiscordBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})

        fx_calls: list[tuple[str, float]] = []

        def fake_exchange(from_cur: str, amount: float):
            fx_calls.append((from_cur, amount))
            return amount * 0.05, 0.05

        ops, _ = _make_payment_ops(rate=0.05, users=["alice", "bob", "charlie"])
        ops.exchange_currency = fake_exchange

        recorded_calls: list[dict] = []

        class SpyPipeline:
            users = ["alice", "bob", "charlie"]
            exchange_fn = staticmethod(fake_exchange)

            async def execute_batch(self, prepared, meta, **kwargs):
                recorded_calls.append(
                    {"prepared": list(prepared), "meta": meta, "kwargs": dict(kwargs)}
                )
                if kwargs.get("on_applied"):
                    kwargs["on_applied"]()
                return ExecutionResult(applied=[], warnings=[], undo_task=None)

        body = {
            "sessionId": sid,
            "entries": [
                {
                    "type": "owe",
                    "payer": "alice",
                    "title": "   ",  # Empty title must stay "" (NOT "receipt split")
                    "currency": "JPY",
                    "serviceCharge": True,
                    "items": [
                        {"name": "Ramen", "price": "1000+200", "owners": ["alice", "bob"]},
                    ],
                    "uploadId": "up-1",
                },
                {
                    "type": "owe",
                    "payer": "bob",
                    "title": "Drinks",
                    "currency": "JPY",
                    "serviceCharge": False,
                    "items": [
                        {"name": "Beer", "price": 400.0, "owners": ["charlie"]},
                    ],
                },
                {
                    "type": "payback",
                    "payers": ["bob", "charlie"],
                    "payee": "alice",
                    "amount": "25*2",
                    "currency": "HKD",
                    "serviceCharge": False,
                    "reason": "Cash settled",
                },
            ],
        }

        res = await submit_batch_session(
            body,
            bot,
            store,
            bus,
            upload_buffer=buf,
            payment_pipeline=SpyPipeline(),
        )

        # FX fetched ONLY ONCE for JPY across the two JPY owe entries
        assert fx_calls == [("JPY", 1.0)]

        assert len(recorded_calls) == 1
        prepared = recorded_calls[0]["prepared"]
        meta = recorded_calls[0]["meta"]
        exec_kwargs = recorded_calls[0]["kwargs"]

        assert exec_kwargs.get("background_audit_log") is True
        assert meta.embed_files == (("dinner.jpg", b"fake-jpeg-bytes"),)

        # 3 prepared payments: owe #1 (bob -> alice), owe #2 (charlie -> bob), payback (alice <- bob,charlie)
        assert len(prepared) == 3

        # Entry 1: empty owe title produces reason_text == "" (NOT "receipt split")
        p0 = prepared[0]
        assert p0.operation_text == "owe"
        assert p0.payers == "bob"
        assert p0.payees == "alice"
        assert p0.actual_amount == 33.0  # (1200 / 2) * 1.1 * 0.05
        assert p0.reason_text == ""
        assert "receipt split" not in p0.log_content.lower()

        # Entry 2: second JPY owe
        p1 = prepared[1]
        assert p1.operation_text == "owe"
        assert p1.payers == "charlie"
        assert p1.payees == "bob"
        assert p1.actual_amount == 20.0  # 400 * 0.05
        assert p1.reason_text == " (Drinks)"

        # Entry 3: payback direction swapped (payers=payee, payees="bob,charlie")
        p2 = prepared[2]
        assert p2.operation_text == "pay back"
        assert p2.payers == "alice"
        assert p2.payees == "bob,charlie"
        assert p2.actual_amount == 50.0
        assert p2.reason_text == " (Cash settled)"
        assert "bob,charlie pay back alice $50.0 (Cash settled)" in p2.log_content

        # UploadBuffer cleared for session
        assert buf.get_many(sid, ["up-1"]) == []

        # Session marked SUBMITTED with submittedResult["mode"] == "quick_web"
        assert res["status"] == "SUBMITTED"
        assert res["submittedResult"]["mode"] == "quick_web"
        assert len(res["submittedResult"]["entries"]) == 3
        assert store.get_session(sid)["status"] == "SUBMITTED"

    asyncio.run(_run())


def test_submit_batch_session_validation_errors_and_8mib_attachment_budget():
    async def _run():
        store, _, _ = _make_store()
        bus = SessionEventBus()
        buf = UploadBuffer()

        # 1) Rejects mode == "receipt" session with SplitValidationError and reverts claim
        store.create_session(
            session_id="receipt-sess",
            discord_info={
                "userId": "635760265975169044",
                "userName": "alice",
                "channelId": str(PAYMENT_CHANNEL_ID),
                "messageId": "111",
            },
            image_url="https://cdn.discordapp.com/attachments/receipt.jpg",
            users=["alice", "bob"],
            default_payer="alice",
            title_hint="Lunch",
        )
        store.mark_ready("receipt-sess", payload={"title": "Lunch", "items": []}, llm_meta={})

        ops, _ = _make_payment_ops(users=["alice", "bob"])

        with pytest.raises(SplitValidationError):
            await submit_batch_session(
                {
                    "sessionId": "receipt-sess",
                    "entries": [
                        {
                            "type": "payback",
                            "payers": ["bob"],
                            "payee": "alice",
                            "amount": 50,
                            "currency": "HKD",
                            "serviceCharge": False,
                        }
                    ],
                },
                None,
                store,
                bus,
                upload_buffer=buf,
                payment_ops=ops,
            )
        assert store.get_session("receipt-sess")["status"] == "READY"

        # Create quick_web session for validation tests
        doc = _make_quick_web_session(store, users=["alice", "bob"], default_payer="alice")
        sid = doc["sessionId"]

        # 2) Empty entries rejected + claim reverted
        with pytest.raises(SplitValidationError):
            await submit_batch_session(
                {"sessionId": sid, "entries": []},
                None,
                store,
                bus,
                upload_buffer=buf,
                payment_ops=ops,
            )
        assert store.get_session(sid)["status"] == "READY"

        # 3) > 15 entries rejected + claim reverted
        too_many = [
            {
                "type": "payback",
                "payers": ["bob"],
                "payee": "alice",
                "amount": 10,
                "currency": "HKD",
                "serviceCharge": False,
            }
            for _ in range(MAX_BATCH_ENTRIES + 1)
        ]
        with pytest.raises(SplitValidationError):
            await submit_batch_session(
                {"sessionId": sid, "entries": too_many},
                None,
                store,
                bus,
                upload_buffer=buf,
                payment_ops=ops,
            )
        assert store.get_session(sid)["status"] == "READY"

        # 4) Self-payback rejected + claim reverted
        with pytest.raises(SplitValidationError):
            await submit_batch_session(
                {
                    "sessionId": sid,
                    "entries": [
                        {
                            "type": "payback",
                            "payers": ["alice"],
                            "payee": "alice",
                            "amount": 50,
                            "currency": "HKD",
                            "serviceCharge": False,
                        }
                    ],
                },
                None,
                store,
                bus,
                upload_buffer=buf,
                payment_ops=ops,
            )
        assert store.get_session(sid)["status"] == "READY"

        # 5) ExchangeRateError reverts SUBMITTING claim
        def broken_exchange(from_cur: str, amount: float):
            raise RuntimeError("FX API down")

        ops_broken_fx, _ = _make_payment_ops(users=["alice", "bob"])
        ops_broken_fx.exchange_currency = broken_exchange
        with pytest.raises(ExchangeRateError):
            await submit_batch_session(
                {
                    "sessionId": sid,
                    "entries": [
                        {
                            "type": "payback",
                            "payers": ["bob"],
                            "payee": "alice",
                            "amount": 1000,
                            "currency": "JPY",
                            "serviceCharge": False,
                        }
                    ],
                },
                None,
                store,
                bus,
                upload_buffer=buf,
                payment_ops=ops_broken_fx,
            )
        assert store.get_session(sid)["status"] == "READY"

        # 6) 8 MiB attachment budget: two 5 MiB images -> only first attached + warning returned
        five_mib = b"a" * (5 * 1024 * 1024)
        buf.put(sid, "big-1", "r1.jpg", "image/jpeg", five_mib)
        buf.put(sid, "big-2", "r2.jpg", "image/jpeg", five_mib)

        captured_meta = []

        class SpyPipeline:
            users = ["alice", "bob"]
            exchange_fn = staticmethod(ops.exchange_currency)

            async def execute_batch(self, prepared, meta, **kwargs):
                captured_meta.append(meta)
                if kwargs.get("on_applied"):
                    kwargs["on_applied"]()
                return ExecutionResult(applied=[], warnings=[], undo_task=None)

        res = await submit_batch_session(
            {
                "sessionId": sid,
                "entries": [
                    {
                        "type": "owe",
                        "payer": "alice",
                        "title": "Receipt 1",
                        "currency": "HKD",
                        "serviceCharge": False,
                        "items": [{"name": "Item 1", "price": 100, "owners": ["bob"]}],
                        "uploadId": "big-1",
                    },
                    {
                        "type": "owe",
                        "payer": "alice",
                        "title": "Receipt 2",
                        "currency": "HKD",
                        "serviceCharge": False,
                        "items": [{"name": "Item 2", "price": 200, "owners": ["bob"]}],
                        "uploadId": "big-2",
                    },
                ],
            },
            None,
            store,
            bus,
            upload_buffer=buf,
            payment_pipeline=SpyPipeline(),
        )

        assert res["status"] == "SUBMITTED"
        assert len(captured_meta) == 1
        assert captured_meta[0].embed_files == (("r1.jpg", five_mib),)
        assert (
            res["warning"]
            == "Some receipt photos exceeded Discord's attachment size limit and were omitted."
        )
        assert (
            store.get_session(sid)["warning"]
            == "Some receipt photos exceeded Discord's attachment size limit and were omitted."
        )
        assert buf.get_many(sid, ["big-1", "big-2"]) == []

    asyncio.run(_run())


def test_submit_batch_session_real_ledger_balances_and_dedupes_filenames():
    from payment.ledger import PaymentLedger
    from payment.pipeline import PaymentPipeline

    async def _run():
        FakeUndoView.instances.clear()
        store, _, _ = _make_store()
        bus = SessionEventBus()
        buf = UploadBuffer()
        doc = _make_quick_web_session(
            store, users=["alice", "bob", "charlie"], default_payer="alice"
        )
        sid = doc["sessionId"]

        # Two uploads with the exact same basename (common on iOS Safari)
        buf.put(sid, "u1", "image.jpg", "image/jpeg", b"img-1")
        buf.put(sid, "u2", "image.jpg", "image/jpeg", b"img-2")

        written_logs: list[dict] = []

        class FakeRepo:
            def update_payment_list(self, *args, **kwargs):
                return None

            def write_log(self, log_type, channel, entered_by, cmd, timestamp, **kwargs):
                written_logs.append({"cmd": cmd, "kwargs": kwargs})
                return f"log-{len(written_logs)}"

            def update_log(self, doc_ref, **kwargs):
                return None

        ledger = PaymentLedger(
            FakeRepo(), initial_records={"alice": 0.0, "bob": 0.0, "charlie": 0.0}
        )

        sent_files_names: list[str] = []

        class CapturingMessage(FakeDiscordMessage):
            async def reply(self, content=None, *, view=None, embed=None, files=None):
                if files:
                    sent_files_names.extend(f.filename for f in files)
                return await super().reply(content, view=view, embed=embed)

        orig_msg = CapturingMessage(msg_id=1455212140129685574)
        payment_ch = FakeDiscordChannel(PAYMENT_CHANNEL_ID, original_message=orig_msg)
        log_ch = FakeDiscordChannel(LOG_CHANNEL_ID)
        bot = FakeDiscordBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})

        pipeline = PaymentPipeline(
            ledger,
            FakeRepo(),
            undo_view_cls=FakeUndoView,
        )

        res = await submit_batch_session(
            {
                "sessionId": sid,
                "entries": [
                    {
                        "type": "owe",
                        "payer": "alice",
                        "title": "Dinner",
                        "currency": "HKD",
                        "serviceCharge": False,
                        "items": [
                            {"name": "Hotpot", "price": 300, "owners": ["alice", "bob", "charlie"]},
                        ],
                        "uploadId": "u1",
                    },
                    {
                        "type": "owe",
                        "payer": "alice",
                        "title": "Dessert",
                        "currency": "HKD",
                        "serviceCharge": False,
                        "items": [
                            {"name": "Cake", "price": 60, "owners": ["bob"]},
                        ],
                        "uploadId": "u2",
                    },
                    {
                        "type": "payback",
                        "payers": ["bob", "charlie"],
                        "payee": "alice",
                        "amount": 50,
                        "currency": "HKD",
                        "serviceCharge": False,
                        "reason": "Partial cash",
                    },
                ],
            },
            bot,
            store,
            bus,
            upload_buffer=buf,
            payment_pipeline=pipeline,
        )

        assert res["status"] == "SUBMITTED"
        # Dinner: bob -100, charlie -100, alice +200
        # Dessert: bob -60, alice +60
        # Payback: bob +50, charlie +50, alice -100
        # Net: alice +160, bob -110, charlie -50 (zero-sum!)
        assert ledger.records == {"alice": 160.0, "bob": -110.0, "charlie": -50.0}
        assert sent_files_names == ["image.jpg", "image_2.jpg"]
        # Let background audit log task finish
        FakeUndoView.instances[-1].finish_without_undo()
        await _drain_background_tasks()
        assert len(log_ch.sent) == 4

    asyncio.run(_run())


def test_session_cleanup_loop_prunes_upload_buffer():
    from session_service import session_cleanup_loop

    async def _run():
        store, _, _ = _make_store()
        now = [100.0]
        buf = UploadBuffer(clock=lambda: now[0])
        buf.put("old-sess", "u1", "a.jpg", "image/jpeg", b"old")
        now[0] += 8000.0  # past SESSION_TTL_SECONDS (7200)

        pruned_event = asyncio.Event()
        orig_prune_expired = buf.prune_expired

        def tracked_prune_expired(ttl_seconds: float) -> int:
            count = orig_prune_expired(ttl_seconds)
            pruned_event.set()
            return count

        buf.prune_expired = tracked_prune_expired

        task = asyncio.create_task(
            session_cleanup_loop(store, interval_seconds=3600, upload_buffer=buf)
        )
        await asyncio.wait_for(pruned_event.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert buf.get_many("old-sess", ["u1"]) == []

    asyncio.run(_run())


def test_submit_batch_direct_pm_entries_real_ledger():
    """Verify direct !pm-style entries ('1 owe 2 1', '1,3 owe 2 50', '1 pay back 2 20')."""
    from payment.ledger import PaymentLedger
    from payment.pipeline import PaymentPipeline

    async def _run():
        FakeUndoView.instances.clear()
        store, _, _ = _make_store()
        bus = SessionEventBus()
        buf = UploadBuffer()
        doc = create_quick_web_session(
            store,
            discord_info={
                "userId": "111",
                "userName": "jaga",
                "channelId": str(PAYMENT_CHANNEL_ID),
                "messageId": "1455212140129685575",
            },
            users=["1", "2", "3"],
            default_payer="2",
            guild_id=None,
            default_ledger_id="main",
            scopes=None,
        )
        sid = doc["sessionId"]

        class FakeRepo:
            def save_payment_records(self, *args, **kwargs):
                return None

            def write_log(self, log_type, channel, entered_by, cmd, timestamp, **kwargs):
                return "log-1"

            def update_log(self, doc_ref, **kwargs):
                return None

        ledger = PaymentLedger(FakeRepo(), initial_records={"1": 0.0, "2": 0.0, "3": 0.0})
        orig_msg = FakeDiscordMessage(msg_id=1455212140129685575)
        payment_ch = FakeDiscordChannel(PAYMENT_CHANNEL_ID, original_message=orig_msg)
        log_ch = FakeDiscordChannel(LOG_CHANNEL_ID)
        bot = FakeDiscordBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})
        pipeline = PaymentPipeline(ledger, FakeRepo(), undo_view_cls=FakeUndoView)

        res = await submit_batch_session(
            {
                "sessionId": sid,
                "entries": [
                    {
                        "type": "direct",
                        "operation": "owe",
                        "payers": ["1"],
                        "payee": "2",
                        "amount": "1",
                        "currency": "HKD",
                        "serviceCharge": False,
                        "reason": "gg",
                    },
                    {
                        "type": "direct",
                        "operation": "owe",
                        "payers": ["1", "3"],
                        "payee": "2",
                        "amount": "100/2",
                        "currency": "HKD",
                        "serviceCharge": False,
                        "reason": "dinner",
                    },
                    {
                        "type": "direct",
                        "operation": "payback",
                        "payers": ["1"],
                        "payee": "2",
                        "amount": 20,
                        "currency": "HKD",
                        "serviceCharge": False,
                        "reason": "cash",
                    },
                ],
            },
            bot,
            store,
            bus,
            upload_buffer=buf,
            payment_pipeline=pipeline,
        )

        assert res["status"] == "SUBMITTED"
        # Entry 1: 1 -1, 2 +1
        # Entry 2 (!pm each semantics): 1 -50, 3 -50, 2 +100
        # Entry 3 (pay back): 1 +20, 2 -20
        # Net: 1 = -31, 2 = +81, 3 = -50 (zero-sum)
        assert ledger.records == {"1": -31.0, "2": 81.0, "3": -50.0}
        entries_summary = res["submittedResult"]["entries"]
        assert [e["type"] for e in entries_summary] == ["direct", "direct", "direct"]
        assert [e["operation"] for e in entries_summary] == ["owe", "owe", "payback"]
        assert entries_summary[0]["amount"] == 1.0
        assert entries_summary[1]["payers"] == ["1", "3"]
        assert entries_summary[1]["amount"] == 50.0
        assert entries_summary[2]["amount"] == 20.0
        FakeUndoView.instances[-1].finish_without_undo()
        await _drain_background_tasks()
        assert len(log_ch.sent) == 3
        assert "1 owe 2 $1.0 (gg)" in log_ch.sent[0]["content"]
        assert "1,3 owe 2 $50.0 (dinner)" in log_ch.sent[1]["content"]
        assert "1 pay back 2 $20.0 (cash)" in log_ch.sent[2]["content"]

    asyncio.run(_run())


