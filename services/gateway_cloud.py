"""Durable Gateway intake, provenance and recovery on the existing PostgreSQL backend."""

import asyncio
import hashlib
import hmac
import json
import logging
import os
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import ValidationError
from psycopg2 import Error as PostgresError
from psycopg2.extras import Json

from local_gateway.contracts import CLOUD_ACK_MESSAGE, CLOUD_BATCH_PATH, GatewayBatch, NodeReport, batch_digest, utc_ms

BATCH_PATH = CLOUD_BATCH_PATH
MAX_BODY_BYTES = 128 * 1024
logger = logging.getLogger(__name__)
_processing_db = ContextVar("gateway_cloud_processing_db", default=None)


class BorrowedTransaction:
    """Keep existing application helpers inside the durable worker's transaction."""

    def __init__(self, db):
        self.db = db

    def cursor(self, *args, **kwargs):
        return self.db.cursor(*args, **kwargs)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def close(self):
        pass


def processing_connection():
    return _processing_db.get()


@contextmanager
def bind_processing_connection(db):
    token = _processing_db.set(BorrowedTransaction(db))
    try:
        yield
    finally:
        _processing_db.reset(token)


def enabled() -> bool:
    return os.getenv("GATEWAY_CLOUD_ENABLED", "").lower() == "true"


def configured_tokens() -> dict[str, str]:
    try:
        tokens = json.loads(os.getenv("GATEWAY_CLOUD_TOKENS_JSON", "{}"))
    except ValueError:
        return {}
    if not isinstance(tokens, dict) or not all(
        isinstance(value, str) and len(value) >= 16
        and all(33 <= ord(char) <= 126 for char in value)
        for value in tokens.values()
    ):
        return {}
    return tokens if len(set(tokens.values())) == len(tokens) else {}


def authenticate(token: str | None) -> str:
    if not enabled():
        raise HTTPException(404, "Gateway cloud ingestion disabled")
    configured = configured_tokens()
    if not configured:
        raise HTTPException(503, "Gateway credentials unavailable")
    if token:
        identity = next(
            (gateway for gateway, expected in configured.items()
             if hmac.compare_digest(token.encode(), expected.encode())),
            None,
        )
        if identity is not None:
            return identity
    raise HTTPException(401, "Invalid Gateway credentials")


def report_key(report: NodeReport) -> str:
    if report.detected:
        return "event:" + report.event_id
    return "periodic:" + hashlib.sha256(report.model_dump_json().encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Job:
    id: int
    report: NodeReport
    received_at_ms: int
    attempts: int


class GatewayCloudStore:
    def __init__(self, connect):
        self.connect = connect

    def admit(self, batch: GatewayBatch) -> dict:
        started = monotonic()
        received = utc_ms()
        digest = batch_digest(batch.model_dump_json())
        gateway = batch.gateway_id
        count = len(batch.reports)
        with closing(self.connect()) as db, db, db.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO gateway_cloud_gateways VALUES (%s, %s, %s)
                ON CONFLICT (gateway_id) DO UPDATE SET last_received_at_ms =
                    GREATEST(gateway_cloud_gateways.last_received_at_ms, EXCLUDED.last_received_at_ms)
                """,
                (gateway, received, received),
            )
            cursor.execute(
                """
                INSERT INTO gateway_cloud_batches
                    (gateway_id, digest, payload, received_at_ms, report_count, accepted_reports)
                VALUES (%s, %s, %s, %s, %s, 0)
                ON CONFLICT DO NOTHING RETURNING digest
                """,
                (gateway, digest, Json(batch.model_dump(mode="json")), received, count),
            )
            repeated = cursor.fetchone() is None
            accepted = 0
            if not repeated:
                # Stable lock order for overlapping devices and report identities across Gateways.
                for report in sorted(batch.reports, key=lambda item: (item.device_id, report_key(item))):
                    accepted += self._store_report(cursor, gateway, report, received)
                cursor.execute(
                    """
                    UPDATE gateway_cloud_batches SET accepted_reports=%s, ingest_ms=%s
                    WHERE gateway_id=%s AND digest=%s
                    """,
                    (accepted, (monotonic() - started) * 1000, gateway, digest),
                )

        # The connection context commits above. Its failure prevents a success ACK.
        return {
            "status": "ok", "message": CLOUD_ACK_MESSAGE, "gateway_id": gateway,
            "digest": digest, "report_count": count, "accepted_reports": accepted,
            "duplicate": repeated, "received_at_ms": received,
            "storage_ms": (monotonic() - started) * 1000,
        }

    def _store_report(self, cursor, gateway: str, report: NodeReport, received: int) -> bool:
        device = report.device_id
        key = report_key(report)
        sort_time = report.event_time_ms if report.detected else report.timestamp_ms
        cursor.execute(
            """
            INSERT INTO gateway_cloud_reports
                (device_id, report_key, first_gateway_id, payload, received_at_ms, sort_time_ms,
                 next_attempt_at_ms)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (device_id, report_key) DO NOTHING RETURNING id
            """,
            (device, key, gateway, Json(report.model_dump(mode="json")), received, sort_time, received),
        )
        row = cursor.fetchone()
        inserted = row is not None
        if row is None:
            cursor.execute(
                "SELECT id FROM gateway_cloud_reports WHERE device_id=%s AND report_key=%s",
                (device, key),
            )
            row = cursor.fetchone()
        report_id = row["id"]
        cursor.execute(
            """
            INSERT INTO gateway_cloud_report_sources VALUES (%s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            (report_id, gateway, received),
        )
        cursor.execute(
            """
            INSERT INTO gateway_cloud_node_routes VALUES (%s, %s, %s, %s)
            ON CONFLICT (gateway_id, device_id) DO UPDATE SET
                timestamp_ms=GREATEST(gateway_cloud_node_routes.timestamp_ms, EXCLUDED.timestamp_ms),
                last_received_at_ms=GREATEST(gateway_cloud_node_routes.last_received_at_ms, EXCLUDED.last_received_at_ms)
            """,
            (gateway, device, report.timestamp_ms, received),
        )
        if inserted:
            cursor.execute(
                """
                INSERT INTO gateway_cloud_nodes VALUES (%s, %s, %s, %s)
                ON CONFLICT (device_id) DO UPDATE SET
                    gateway_id=EXCLUDED.gateway_id, report_id=EXCLUDED.report_id,
                    timestamp_ms=EXCLUDED.timestamp_ms
                WHERE (EXCLUDED.timestamp_ms, EXCLUDED.report_id) >
                      (gateway_cloud_nodes.timestamp_ms, gateway_cloud_nodes.report_id)
                """,
                (device, gateway, report_id, report.timestamp_ms),
            )
        return inserted

    def process_next(self, process):
        """Commit the job and the existing event/fusion/track writes together."""
        with closing(self.connect()) as db, db, db.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, payload, received_at_ms, attempts FROM gateway_cloud_reports
                WHERE processed_at_ms IS NULL AND next_attempt_at_ms <= %s
                ORDER BY sort_time_ms, id LIMIT 1 FOR NO KEY UPDATE SKIP LOCKED
                """,
                (utc_ms(),),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            job = Job(row["id"], NodeReport.model_validate(row["payload"]), row["received_at_ms"], row["attempts"])
            cursor.execute("SAVEPOINT gateway_job")
            try:
                with bind_processing_connection(db):
                    result = process(job, cursor)
                cursor.execute(
                    """
                    UPDATE gateway_cloud_reports SET processed_at_ms=%s, canonical_event_id=%s,
                        processing_result=%s, metrics=%s, last_error=NULL
                    WHERE id=%s
                    """,
                    (utc_ms(), result.get("canonical_event_id"), result["outcome"],
                     Json(result["metrics"]), job.id),
                )
                cursor.execute("RELEASE SAVEPOINT gateway_job")
                return result
            except Exception as error:
                cursor.execute("ROLLBACK TO SAVEPOINT gateway_job")
                delay_ms = min(60_000, 1000 * 2 ** min(job.attempts, 6))
                cursor.execute(
                    """
                    UPDATE gateway_cloud_reports SET attempts=attempts+1, next_attempt_at_ms=%s,
                        last_error=%s WHERE id=%s
                    """,
                    (utc_ms() + delay_ms, type(error).__name__, job.id),
                )
                logger.warning("Gateway report %s will retry after %s", job.id, type(error).__name__)
                return {"retry": True}

    def status(self) -> list[dict]:
        with closing(self.connect()) as db, db, db.cursor() as cursor:
            cursor.execute(
                """
                SELECT g.gateway_id, g.last_received_at_ms,
                       COALESCE(jsonb_agg(jsonb_build_object(
                         'device_id', r.device_id, 'timestamp_ms', r.timestamp_ms
                       ) ORDER BY r.device_id) FILTER (WHERE r.device_id IS NOT NULL), '[]') AS nodes
                FROM gateway_cloud_gateways g LEFT JOIN gateway_cloud_node_routes r USING (gateway_id)
                GROUP BY g.gateway_id ORDER BY g.gateway_id
                """
            )
            return [dict(row) for row in cursor.fetchall()]

    def diagnostics(self, gateway_id: str) -> dict:
        with closing(self.connect()) as db, db, db.cursor() as cursor:
            cursor.execute(
                """
                SELECT count(*) AS batches, COALESCE(sum(report_count), 0) AS batch_reports,
                    max(received_at_ms) AS last_batch_at_ms
                FROM gateway_cloud_batches WHERE gateway_id=%s
                """, (gateway_id,),
            )
            result = dict(cursor.fetchone())
            cursor.execute(
                """
                SELECT count(*) FILTER (WHERE r.processed_at_ms IS NULL) AS pending,
                    count(*) FILTER (WHERE r.processed_at_ms IS NOT NULL) AS processed,
                    COALESCE(sum(r.attempts), 0) AS processing_retries
                FROM gateway_cloud_report_sources s JOIN gateway_cloud_reports r ON r.id=s.report_id
                WHERE s.gateway_id=%s
                """, (gateway_id,),
            )
            return {**result, **cursor.fetchone(), "gateway_id": gateway_id}

    def has_fused_event(self, event_id: str) -> bool:
        with closing(self.connect()) as db, db, db.cursor() as cursor:
            cursor.execute(
                """SELECT 1 FROM gateway_cloud_reports WHERE canonical_event_id=%s
                   AND processing_result IN ('fused_live', 'fused_historical') LIMIT 1""",
                (event_id,),
            )
            return cursor.fetchone() is not None

    def group_sources(self, group_ids: list[str]) -> dict[str, list[str]]:
        if not group_ids:
            return {}
        with closing(self.connect()) as db, db, db.cursor() as cursor:
            cursor.execute(
                """
                SELECT o.group_id, array_agg(DISTINCT s.gateway_id ORDER BY s.gateway_id) AS gateway_ids
                FROM event_group_observations o
                JOIN gateway_cloud_reports r ON r.canonical_event_id=o.event_id
                JOIN gateway_cloud_report_sources s ON s.report_id=r.id
                WHERE o.group_id=ANY(%s::uuid[]) GROUP BY o.group_id
                """, (group_ids,),
            )
            return {str(row["group_id"]): row["gateway_ids"] for row in cursor.fetchall()}


class GatewayCloud:
    def __init__(self, store, process, broadcast, *, paused, processing_lock):
        self.store = store
        self.process = process
        self.broadcast = broadcast
        self.paused = paused
        self.processing_lock = processing_lock
        self.wakeup = None
        self.router = APIRouter()
        self.router.add_api_route(BATCH_PATH, self.ingest, methods=["POST"])
        self.router.add_api_route("/api/gateway/v1/status", self.status, methods=["GET"])
        self.router.add_api_route("/api/gateway/v1/diagnostics/{gateway_id}", self.diagnostics, methods=["GET"])

    async def ingest(
        self, request: Request, response: Response,
        token: Annotated[str | None, Header(alias="x-upload-token")] = None,
    ) -> dict:
        identity = authenticate(token)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BODY_BYTES:
                raise HTTPException(413, "Gateway batch too large")
            body.extend(chunk)
        try:
            batch = GatewayBatch.model_validate_json(body)
            if any("\0" in value for value in (
                batch.gateway_id,
                *(value for report in batch.reports for value in
                  (report.device_id, report.event_id or "", report.label or "")),
            )):
                raise ValueError("NUL in Gateway identifier or label")
        except (ValidationError, ValueError):
            raise HTTPException(422, "Invalid Gateway batch") from None
        if batch.gateway_id != identity:
            raise HTTPException(403, "Gateway identity mismatch")
        try:
            result = await asyncio.to_thread(self.store.admit, batch)
        except PostgresError:
            logger.warning("Gateway admission database error")
            raise HTTPException(503, "Gateway storage unavailable") from None
        if self.wakeup is not None:
            self.wakeup.set()
        response.status_code = 200 if result["duplicate"] else 201
        return result

    def status(self, response: Response) -> dict:
        if not enabled():
            raise HTTPException(404, "Gateway cloud ingestion disabled")
        response.headers["Cache-Control"] = "no-store"
        try:
            return {"gateways": self.store.status()}
        except PostgresError:
            raise HTTPException(503, "Gateway storage unavailable") from None

    def diagnostics(
        self, gateway_id: str, response: Response,
        token: Annotated[str | None, Header(alias="x-upload-token")] = None,
    ) -> dict:
        if gateway_id != authenticate(token):
            raise HTTPException(403, "Gateway identity mismatch")
        response.headers["Cache-Control"] = "no-store"
        try:
            return self.store.diagnostics(gateway_id)
        except PostgresError:
            raise HTTPException(503, "Gateway storage unavailable") from None

    def process_next(self):
        with self.processing_lock:
            return self.store.process_next(self.process)

    async def run(self):
        self.wakeup = asyncio.Event()
        try:
            while True:
                self.wakeup.clear()
                if not self.paused():
                    try:
                        result = await asyncio.to_thread(self.process_next)
                        if result is not None:
                            if not result.get("retry"):
                                await self.broadcast(result)
                            continue
                    except (PostgresError, HTTPException):
                        logger.warning("Gateway worker database temporarily unavailable")
                try:
                    await asyncio.wait_for(self.wakeup.wait(), 0.25)
                except TimeoutError:
                    pass
        finally:
            self.wakeup = None
