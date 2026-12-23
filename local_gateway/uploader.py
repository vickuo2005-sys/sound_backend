import asyncio
import json
import logging
import os
import ssl
from dataclasses import dataclass, replace
from datetime import timezone
from email.utils import parsedate_to_datetime
from time import monotonic

import certifi
import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException
from websockets.protocol import State

from .config import Settings
from .contracts import CLOUD_ACK_MESSAGE, batch_digest, utc_ms

ACK_MESSAGE = "gateway payload received"


@dataclass(frozen=True)
class UploadResult:
    outcome: str
    reason: str
    http_status: int | None = None
    retry_after: str | None = None
    cloud_storage_ms: float | None = None
    transport: str | None = None


def matching_ack(response: httpx.Response, batch_json: str) -> bool:
    try:
        ack = response.json()
        return (
            isinstance(ack, dict)
            and ack.get("status") == "ok"
            and ack.get("message") == ACK_MESSAGE
            and type(ack.get("received_at_ms")) is int
            and ack["received_at_ms"] >= 0
            and json.dumps(ack.get("received"), sort_keys=True, allow_nan=False)
            == json.dumps(json.loads(batch_json), sort_keys=True)
        )
    except (ValueError, RecursionError):
        return False


def matching_cloud_ack(response: httpx.Response, settings: Settings, batch_json: str) -> bool:
    try:
        return valid_cloud_ack(response.json(), response.status_code, settings, batch_json)
    except (ValueError, RecursionError):
        return False


def valid_cloud_ack(ack, status: int, settings: Settings, batch_json: str) -> bool:
    count = len(json.loads(batch_json)["reports"])
    return (
        isinstance(ack, dict)
        and type(status) is int and status in (200, 201)
        and ack.get("status") == "ok"
        and ack.get("message") == CLOUD_ACK_MESSAGE
        and ack.get("gateway_id") == settings.gateway_id
        and ack.get("digest") == batch_digest(batch_json)
        and type(ack.get("received_at_ms")) is int
        and ack["received_at_ms"] >= 0
        and type(ack.get("report_count")) is int
        and ack["report_count"] == count
        and type(ack.get("accepted_reports")) is int
        and 0 <= ack["accepted_reports"] <= count
        and ack.get("duplicate") is (status == 200)
        and (status != 200 or ack["accepted_reports"] == 0)
    )


def storage_ms(ack: dict) -> float | None:
    value = ack.get("storage_ms")
    return value if type(value) in (int, float) and 0 <= value <= 3_600_000 else None


def retryable_status(code: int) -> bool:
    return code in (408, 425, 429) or 500 <= code <= 599


async def upload(
    client: httpx.AsyncClient, settings: Settings, batch_json: str
) -> tuple[UploadResult, int]:
    started = monotonic()
    if os.getenv("GATEWAY_LATENCY_DIAGNOSTICS", "").lower() == "true":
        logging.getLogger("uvicorn.error.gateway_latency").info(
            "Gateway upload digest=%s started_mono=%.9f", batch_digest(batch_json), started,
        )
    try:
        response = await asyncio.wait_for(
            client.post(
                settings.backend_url,
                content=batch_json.encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "x-upload-token": settings.upload_token,
                },
            ),
            timeout=settings.http_timeout,
        )
    except (TimeoutError, httpx.TimeoutException):
        result = UploadResult("retry", "timeout")
    except httpx.RequestError:
        result = UploadResult("retry", "network_error")
    else:
        code = response.status_code
        valid_ack = response.is_success and (
            matching_cloud_ack(response, settings, batch_json)
            if settings.backend_mode == "render-ingest"
            else matching_ack(response, batch_json)
        )
        if valid_ack:
            reason = {
                "mock": "mock_backend_ack",
                "render-test": "render_test_api_ack",
                "render-ingest": "render_persisted_ack",
            }[settings.backend_mode]
            duration = storage_ms(response.json()) if settings.backend_mode == "render-ingest" else None
            result = UploadResult("acknowledged", reason, code, cloud_storage_ms=duration)
        elif response.is_success:
            result = UploadResult("rejected", "invalid_ack", code)
        elif retryable_status(code):
            result = UploadResult("retry", "http_error", code, response.headers.get("Retry-After"))
        else:
            result = UploadResult("rejected", "http_error", code)
    protocol = "https" if settings.backend_url.startswith("https://") else "http"
    return replace(result, transport=protocol), round((monotonic() - started) * 1000)


def retry_delay_ms(settings: Settings, attempt: int, retry_after: str | None) -> int:
    delay = settings.retry_base * 2 ** min(attempt - 1, 32)
    if retry_after:
        try:
            if retry_after.isascii() and retry_after.isdecimal():
                suggested = float(retry_after)
            else:
                date = parsedate_to_datetime(retry_after)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                suggested = date.timestamp() - utc_ms() / 1000
            delay = max(delay, suggested)
        except (ValueError, OverflowError, OSError):
            pass
    return round(min(delay, settings.retry_max) * 1000)


class DirectWebSocketConnect(connect):
    # Do not forward an upload credential to a redirect destination.
    def process_redirect(self, exc):
        return exc


class WebSocketUploader:
    """One durable uploader owns one bidirectional connection and one in-flight batch.

    WebSocket protocol ping/pong keeps idle connections alive. Ambiguous delivery is
    retried with the identical SQLite batch, so HTTPS fallback shares its digest.
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self.socket = None
        self.next_connect_at = 0.0
        self.consecutive_failures = 0
        self.connections = 0
        self.connection_failures = 0
        self.fallbacks = 0
        self.last_error = None
        self.tls = ssl.create_default_context(cafile=certifi.where()) if settings.websocket_url.startswith("wss://") else None

    @property
    def connected(self) -> bool:
        return self.socket is not None and self.socket.state is State.OPEN

    def stats(self) -> dict:
        return {
            "connected": self.connected,
            "connections": self.connections,
            "connection_failures": self.connection_failures,
            "https_fallback_attempts": self.fallbacks,
            "last_error": self.last_error,
        }

    async def close(self):
        socket, self.socket = self.socket, None
        if socket is not None:
            await socket.close()

    async def failed(self, reason: str):
        self.connection_failures += 1
        self.consecutive_failures += 1
        self.last_error = reason
        delay = min(self.settings.retry_max,
                    self.settings.retry_base * 2 ** min(self.consecutive_failures - 1, 32))
        self.next_connect_at = monotonic() + delay
        await self.close()

    async def ensure_connected(self) -> bool:
        if self.connected:
            return True
        if self.socket is not None:
            await self.failed("wss_disconnected")
        if monotonic() < self.next_connect_at:
            return False
        try:
            options = {"ssl": self.tls} if self.tls is not None else {}
            self.socket = await DirectWebSocketConnect(
                self.settings.websocket_url,
                additional_headers={"x-upload-token": self.settings.upload_token},
                open_timeout=min(5.0, self.settings.http_timeout),
                close_timeout=1.0,
                ping_interval=20.0, ping_timeout=10.0,
                max_size=128 * 1024, compression=None, proxy=None, **options,
            )
        except (TimeoutError, OSError, WebSocketException):
            await self.failed("wss_connect_failed")
            return False
        self.connections += 1
        self.consecutive_failures = 0
        self.last_error = None
        return True

    async def exchange(self, body: str) -> UploadResult:
        if not await self.ensure_connected():
            return UploadResult("retry", "wss_unavailable", transport="wss")

        async def send_and_receive():
            await self.socket.send(body)
            return await self.socket.recv()

        try:
            raw = await asyncio.wait_for(send_and_receive(), self.settings.http_timeout)
            message = json.loads(raw)
            if not isinstance(message, dict):
                raise ValueError("Invalid acknowledgement")
            code = message.get("http_status")
            if message.get("type") == "ack" and valid_cloud_ack(message, code, self.settings, body):
                return UploadResult("acknowledged", "render_persisted_ack", code,
                                    cloud_storage_ms=storage_ms(message), transport="wss")
            if message.get("type") == "error" and type(code) is int and 400 <= code <= 599:
                return UploadResult("retry" if retryable_status(code) else "rejected",
                                    "wss_server_error", code, transport="wss")
        except (ValueError, RecursionError, TimeoutError, OSError, WebSocketException):
            pass
        # The server may have committed, including when an ACK is missing or malformed.
        await self.failed("wss_ack_unconfirmed")
        return UploadResult("retry", "wss_ack_unconfirmed", transport="wss")

    async def upload(self, client: httpx.AsyncClient, body: str) -> tuple[UploadResult, int]:
        started = monotonic()
        result = await self.exchange(body)
        if result.outcome == "retry" and self.settings.wss_fallback:
            self.fallbacks += 1
            fallback, _ = await upload(client, self.settings, body)
            if result.reason == "wss_ack_unconfirmed" and fallback.outcome == "rejected":
                # Neither transport provided a trustworthy ACK; retain the batch.
                fallback = replace(fallback, outcome="retry", reason="wss_ack_unconfirmed")
            result = fallback
        return result, round((monotonic() - started) * 1000)
