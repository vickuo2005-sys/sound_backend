import asyncio
import os
from time import monotonic
import hmac
import logging
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .config import Settings
from .contracts import MAX_TIMESTAMP_MS, NodeReport, utc_ms
from .store import Store
from .firmware_udp import FirmwareReceiver
from .uploader import WebSocketUploader, retry_delay_ms, upload

logger = logging.getLogger(__name__)


def require_token(expected: str, header: str):
    async def verify(provided: Annotated[str | None, Header(alias=header)] = None):
        if provided is None or not hmac.compare_digest(provided.encode(), expected.encode()):
            raise HTTPException(status_code=401, detail="Invalid token")

    return verify


async def validation_error(_request: Request, error: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={"detail": [
            {"loc": item["loc"], "type": item["type"], "msg": item["msg"]}
            for item in error.errors()
        ]},
    )


async def wait_for_work(wakeup: asyncio.Event, deadline_ms: int | None) -> None:
    # The periodic check also sees work created by another process using this database.
    timeout = 1.0 if deadline_ms is None else min(1.0, (deadline_ms - utc_ms()) / 1000)
    if timeout > 0:
        try:
            await asyncio.wait_for(wakeup.wait(), timeout)
        except TimeoutError:
            pass


async def build_loop(
    store: Store, settings: Settings, incoming: asyncio.Event, outgoing: asyncio.Event
) -> None:
    while True:
        incoming.clear()
        try:
            built, deadline = await asyncio.to_thread(
                store.build, settings.gateway_id, round(settings.batch_interval * 1000),
                settings.event_coalesce_ms,
            )
        except sqlite3.Error:
            logger.warning("SQLite batch build failed. Retrying in one second.")
            await asyncio.sleep(1)
            continue
        if built:
            outgoing.set()
        else:
            await wait_for_work(incoming, deadline)


async def upload_loop(
    store: Store, settings: Settings, client: httpx.AsyncClient,
    wakeup: asyncio.Event, incoming: asyncio.Event, websocket: WebSocketUploader | None = None,
) -> None:
    # A restarted process may reclaim an attempt after its total HTTP timeout and grace period.
    lease_ms = round(((3 * settings.http_timeout + 5) if websocket else (settings.http_timeout + 2)) * 1000)
    while True:
        wakeup.clear()
        try:
            claim, deadline = await asyncio.to_thread(store.claim, lease_ms)
            if claim is None:
                if websocket is not None:
                    await websocket.ensure_connected()
                await wait_for_work(wakeup, deadline)
                continue
            if websocket is None:
                result, latency = await upload(client, settings, claim.body)
            else:
                result, latency = await websocket.upload(client, claim.body)
            retry_ms = None
            if result.outcome == "retry":
                retry_ms = retry_delay_ms(settings, claim.attempt, result.retry_after)
            await asyncio.to_thread(
                store.finish, claim, outcome=result.outcome, reason=result.reason,
                http_status=result.http_status, latency_ms=latency, retry_ms=retry_ms,
                cloud_storage_ms=result.cloud_storage_ms, transport=result.transport,
            )
            if settings.event_coalesce_ms:
                incoming.set()
        except sqlite3.Error:
            logger.warning("SQLite outbox operation failed. Retrying in one second.")
            await asyncio.sleep(1)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    store = Store(settings.db_path)
    authorized = Depends(require_token(settings.receive_token, "x-gateway-token"))
    diagnose = os.getenv("GATEWAY_LATENCY_DIAGNOSTICS", "").lower() == "true"
    timing_logger = logging.getLogger("uvicorn.error").getChild("gateway_latency")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await asyncio.to_thread(
            store.initialize, settings.gateway_id, settings.backend_mode, settings.backend_url
        )
        app.state.incoming = asyncio.Event()
        outgoing = asyncio.Event()
        async with httpx.AsyncClient(
            timeout=settings.http_timeout, follow_redirects=False, trust_env=False
        ) as client:
            receiver = None
            transport = None
            if settings.udp_port is not None:
                receiver = FirmwareReceiver(store, app.state.incoming)
                transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                    lambda: receiver, local_addr=(settings.udp_host, settings.udp_port)
                )
                logging.getLogger("uvicorn.error").info("Firmware UDP listening on %s:%s", settings.udp_host, settings.udp_port)
            app.state.firmware_receiver = receiver
            websocket = WebSocketUploader(settings) if settings.cloud_transport == "wss" else None
            app.state.cloud_websocket = websocket
            app.state.workers = (
                asyncio.create_task(build_loop(store, settings, app.state.incoming, outgoing)),
                asyncio.create_task(upload_loop(store, settings, client, outgoing, app.state.incoming, websocket)),
            )
            if receiver is not None:
                app.state.workers += (asyncio.create_task(receiver.run()),)
            try:
                yield
            finally:
                if transport is not None:
                    transport.close()
                    try:
                        await asyncio.wait_for(receiver.queue.join(), timeout=5)
                    except TimeoutError:
                        logger.warning("UDP queue did not finish before shutdown")
                for task in app.state.workers:
                    task.cancel()
                await asyncio.gather(*app.state.workers, return_exceptions=True)
                if websocket is not None:
                    await websocket.close()

    app = FastAPI(title="Local Gateway V1", lifespan=lifespan)
    app.add_exception_handler(RequestValidationError, validation_error)

    @app.post("/v1/reports", status_code=201, dependencies=[authorized])
    async def receive(report: NodeReport, response: Response):
        started = monotonic() if diagnose else None
        try:
            inserted = await asyncio.to_thread(store.receive, report)
        except sqlite3.Error:
            raise HTTPException(status_code=503, detail="Local storage unavailable") from None
        if started is not None:
            persisted = monotonic()
            timing_logger.info(
                "Gateway persist event=%r device=%r timestamp_ms=%s sqlite_ack_ms=%.3f received_mono=%.9f persisted_mono=%.9f inserted=%d",
                report.event_id, report.device_id, report.timestamp_ms, (persisted - started) * 1000,
                started, persisted, inserted,
            )
        if inserted:
            app.state.incoming.set()
            return {"status": "accepted"}
        response.status_code = 200
        return {"status": "duplicate"}

    @app.get("/health")
    async def health():
        if any(task.done() for task in app.state.workers):
            raise HTTPException(status_code=503, detail="Gateway worker unavailable")
        return {"status": "ok"}

    @app.get("/stats", dependencies=[authorized])
    def stats():
        receiver = app.state.firmware_receiver
        return {
            "backend_mode": settings.backend_mode, "preferred_transport": settings.cloud_transport, **store.stats(),
            "wss": app.state.cloud_websocket.stats() if app.state.cloud_websocket is not None else None,
            "firmware_udp": {
                **store.firmware_stats(), "enabled": receiver is not None,
                **(receiver.stats() if receiver is not None else {}),
            },
        }

    @app.get("/debug/report-timing", dependencies=[authorized])
    def report_timing(
        device_id: Annotated[str, Query(min_length=1, max_length=160)],
        timestamp_ms: Annotated[int, Query(ge=0, le=MAX_TIMESTAMP_MS)],
    ):
        return {"reports": store.report_timing(device_id, timestamp_ms)}

    @app.get("/debug/last-batch", dependencies=[authorized])
    def last_batch():
        body = store.last_batch()
        if body is None:
            raise HTTPException(status_code=404, detail="No local batch yet")
        return Response(content=body, media_type="application/json")

    return app
