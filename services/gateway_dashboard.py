"""Opt-in dashboard view of recent Gateway reports."""

import hmac
import os
import re
from collections import OrderedDict
from threading import Lock
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import ValidationError

from local_gateway.contracts import MAX_NODES, GatewayBatch, utc_ms

FEED_PATH = "/api/gateway-dashboard/reports"
OVERVIEW_PATH = "/api/gateway-dashboard/overview"
OVERVIEW_EVENT_LIMIT = 5
REPORT_FRESHNESS_MS = 90_000
MAX_BATCHES = 32
MAX_BODY_BYTES = 128 * 1024
MAX_DISPLAYED_REPORTS = 100
DIGEST = re.compile("[0-9a-f]{64}")
TOKENS = {
    "read": "GATEWAY_DASHBOARD_READ_TOKEN",
    "write": "GATEWAY_DASHBOARD_WRITE_TOKEN",
}

router = APIRouter(include_in_schema=False)


def enabled() -> bool:
    if os.environ.get("GATEWAY_DASHBOARD_ENABLED", "").lower() != "true":
        return False
    # Keep read access separate from the uploader. Both credentials must be configured.
    read, write = (os.environ.get(name, "") for name in TOKENS.values())
    return (
        read != write
        and re.fullmatch(r"[!-~]{16,}", read) is not None
        and re.fullmatch(r"[!-~]{16,}", write) is not None
    )


def overview_enabled() -> bool:
    return enabled() and os.environ.get("GATEWAY_DASHBOARD_OVERVIEW_ENABLED", "").lower() == "true"


async def authorize_read(
    token: Annotated[str | None, Header(alias="x-gateway-dashboard-read-token")] = None,
) -> None:
    authorize("read", token)


async def authorize_write(
    token: Annotated[str | None, Header(alias="x-gateway-dashboard-write-token")] = None,
) -> None:
    authorize("write", token)


def authorize(action: str, token: str | None) -> None:
    if not enabled():
        raise HTTPException(status_code=404, detail="Gateway dashboard feed disabled")
    expected = os.environ[TOKENS[action]]
    if token is None or not hmac.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(
            status_code=401, detail="Invalid Gateway dashboard token",
            headers={"Cache-Control": "no-store"},
        )


class RecentGatewayReports:
    """Bounded process-local test feed. No event, device, or fusion database access."""

    def __init__(self):
        self._batches = OrderedDict()
        self._lock = Lock()

    def record(self, digest: str, batch: GatewayBatch) -> bool:
        received_at = utc_ms()
        rows = [
            {
                **report.model_dump(
                    exclude={"gps_time_ms", "latitude", "longitude"},
                    mode="json",
                ),
                "gateway_id": batch.gateway_id,
                "received_at_ms": received_at,
            }
            for report in batch.reports
        ]
        with self._lock:
            key = (batch.gateway_id, digest)
            if key in self._batches:
                return False
            self._batches[key] = rows
            if len(self._batches) > MAX_BATCHES:
                self._batches.popitem(last=False)
            return True

    def snapshot(self) -> dict:
        with self._lock:
            reports = [row for batch in self._batches.values() for row in batch]
        reports.sort(key=lambda row: (row["timestamp_ms"], row["received_at_ms"]), reverse=True)
        latest = {}
        for report in reports:
            latest.setdefault((report["gateway_id"], report["device_id"]), report)
        events = [row for row in reports if row["detected"]]
        events.sort(key=lambda row: row["event_time_ms"], reverse=True)
        return {
            "total_reports": len(reports),
            "nodes": list(latest.values()),
            "events": events[:MAX_DISPLAYED_REPORTS],
            "reports": reports[:MAX_DISPLAYED_REPORTS],
        }


feed = RecentGatewayReports()


@router.get(OVERVIEW_PATH)
def read_overview(response: Response) -> dict:
    if not overview_enabled():
        raise HTTPException(status_code=404, detail="Gateway overview disabled")
    snapshot = feed.snapshot()
    now = utc_ms()
    nodes = {}
    for report in snapshot["nodes"]:
        device = report["device_id"]
        if device in nodes:
            continue
        timestamp = report["timestamp_ms"]
        nodes[device] = {
            "device_id": device,
            "timestamp_ms": timestamp,
            "recent": -5_000 <= now - timestamp <= REPORT_FRESHNESS_MS,
        }
        if len(nodes) == MAX_NODES:
            break
    events = [
        {
            "device_id": event["device_id"],
            "event_time_ms": event["event_time_ms"],
            "label": event["label"],
            "confidence": event["confidence"],
        }
        for event in snapshot["events"][:OVERVIEW_EVENT_LIMIT]
    ]
    response.headers["Cache-Control"] = "no-store"
    return {"nodes": list(nodes.values()), "events": events}


@router.get(FEED_PATH, dependencies=[Depends(authorize_read)])
def read_feed(response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return feed.snapshot()


@router.post(FEED_PATH, dependencies=[Depends(authorize_write)])
async def ingest_feed(
    request: Request,
    response: Response,
    digest: Annotated[str | None, Header(alias="idempotency-key")] = None,
) -> dict:
    if digest is None or not DIGEST.fullmatch(digest):
        raise HTTPException(status_code=422, detail="Invalid batch idempotency key")

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Gateway batch too large")
        body.extend(chunk)
    try:
        batch = GatewayBatch.model_validate_json(body)
    except ValidationError:
        raise HTTPException(status_code=422, detail="Invalid Gateway batch") from None

    added = feed.record(digest, batch)
    response.headers["Cache-Control"] = "no-store"
    return {"status": "ok", "report_count": len(batch.reports), "duplicate": not added}
