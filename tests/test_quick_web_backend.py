from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess

from fastapi.testclient import TestClient
import pytest

import backend
from constants import LOG_CHANNEL_ID, PAYMENT_CHANNEL_ID
from llm.models import ExtractedItem, ExtractionResult, ReceiptExtraction
from session_service import (
    MAX_UPLOAD_IMAGE_BYTES,
    UploadBuffer,
    create_quick_web_session,
)
from session_store import SessionEventBus, SessionStore
from test_backend_sessions import (
    FakeDiscordBot,
    FakeDiscordChannel,
    FakeDiscordMessage,
    FakeUndoView,
    _make_payment_ops,
)
from test_session_store import (
    FakeCollectionReference,
    FakeTransaction,
    MutableClock,
)

MINIMAL_PAY_HTML = (
    "<!doctype html>\n"
    "<html>\n"
    "<head><title>Quick Pay</title></head>\n"
    "<body>\n"
    '<script id="initial-session" type="application/json">'
    "<!--INITIAL_SESSION_JSON--></script>\n"
    "</body>\n"
    "</html>\n"
)

_BOOTSTRAP_SCRIPT_RE = re.compile(
    r'<script id="initial-session" type="application/json">(.*?)</script>',
    re.DOTALL,
)


@pytest.fixture(autouse=True)
def _reset_backend_app():
    yield
    backend.configure_app(backend.app)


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


def _write_pay_html(tmp_path: Path) -> Path:
    pay_html = tmp_path / "pay.html"
    pay_html.write_text(MINIMAL_PAY_HTML, encoding="utf-8")
    return tmp_path


def _extract_bootstrap_raw_and_parsed(html: str) -> tuple[str, dict]:
    match = _BOOTSTRAP_SCRIPT_RE.search(html)
    assert match is not None, f"Could not find #initial-session script in:\n{html}"
    raw_json = match.group(1)
    return raw_json, json.loads(raw_json)


def _seed_quick_web_session(
    store: SessionStore,
    *,
    users: list[str] | None = None,
    default_payer: str = "jaga",
    scope_name: str = "server",
    base_currency: str = "HKD",
    ledger_id: str = "main",
    user_name: str | None = None,
) -> dict:
    user_list = list(users) if users is not None else ["jaga", "larry", "741"]
    return create_quick_web_session(
        store,
        discord_info={
            "userId": "635760265975169044",
            "userName": user_name if user_name is not None else default_payer,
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
                "name": scope_name,
                "isMain": ledger_id == "main",
                "baseCurrency": base_currency,
                "users": list(user_list),
                "defaultPayer": default_payer,
            }
        ],
    )


def _seed_receipt_session(store: SessionStore, session_id: str = "sess-receipt") -> dict:
    return store.create_session(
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
        title_hint="Ichiran Ramen",
        status="READY",
        mode="receipt",
    )


def test_pay_page_inlines_cached_session_and_sets_no_store(tmp_path, monkeypatch):
    store, collection, _ = _make_store()
    bus = SessionEventBus()
    doc = _seed_quick_web_session(store)
    sid = doc["sessionId"]
    # Deferred quick_web session is only in memory cache, not yet in Firestore
    assert collection._docs == {}

    frontend_dir = _write_pay_html(tmp_path)
    backend.configure_app(
        backend.app,
        bot=None,
        store=store,
        event_bus=bus,
        payment_ops=_make_payment_ops()[0],
        frontend_dir=frontend_dir,
    )

    # Warm cache hit must not even call store.get_session (or asyncio.to_thread)
    original_get_session = store.get_session
    get_session_calls: list[str] = []

    def tracking_get_session(session_id: str) -> dict:
        get_session_calls.append(session_id)
        return original_get_session(session_id)

    monkeypatch.setattr(store, "get_session", tracking_get_session)

    with TestClient(backend.app) as client:
        resp = client.get(f"/pay/{sid}")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["content-type"].startswith("text/html")
        assert get_session_calls == []

        _, boot = _extract_bootstrap_raw_and_parsed(resp.text)
        assert boot["ok"] is True
        assert boot["session"]["sessionId"] == sid
        assert boot["session"]["status"] == "READY"
        assert boot["session"]["mode"] == "quick_web"
        assert boot["session"]["supportedCurrencies"][:3] == ["HKD", "JPY", "CNY"]

        # Cold-cache fallback: flush to Firestore and clear in-memory cache
        assert store.flush_deferred_session(sid) is True
        with store._cache_lock:
            store._cache.clear()
        resp_cold = client.get(f"/pay/{sid}")
        assert resp_cold.status_code == 200
        assert get_session_calls == [sid]
        _, boot_cold = _extract_bootstrap_raw_and_parsed(resp_cold.text)
        assert boot_cold["ok"] is True
        assert boot_cold["session"]["sessionId"] == sid


def test_pay_page_escapes_xss_and_line_separators_in_bootstrap_json(tmp_path):
    store, _, _ = _make_store()
    bus = SessionEventBus()
    evil = "</script><img src=x>&\u2028\u2029"
    doc = _seed_quick_web_session(
        store,
        users=[evil, "larry"],
        default_payer=evil,
        scope_name=f"Trip {evil}",
        user_name=evil,
    )
    sid = doc["sessionId"]
    # Also inject evil string into titleHint in cache to cover title field
    with store._cache_lock:
        store._cache[sid]["titleHint"] = f"Title {evil}"

    frontend_dir = _write_pay_html(tmp_path)
    backend.configure_app(
        backend.app,
        bot=None,
        store=store,
        event_bus=bus,
        payment_ops=_make_payment_ops()[0],
        frontend_dir=frontend_dir,
    )

    with TestClient(backend.app) as client:
        resp = client.get(f"/pay/{sid}")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"

        raw_json, boot = _extract_bootstrap_raw_and_parsed(resp.text)
        assert "</script><img" not in raw_json
        assert "<" not in raw_json
        assert ">" not in raw_json
        assert "&" not in raw_json
        assert "\u2028" not in raw_json
        assert "\u2029" not in raw_json

        assert boot["ok"] is True
        assert boot["session"]["defaultPayer"] == evil
        assert boot["session"]["users"][0] == evil
        assert boot["session"]["scopes"][0]["name"] == f"Trip {evil}"
        assert boot["session"]["discordInfo"]["userName"] == evil
        assert boot["session"]["titleHint"] == f"Title {evil}"


def test_pay_page_404_410_and_receipt_mode_redirect(tmp_path):
    store, _, clock = _make_store()
    bus = SessionEventBus()
    quick_doc = _seed_quick_web_session(store)
    quick_sid = quick_doc["sessionId"]
    receipt_doc = _seed_receipt_session(store, "sess-receipt-1")
    receipt_sid = receipt_doc["sessionId"]

    frontend_dir = _write_pay_html(tmp_path)
    backend.configure_app(
        backend.app,
        bot=None,
        store=store,
        event_bus=bus,
        payment_ops=_make_payment_ops()[0],
        frontend_dir=frontend_dir,
    )

    with TestClient(backend.app) as client:
        # Missing ID -> HTML 404 with ok: False
        resp_404 = client.get("/pay/does-not-exist")
        assert resp_404.status_code == 404
        assert resp_404.headers["cache-control"] == "no-store"
        _, boot_404 = _extract_bootstrap_raw_and_parsed(resp_404.text)
        assert boot_404["ok"] is False
        assert boot_404["status"] == 404

        # Receipt-mode session -> 302 redirect to /session/{id}
        resp_302 = client.get(f"/pay/{receipt_sid}", follow_redirects=False)
        assert resp_302.status_code == 302
        assert resp_302.headers["location"] == f"/session/{receipt_sid}"

        # Expired quick_web session -> HTML 410 with ok: False
        clock.advance(hours=2, seconds=1)
        resp_410 = client.get(f"/pay/{quick_sid}")
        assert resp_410.status_code == 410
        assert resp_410.headers["cache-control"] == "no-store"
        _, boot_410 = _extract_bootstrap_raw_and_parsed(resp_410.text)
        assert boot_410["ok"] is False
        assert boot_410["status"] == 410


def test_parse_receipt_endpoint_validates_mime_size_and_status(tmp_path):
    store, _, clock = _make_store()
    bus = SessionEventBus()
    upload_buffer = UploadBuffer()
    quick_doc = _seed_quick_web_session(store)
    quick_sid = quick_doc["sessionId"]
    submitted_doc = _seed_quick_web_session(store)
    submitted_sid = submitted_doc["sessionId"]
    store.mark_submitted(submitted_sid, {"mode": "quick_web", "entries": []})
    receipt_doc = _seed_receipt_session(store, "sess-receipt-upload")
    receipt_sid = receipt_doc["sessionId"]

    extractor_calls: list[tuple[bytes, str]] = []

    async def fake_extractor(image_bytes: bytes, mime_type: str) -> ExtractionResult:
        extractor_calls.append((image_bytes, mime_type))
        return ExtractionResult(
            extraction=ReceiptExtraction(
                title="Ichiran Ramen",
                currency="HKD",
                service_charge_detected=True,
                items=[
                    ExtractedItem(id="item_1", name="Ramen", price=98.0),
                    ExtractedItem(id="item_2", name="Gyoza", price=42.0),
                ],
            ),
            provider="gemini",
            model="gemini-3.5-flash-lite",
            reasoning_effort="low",
            latency_ms=350,
        )

    backend.configure_app(
        backend.app,
        bot=None,
        store=store,
        event_bus=bus,
        payment_ops=_make_payment_ops()[0],
        frontend_dir=_write_pay_html(tmp_path),
        upload_buffer=upload_buffer,
        receipt_extractor=fake_extractor,
    )

    with TestClient(backend.app) as client:
        # Non-image MIME -> 400
        resp_mime = client.post(
            f"/api/sessions/{quick_sid}/parse-receipt",
            content=b"not-an-image",
            headers={"Content-Type": "text/plain"},
        )
        assert resp_mime.status_code == 400

        # Empty body -> 400
        resp_empty = client.post(
            f"/api/sessions/{quick_sid}/parse-receipt",
            content=b"",
            headers={"Content-Type": "image/jpeg"},
        )
        assert resp_empty.status_code == 400

        # Early Content-Length > 10 MiB rejection before buffering -> 413
        resp_cl = client.post(
            f"/api/sessions/{quick_sid}/parse-receipt",
            content=b"tiny",
            headers={
                "Content-Type": "image/jpeg",
                "Content-Length": str(MAX_UPLOAD_IMAGE_BYTES + 1),
            },
        )
        assert resp_cl.status_code == 413

        # > 10 MiB streamed body (chunked, no Content-Length) -> 413
        def _oversized_chunks():
            chunk = b"\xff" * (1024 * 1024)
            for _ in range(10):
                yield chunk
            yield b"\xff"

        resp_big = client.post(
            f"/api/sessions/{quick_sid}/parse-receipt",
            content=_oversized_chunks(),
            headers={"Content-Type": "image/jpeg"},
        )
        assert resp_big.status_code == 413

        # Missing session -> 404
        resp_missing = client.post(
            "/api/sessions/nonexistent-session/parse-receipt",
            content=b"\xff\xd8\xffjpeg",
            headers={"Content-Type": "image/jpeg"},
        )
        assert resp_missing.status_code == 404

        # Receipt-mode session -> 400
        resp_receipt_mode = client.post(
            f"/api/sessions/{receipt_sid}/parse-receipt",
            content=b"\xff\xd8\xffjpeg",
            headers={"Content-Type": "image/jpeg"},
        )
        assert resp_receipt_mode.status_code == 400

        # Submitted session -> 409
        resp_submitted = client.post(
            f"/api/sessions/{submitted_sid}/parse-receipt",
            content=b"\xff\xd8\xffjpeg",
            headers={"Content-Type": "image/jpeg"},
        )
        assert resp_submitted.status_code == 409

        # Valid image/jpeg -> 200 with uploadId and parsed items
        raw_img = b"\xff\xd8\xff\xe0valid-jpeg-bytes"
        resp_ok = client.post(
            f"/api/sessions/{quick_sid}/parse-receipt",
            content=raw_img,
            headers={
                "Content-Type": "image/jpeg; charset=binary",
                "X-Filename": "../../../weird path/dinner receipt.jpg",
            },
        )
        assert resp_ok.status_code == 200
        data = resp_ok.json()
        assert data["parsed"] is True
        assert data["uploadId"]
        assert data["title"] == "Ichiran Ramen"
        assert data["currency"] == "HKD"
        assert data["serviceChargeDetected"] is True
        assert data["items"] == [
            {"id": "item_1", "name": "Ramen", "price": 98.0},
            {"id": "item_2", "name": "Gyoza", "price": 42.0},
        ]
        assert extractor_calls == [(raw_img, "image/jpeg")]
        stored = upload_buffer.get_many(quick_sid, [data["uploadId"]])
        assert len(stored) == 1
        assert stored[0].filename == "dinner_receipt.jpg"
        assert stored[0].data == raw_img

        # Omitted X-Filename falls back to receipt.jpg
        resp_default_name = client.post(
            f"/api/sessions/{quick_sid}/parse-receipt",
            content=raw_img,
            headers={"Content-Type": "image/jpeg"},
        )
        assert resp_default_name.status_code == 200
        stored_default = upload_buffer.get_many(
            quick_sid, [resp_default_name.json()["uploadId"]]
        )
        assert len(stored_default) == 1
        assert stored_default[0].filename == "receipt.jpg"

        # Expired session -> 410
        clock.advance(hours=2, seconds=1)
        resp_expired = client.post(
            f"/api/sessions/{quick_sid}/parse-receipt",
            content=raw_img,
            headers={"Content-Type": "image/jpeg"},
        )
        assert resp_expired.status_code == 410


def test_submit_batch_endpoint_maps_status_codes_and_succeeds(tmp_path):
    FakeUndoView.instances.clear()
    store, _, clock = _make_store()
    bus = SessionEventBus()
    upload_buffer = UploadBuffer()

    doc_ok = _seed_quick_web_session(store)
    sid_ok = doc_ok["sessionId"]

    doc_fx = _seed_quick_web_session(store)
    sid_fx = doc_fx["sessionId"]

    doc_exp = _seed_quick_web_session(store)
    sid_exp = doc_exp["sessionId"]

    orig_msg = FakeDiscordMessage(msg_id=1455212140129685574)
    payment_ch = FakeDiscordChannel(PAYMENT_CHANNEL_ID, original_message=orig_msg)
    log_ch = FakeDiscordChannel(LOG_CHANNEL_ID)
    bot = FakeDiscordBot({PAYMENT_CHANNEL_ID: payment_ch, LOG_CHANNEL_ID: log_ch})
    ops, calls = _make_payment_ops(rate=0.05)

    backend.configure_app(
        backend.app,
        bot=bot,
        store=store,
        event_bus=bus,
        payment_ops=ops,
        frontend_dir=_write_pay_html(tmp_path),
        upload_buffer=upload_buffer,
    )

    valid_batch = {
        "sessionId": sid_ok,
        "entries": [
            {
                "type": "owe",
                "payer": "jaga",
                "title": "Dinner",
                "currency": "JPY",
                "serviceCharge": True,
                "items": [
                    {"name": "Ramen", "price": "1000+200", "owners": ["jaga", "larry"]},
                ],
            },
            {
                "type": "payback",
                "payers": ["741"],
                "payee": "jaga",
                "amount": 50.0,
                "currency": "HKD",
                "serviceCharge": False,
                "reason": "Cash",
            },
        ],
    }

    with TestClient(backend.app) as client:
        # 400 on validation error (empty entries)
        resp_400 = client.post(
            "/api/submit-batch",
            json={"sessionId": sid_ok, "entries": []},
        )
        assert resp_400.status_code == 400
        assert store.get_session(sid_ok)["status"] == "READY"

        # 404 on missing session
        resp_404 = client.post(
            "/api/submit-batch",
            json={"sessionId": "missing-session", "entries": valid_batch["entries"]},
        )
        assert resp_404.status_code == 404

        # 200 on valid mixed batch
        resp_200 = client.post("/api/submit-batch", json=valid_batch)
        assert resp_200.status_code == 200
        body = resp_200.json()
        assert body["status"] == "SUBMITTED"
        assert body["submittedResult"]["mode"] == "quick_web"
        assert len(body["submittedResult"]["entries"]) == 2
        # larry owes jaga: 600 * 1.1 * 0.05 = 33.0
        assert body["submittedResult"]["entries"][0]["records"] == [
            {"debtor": "larry", "amount": 33.0}
        ]
        # 741 pays back jaga: 50.0
        assert body["submittedResult"]["entries"][1]["amount"] == 50.0
        assert len(calls["payment_handling"]) == 2

        # 409 on second submit
        resp_409 = client.post("/api/submit-batch", json=valid_batch)
        assert resp_409.status_code == 409
        assert len(calls["payment_handling"]) == 2

        # 502 on FX failure
        def broken_fx(from_cur: str, amount: float):
            raise RuntimeError("FX upstream unavailable")

        ops_broken, _ = _make_payment_ops()
        ops_broken.exchange_currency = broken_fx
        backend.configure_app(
            backend.app,
            bot=bot,
            store=store,
            event_bus=bus,
            payment_ops=ops_broken,
            frontend_dir=_write_pay_html(tmp_path),
            upload_buffer=upload_buffer,
        )
        resp_502 = client.post(
            "/api/submit-batch",
            json={
                "sessionId": sid_fx,
                "entries": [
                    {
                        "type": "owe",
                        "payer": "jaga",
                        "title": "FX test",
                        "currency": "JPY",
                        "serviceCharge": False,
                        "items": [{"name": "Tea", "price": 100.0, "owners": ["larry"]}],
                    }
                ],
            },
        )
        assert resp_502.status_code == 502
        assert store.get_session(sid_fx)["status"] == "READY"

        # 410 on expired session
        clock.advance(hours=2, seconds=1)
        resp_410 = client.post(
            "/api/submit-batch",
            json={
                "sessionId": sid_exp,
                "entries": [
                    {
                        "type": "payback",
                        "payers": ["larry"],
                        "payee": "jaga",
                        "amount": 10.0,
                        "currency": "HKD",
                        "serviceCharge": False,
                        "reason": "Late",
                    }
                ],
            },
        )
        assert resp_410.status_code == 410


def test_real_pay_html_boots_without_loading_screen():
    store, _, _ = _make_store()
    bus = SessionEventBus()
    doc = _seed_quick_web_session(store)
    sid = doc["sessionId"]

    backend.configure_app(
        backend.app,
        bot=None,
        store=store,
        event_bus=bus,
        payment_ops=_make_payment_ops()[0],
        frontend_dir=backend.DEFAULT_FRONTEND_DIR,
    )

    with TestClient(backend.app) as client:
        resp = client.get(f"/pay/{sid}")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"
        assert '<script id="initial-session"' in resp.text
        assert '<script type="module" src="/static/pay.js">' in resp.text
        assert "Loading session" not in resp.text
        assert re.search(
            r'<section\b[^>]*id="status-screen"[^>]*\bhidden\b', resp.text
        ), "Expected #status-screen to be hidden by default in pay.html"
        assert 'data-has-photo="false"' in resp.text

        _, boot = _extract_bootstrap_raw_and_parsed(resp.text)
        assert boot["ok"] is True
        assert boot["session"]["sessionId"] == sid
        assert boot["session"]["status"] == "READY"

        resp_404 = client.get("/pay/nonexistent-id")
        assert resp_404.status_code == 404
        _, boot_404 = _extract_bootstrap_raw_and_parsed(resp_404.text)
        assert boot_404["ok"] is False
        assert boot_404["status"] == 404

        for asset in ("/static/pay.js", "/static/styles.css", "/static/math.js"):
            asset_resp = client.get(asset)
            assert asset_resp.status_code == 200, f"Expected 200 for {asset}"


def test_pay_js_and_math_js_pass_node_syntax_check():
    for filename in ("pay.js", "math.js"):
        path = backend.DEFAULT_FRONTEND_DIR / filename
        result = subprocess.run(
            ["node", "--check", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, (
            f"node --check failed for {filename}:\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )

