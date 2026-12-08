import asyncio
import json
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from time import monotonic

import httpx

from .config import Settings
from .contracts import utc_ms

ACK_MESSAGE = "gateway payload received"


@dataclass(frozen=True)
class UploadResult:
    outcome: str
    reason: str
    http_status: int | None = None
    retry_after: str | None = None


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


async def upload(
    client: httpx.AsyncClient, settings: Settings, batch_json: str
) -> tuple[UploadResult, int]:
    started = monotonic()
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
        if response.is_success and matching_ack(response, batch_json):
            reason = "mock_backend_ack" if settings.backend_mode == "mock" else "render_test_api_ack"
            result = UploadResult("acknowledged", reason, code)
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
