import asyncio
import os
import logging
from time import monotonic
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.exceptions import RequestValidationError

from .app import require_token, validation_error
from .config import GATEWAY_URL, RELAY_URL, env_seconds, env_token, loopback_url
from .contracts import GatewayBatch, NodeReport, utc_ms
from .uploader import ACK_MESSAGE


def create_mock() -> FastAPI:
    app = FastAPI(title="Local Gateway Mock Backend")
    app.add_exception_handler(RequestValidationError, validation_error)
    authorized = Depends(require_token(env_token("GATEWAY_UPLOAD_TOKEN"), "x-upload-token"))

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.post("/api/test-gateway", dependencies=[authorized])
    def accept(batch: GatewayBatch):
        return {
            "status": "ok",
            "message": ACK_MESSAGE,
            "received_at_ms": utc_ms(),
            "received": batch.model_dump(mode="json"),
        }

    return app


def create_relay() -> FastAPI:
    target = loopback_url(os.environ.get("GATEWAY_RELAY_TARGET", GATEWAY_URL), "/v1/reports")
    token = env_token("GATEWAY_RECEIVE_TOKEN")
    timeout = env_seconds("GATEWAY_HTTP_TIMEOUT_SECONDS", 5.0)
    diagnose = os.getenv("GATEWAY_LATENCY_DIAGNOSTICS", "").lower() == "true"
    timing_logger = logging.getLogger("uvicorn.error").getChild("relay_latency")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
            app.state.client = client
            yield

    app = FastAPI(title="BR Simulator", lifespan=lifespan)
    app.add_exception_handler(RequestValidationError, validation_error)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.post("/relay", response_model=NodeReport, status_code=201)
    async def relay(report: NodeReport, response: Response):
        started = monotonic() if diagnose else None
        try:
            upstream = await asyncio.wait_for(
                app.state.client.post(
                    target, json=report.model_dump(mode="json"), headers={"x-gateway-token": token}
                ),
                timeout=timeout,
            )
        except (httpx.RequestError, TimeoutError):
            raise HTTPException(status_code=503, detail="Gateway unavailable") from None

        if started is not None:
            timing_logger.info("BR forward event=%s device=%s timestamp_ms=%s gateway_rtt_ms=%.3f",
                               report.event_id, report.device_id, report.timestamp_ms, (monotonic() - started) * 1000)
        statuses = {201: "accepted", 200: "duplicate"}
        try:
            expected = statuses.get(upstream.status_code)
            if expected is not None and upstream.json() == {"status": expected}:
                response.status_code = upstream.status_code
                return report
        except ValueError:
            pass
        if upstream.status_code == 503:
            raise HTTPException(status_code=503, detail="Gateway unavailable")
        raise HTTPException(status_code=502, detail="Gateway did not acknowledge the report")

    return app


def send_simulated_nodes() -> list[NodeReport]:
    now = utc_ms()
    reports = [
        NodeReport(
            device_id="node_01", timestamp_ms=now, gps_time_ms=now,
            latitude=25.0478, longitude=121.517, detected=True, event_id=f"event_{uuid4().hex}",
            event_time_ms=now - 500, label="drone", confidence=0.93, battery=85,
        ),
        NodeReport(device_id="node_02", timestamp_ms=now, detected=False, battery=71),
    ]
    target = loopback_url(os.environ.get("GATEWAY_RELAY_URL", RELAY_URL), "/relay")
    timeout = env_seconds("GATEWAY_HTTP_TIMEOUT_SECONDS", 5.0)
    with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        for report in reports:
            response = client.post(target, json=report.model_dump(mode="json"))
            response.raise_for_status()
            if response.status_code != 201 or NodeReport.model_validate_json(response.content) != report:
                raise RuntimeError(f"{report.device_id} did not receive a new-report ACK from BR")
    return reports
