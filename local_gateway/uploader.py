import asyncio
import json
import logging
import os
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from time import monotonic

import httpx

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
        ack = response.json()
        count = len(json.loads(batch_json)["reports"])
        return (
            isinstance(ack, dict)
            and response.status_code in (200, 201)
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
            and ack.get("duplicate") is (response.status_code == 200)
            and (response.status_code != 200 or ack["accepted_reports"] == 0)
        )
    except (ValueError, RecursionError):
        return False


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
            storage = response.json().get("storage_ms") if settings.backend_mode == "render-ingest" else None
            storage_ms = storage if type(storage) in (int, float) and 0 <= storage <= 3_600_000 else None
            result = UploadResult("acknowledged", reason, code, cloud_storage_ms=storage_ms)
        elif response.is_success:
            result = UploadResult("rejected", "invalid_ack", code)
        elif code in (408, 425, 429) or 500 <= code <= 599:
            result = UploadResult("retry", "http_error", code, response.headers.get("Retry-After"))
        else:
            result = UploadResult("rejected", "http_error", code)
    return result, round((monotonic() - started) * 1000)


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
