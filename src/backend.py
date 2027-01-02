import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import quote

import uvicorn
from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles

from config_logger import get_logger
from session_service import (
    MAX_UPLOAD_IMAGE_BYTES,
    ExchangeRateError,
    default_event_bus,
    default_upload_buffer,
    get_default_store,
    parse_session_receipt,
    serialize_session,
    submit_batch_session,
    submit_session,
)
from session_store import (
    SessionConflictError,
    SessionExpiredError,
    SessionNotFoundError,
)
from split_math import SplitValidationError

logger = get_logger(__name__)

DEFAULT_FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
INITIAL_SESSION_PLACEHOLDER = "<!--INITIAL_SESSION_JSON-->"
SSE_POLL_INTERVAL_SECONDS = 2.0
SSE_KEEPALIVE_INTERVAL_SECONDS = 15.0


@asynccontextmanager
async def lifespan(target_app: FastAPI):
    # Startup code here

    yield

    # Shutdown code here
    logger.info("FastAPI is shutting down!")
    runtime_manager = getattr(target_app.state, "runtime_manager", None)
    if runtime_manager is not None:
        stop_worker = getattr(runtime_manager, "stop_worker", None)
        if callable(stop_worker):
            stop_worker()
    ledger = getattr(target_app.state, "ledger", None)
    if ledger is not None:
        stop_worker = getattr(ledger, "stop_worker", None)
        if callable(stop_worker):
            stop_worker()


def _mount_static(target_app: FastAPI, frontend_dir: Path) -> None:
    target_app.router.routes = [
        route
        for route in target_app.router.routes
        if getattr(route, "name", None) != "static"
    ]
    target_app.mount(
        "/static",
        StaticFiles(directory=str(frontend_dir), check_dir=False),
        name="static",
    )


def _get_store(target_app: FastAPI):
    store = getattr(target_app.state, "store", None)
    return store if store is not None else get_default_store()


def _get_event_bus(target_app: FastAPI):
    event_bus = getattr(target_app.state, "event_bus", None)
    return event_bus if event_bus is not None else default_event_bus


def _get_upload_buffer(target_app: FastAPI):
    upload_buffer = getattr(target_app.state, "upload_buffer", None)
    return upload_buffer if upload_buffer is not None else default_upload_buffer


def _json_for_html_script(payload: dict[str, Any]) -> str:
    """Serialize JSON safely for inline embedding inside an HTML <script> tag."""
    return (
        json.dumps(payload)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _sanitize_header_filename(raw_filename: str | None) -> str:
    """Sanitize an optional X-Filename header into a safe ASCII basename."""
    if not isinstance(raw_filename, str) or not raw_filename.strip():
        return "receipt.jpg"
    basename = raw_filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not basename:
        return "receipt.jpg"
    stem, ext = os.path.splitext(basename)
    clean_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("._-")
    clean_ext = re.sub(r"[^A-Za-z0-9]+", "", ext.lstrip("."))
    suffix = f".{clean_ext.lower()}" if clean_ext and len(clean_ext) <= 10 else ".jpg"
    if not clean_stem:
        clean_stem = "receipt"
    max_stem_len = max(1, 80 - len(suffix))
    return f"{clean_stem[:max_stem_len]}{suffix}"


def configure_app(
    target_app: FastAPI,
    *,
    bot=None,
    store=None,
    event_bus=None,
    payment_ops=None,
    payment_pipeline=None,
    ledger=None,
    runtime_manager=None,
    frontend_dir: Path | str | None = None,
    upload_buffer=None,
    receipt_extractor=None,
) -> FastAPI:
    """Configure app dependencies and static directory (used for test injection)."""
    resolved_frontend = (
        Path(frontend_dir) if frontend_dir is not None else DEFAULT_FRONTEND_DIR
    )
    target_app.state.bot = bot
    target_app.state.store = store
    target_app.state.event_bus = event_bus
    target_app.state.payment_ops = payment_ops
    target_app.state.payment_pipeline = payment_pipeline
    target_app.state.ledger = ledger
    target_app.state.runtime_manager = runtime_manager
    target_app.state.frontend_dir = resolved_frontend
    target_app.state.upload_buffer = upload_buffer
    target_app.state.receipt_extractor = receipt_extractor
    _mount_static(target_app, resolved_frontend)
    return target_app


app = FastAPI(lifespan=lifespan)
configure_app(app)


@app.get("/")
async def root():
    return {"message": "Hello, World!"}


@app.get("/keep_alive")
async def keep_alive():
    return {"message": "I'm alive!"}


@app.get("/session/{session_id}")
async def session_page(session_id: str, request: Request):
    del session_id
    frontend_dir = Path(
        getattr(request.app.state, "frontend_dir", DEFAULT_FRONTEND_DIR)
    )
    index_path = frontend_dir / "index.html"
    if not index_path.is_file():
        raise HTTPException(status_code=404, detail="Frontend index not found.")
    return FileResponse(index_path)


@app.get("/api/sessions/{session_id}")
async def get_session_endpoint(session_id: str, request: Request):
    store = _get_store(request.app)
    try:
        doc = await asyncio.to_thread(store.get_session, session_id)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SessionExpiredError as exc:
        raise HTTPException(status_code=410, detail=str(exc)) from exc
    return serialize_session(doc)


@app.get("/api/sessions/{session_id}/events")
async def session_events_endpoint(session_id: str, request: Request):
    store = _get_store(request.app)
    event_bus = _get_event_bus(request.app)

    queue = event_bus.subscribe(session_id)
    try:
        initial_doc = await asyncio.to_thread(store.get_session, session_id)
    except SessionNotFoundError as exc:
        event_bus.unsubscribe(session_id, queue)
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SessionExpiredError as exc:
        event_bus.unsubscribe(session_id, queue)
        raise HTTPException(status_code=410, detail=str(exc)) from exc
    except Exception:
        event_bus.unsubscribe(session_id, queue)
        raise

    async def event_generator():
        try:
            current = serialize_session(initial_doc)
            last_emitted_key = json.dumps(current, sort_keys=True)
            yield f"event: session\ndata: {json.dumps(current)}\n\n"
            if current.get("status") != "PROCESSING":
                return

            last_keepalive = time.monotonic()
            while True:
                if await request.is_disconnected():
                    return
                try:
                    incoming = await asyncio.wait_for(
                        queue.get(), timeout=SSE_POLL_INTERVAL_SECONDS
                    )
                    serialized = serialize_session(incoming)
                    serialized_key = json.dumps(serialized, sort_keys=True)
                    if serialized_key != last_emitted_key:
                        last_emitted_key = serialized_key
                        yield f"event: session\ndata: {json.dumps(serialized)}\n\n"
                    if serialized.get("status") != "PROCESSING":
                        return
                except asyncio.TimeoutError:
                    try:
                        polled_doc = await asyncio.to_thread(
                            store.get_session, session_id
                        )
                    except (SessionNotFoundError, SessionExpiredError):
                        return
                    except Exception:
                        logger.warning(
                            "Transient error polling session %s during SSE stream; continuing",
                            session_id,
                            exc_info=True,
                        )
                    else:
                        polled = serialize_session(polled_doc)
                        polled_key = json.dumps(polled, sort_keys=True)
                        if polled_key != last_emitted_key:
                            last_emitted_key = polled_key
                            yield f"event: session\ndata: {json.dumps(polled)}\n\n"
                        if polled.get("status") != "PROCESSING":
                            return

                    now = time.monotonic()
                    if now - last_keepalive >= SSE_KEEPALIVE_INTERVAL_SECONDS:
                        last_keepalive = now
                        yield ": keepalive\n\n"
        finally:
            event_bus.unsubscribe(session_id, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/submit")
async def submit_session_endpoint(
    request: Request,
    body: dict[str, Any] = Body(...),
):
    store = _get_store(request.app)
    event_bus = _get_event_bus(request.app)
    bot = getattr(request.app.state, "bot", None)
    payment_ops = getattr(request.app.state, "payment_ops", None)
    payment_pipeline = getattr(request.app.state, "payment_pipeline", None)
    runtime_manager = getattr(request.app.state, "runtime_manager", None)
    try:
        return await submit_session(
            body=body,
            bot=bot,
            store=store,
            event_bus=event_bus,
            payment_ops=payment_ops,
            payment_pipeline=payment_pipeline,
            runtime_manager=runtime_manager,
        )
    except SplitValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SessionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SessionExpiredError as exc:
        raise HTTPException(status_code=410, detail=str(exc)) from exc
    except ExchangeRateError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/pay/{session_id}")
async def pay_page(session_id: str, request: Request):
    store = _get_store(request.app)
    doc = None
    try:
        get_cached = getattr(store, "get_cached_session", None)
        if callable(get_cached):
            doc = get_cached(session_id)
        if doc is None:
            doc = await asyncio.to_thread(store.get_session, session_id)
    except SessionNotFoundError:
        status_code = 404
        bootstrap_payload: dict[str, Any] = {
            "ok": False,
            "status": 404,
            "title": "Session not found",
            "message": "This payment link is invalid or has already been removed.",
        }
    except SessionExpiredError:
        status_code = 410
        bootstrap_payload = {
            "ok": False,
            "status": 410,
            "title": "This session has expired",
            "message": (
                "This payment link has expired. "
                "Mention the bot in Discord again to open a new form."
            ),
        }
    else:
        if doc.get("mode", "receipt") != "quick_web":
            return RedirectResponse(
                url=f"/session/{quote(session_id, safe='')}",
                status_code=302,
                headers={"Cache-Control": "no-store"},
            )
        status_code = 200
        bootstrap_payload = {
            "ok": True,
            "session": serialize_session(doc),
        }

    frontend_dir = Path(
        getattr(request.app.state, "frontend_dir", DEFAULT_FRONTEND_DIR)
    )
    pay_path = frontend_dir / "pay.html"
    if not pay_path.is_file():
        raise HTTPException(status_code=404, detail="Quick pay frontend not found.")

    template = pay_path.read_text(encoding="utf-8")
    html = template.replace(
        INITIAL_SESSION_PLACEHOLDER,
        _json_for_html_script(bootstrap_payload),
        1,
    )
    return HTMLResponse(
        content=html,
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/sessions/{session_id}/parse-receipt")
async def parse_receipt_endpoint(session_id: str, request: Request):
    max_mib = MAX_UPLOAD_IMAGE_BYTES // (1024 * 1024)
    content_length_header = request.headers.get("content-length")
    if content_length_header is not None:
        try:
            declared_length = int(content_length_header.strip())
        except ValueError:
            declared_length = None
        if declared_length is not None and declared_length > MAX_UPLOAD_IMAGE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded receipt image exceeds the {max_mib} MiB limit.",
            )

    raw_content_type = request.headers.get("content-type", "")
    mime_type = raw_content_type.split(";", 1)[0].strip().lower()
    if not mime_type.startswith("image/"):
        raise HTTPException(
            status_code=400,
            detail="Uploaded file must have an image/* Content-Type.",
        )

    chunks: list[bytes] = []
    total_bytes = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total_bytes += len(chunk)
        if total_bytes > MAX_UPLOAD_IMAGE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded receipt image exceeds the {max_mib} MiB limit.",
            )
        chunks.append(chunk)
    image_bytes = b"".join(chunks)

    if not image_bytes:
        raise HTTPException(
            status_code=400, detail="Uploaded receipt image is empty."
        )

    filename = _sanitize_header_filename(request.headers.get("x-filename"))
    store = _get_store(request.app)
    upload_buffer = _get_upload_buffer(request.app)
    extractor = getattr(request.app.state, "receipt_extractor", None)
    extractor_kwargs: dict[str, Any] = {}
    if extractor is not None:
        extractor_kwargs["extractor"] = extractor

    try:
        return await parse_session_receipt(
            session_id=session_id,
            image_bytes=image_bytes,
            mime_type=mime_type,
            filename=filename,
            store=store,
            upload_buffer=upload_buffer,
            **extractor_kwargs,
        )
    except SplitValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SessionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SessionExpiredError as exc:
        raise HTTPException(status_code=410, detail=str(exc)) from exc


@app.post("/api/submit-batch")
async def submit_batch_endpoint(
    request: Request,
    body: dict[str, Any] = Body(...),
):
    store = _get_store(request.app)
    event_bus = _get_event_bus(request.app)
    upload_buffer = _get_upload_buffer(request.app)
    bot = getattr(request.app.state, "bot", None)
    payment_ops = getattr(request.app.state, "payment_ops", None)
    payment_pipeline = getattr(request.app.state, "payment_pipeline", None)
    runtime_manager = getattr(request.app.state, "runtime_manager", None)
    try:
        return await submit_batch_session(
            body=body,
            bot=bot,
            store=store,
            event_bus=event_bus,
            upload_buffer=upload_buffer,
            payment_ops=payment_ops,
            payment_pipeline=payment_pipeline,
            runtime_manager=runtime_manager,
        )
    except SplitValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SessionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SessionExpiredError as exc:
        raise HTTPException(status_code=410, detail=str(exc)) from exc
    except ExchangeRateError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


async def start_fastapi(
    bot=None, *, ledger=None, payment_pipeline=None, runtime_manager=None
):
    app.state.bot = bot
    if ledger is not None:
        app.state.ledger = ledger
    if payment_pipeline is not None:
        app.state.payment_pipeline = payment_pipeline
    if runtime_manager is not None:
        app.state.runtime_manager = runtime_manager
    config = uvicorn.Config(
        app, host="0.0.0.0", port=8000, log_level="info", loop="asyncio"
    )
    server = uvicorn.Server(config)
    await server.serve()
