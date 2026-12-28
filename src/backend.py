import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import time
from typing import Any

import uvicorn
from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from config_logger import get_logger
from session_service import (
    ExchangeRateError,
    default_event_bus,
    get_default_store,
    serialize_session,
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
