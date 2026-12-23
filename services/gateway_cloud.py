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

from fastapi import APIRouter, Header, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from pydantic import ValidationError
from psycopg2 import Error as PostgresError
from psycopg2.extras import Json, execute_values

from local_gateway.contracts import CLOUD_ACK_MESSAGE, CLOUD_BATCH_PATH, CLOUD_WS_PATH, GatewayBatch, NodeReport, batch_digest, utc_ms

from services import gateway_latency

BATCH_PATH = CLOUD_BATCH_PATH
MAX_BODY_BYTES = 128 * 1024
logger = logging.getLogger('uvicorn.error').getChild('gateway_cloud')
_processing_db = ContextVar("gateway_cloud_processing_db", default=None)


class BorrowedTransaction:
    """Keep existing application helpers inside the durable worker's transaction."""

    def __init__(self, db):
        self.db = db

    def cursor(self, *args, **kwargs):
        return gateway_latency.instrument(self.db.cursor(*args, **kwargs))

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
    timing: dict | None = None


class GatewayCloudStore:
    def __init__(self, connect):
        self.connect = connect

    def admit(self, batch: GatewayBatch, validation_ms: float | None = None) -> dict:
        started = monotonic()
        profile = {} if validation_ms is not None else None
        with gateway_latency.measure(profile):
            return self._admit(batch, started, profile, validation_ms)

    def _admit(self, batch, started, profile, validation_ms):
        received = utc_ms()
        digest = batch_digest(batch.model_dump_json())
        gateway = batch.gateway_id
        count = len(batch.reports)
        with closing(self.connect()) as db, db, gateway_latency.instrument(db.cursor()) as cursor:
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
                accepted = self._store_reports(
                    cursor, gateway, batch.reports, received,
                    {"boot": gateway_latency.BOOT, "received_mono": started} if profile is not None else None,
                )
                cursor.execute(
                    """
                    UPDATE gateway_cloud_batches SET accepted_reports=%s, ingest_ms=%s
                    WHERE gateway_id=%s AND digest=%s
                    """,
                    (accepted, (monotonic() - started) * 1000, gateway, digest),
                )

            before_commit = monotonic()
        # The connection context commits above. Its failure prevents a success ACK.
        result = {
            "status": "ok", "message": CLOUD_ACK_MESSAGE, "gateway_id": gateway,
            "digest": digest, "report_count": count, "accepted_reports": accepted,
            "duplicate": repeated, "received_at_ms": received,
            "storage_ms": (monotonic() - started) * 1000,
        }

        if profile is not None:
            gateway_latency.note_commit(started)
            result["diagnostics"] = {**profile, "api_validation_ms": validation_ms,
                                     "commit_ms": (monotonic() - before_commit) * 1000}
            logger.info("Gateway admission reports=%d sql_calls=%d sql_io_ms=%.3f commit_ms=%.3f validation_ms=%.3f",
                        count, profile["sql_calls"], profile["sql_io_ms"], result["diagnostics"]["commit_ms"],
                        validation_ms)
        return result

    def _store_reports(self, cursor, gateway: str, reports: list[NodeReport], received: int, timing) -> int:
        unique = {}
        latest_routes = {}
        for report in reports:
            unique.setdefault((report.device_id, report_key(report)), report)
            latest_routes[report.device_id] = max(latest_routes.get(report.device_id, 0), report.timestamp_ms)
        ordered = sorted(unique.items())
        inserted = execute_values(
            cursor,
            """
            INSERT INTO gateway_cloud_reports
                (device_id, report_key, first_gateway_id, payload, received_at_ms, sort_time_ms, next_attempt_at_ms, metrics)
            VALUES %s ON CONFLICT (device_id, report_key) DO NOTHING
            RETURNING device_id, report_key, id
            """,
            [(device, key, gateway, Json(report.model_dump(mode="json")), received,
              report.event_time_ms if report.detected else report.timestamp_ms, received,
              Json(timing) if timing is not None else None)
             for (device, key), report in ordered],
            fetch=True,
        )
        # A separate statement takes a fresh snapshot for concurrent inserts that won the conflict.
        execute_values(
            cursor,
            """
            INSERT INTO gateway_cloud_report_sources
            SELECT r.id, v.gateway_id, v.received FROM (VALUES %s) v(device_id, report_key, gateway_id, received)
            JOIN gateway_cloud_reports r USING (device_id, report_key)
            ORDER BY r.id ON CONFLICT DO NOTHING
            """,
            [(device, key, gateway, received) for (device, key), _ in ordered],
        )
        execute_values(
            cursor,
            """
            INSERT INTO gateway_cloud_node_routes VALUES %s
            ON CONFLICT (gateway_id, device_id) DO UPDATE SET
                timestamp_ms=GREATEST(gateway_cloud_node_routes.timestamp_ms, EXCLUDED.timestamp_ms),
                last_received_at_ms=GREATEST(gateway_cloud_node_routes.last_received_at_ms, EXCLUDED.last_received_at_ms)
            """,
            [(gateway, device, stamp, received) for device, stamp in sorted(latest_routes.items())],
        )
        newest = {}
        for row in inserted:
            device = row["device_id"]
            stamp = unique[device, row["report_key"]].timestamp_ms
            newest[device] = max(newest.get(device, (0, 0)), (stamp, row["id"]))
        if newest:
            execute_values(
                cursor,
                """
                INSERT INTO gateway_cloud_nodes VALUES %s
                ON CONFLICT (device_id) DO UPDATE SET gateway_id=EXCLUDED.gateway_id,
                    report_id=EXCLUDED.report_id, timestamp_ms=EXCLUDED.timestamp_ms
                WHERE (EXCLUDED.timestamp_ms, EXCLUDED.report_id) >
                      (gateway_cloud_nodes.timestamp_ms, gateway_cloud_nodes.report_id)
                """,
                [(device, gateway, row_id, stamp) for device, (stamp, row_id) in sorted(newest.items())],
            )
        return len(inserted)

    def process_ready(self, process, chunk_size: int, *, drain_backlog: bool = False):
        """Preserve event order and isolate each job with a savepoint inside a bounded commit."""
        results = []
        with closing(self.connect()) as db, db, db.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, payload, received_at_ms, attempts, metrics FROM gateway_cloud_reports
                WHERE processed_at_ms IS NULL AND next_attempt_at_ms <= %s
                ORDER BY sort_time_ms, id LIMIT %s FOR NO KEY UPDATE SKIP LOCKED
                """,
                (utc_ms(), chunk_size),
            )
            rows = cursor.fetchall()
            # Keep the first commit quick after idle. When another full batch is
            # ready, two ordered reports can share the claim and commit overhead.
            if drain_backlog and chunk_size > 1 and len(rows) == chunk_size:
                rows = rows[:2]
                budget = 0.100
            else:
                budget = 0.025
            deadline = monotonic() + budget
            for row in rows:
                result = self._process_job(db, cursor, process, row)
                if not result.get("retry"):
                    results.append(result)
                if monotonic() >= deadline:
                    break
        return results, bool(rows)

    def _process_job(self, db, cursor, process, row):
        timing = row["metrics"] or {}
        job = Job(row["id"], NodeReport.model_validate(row["payload"]), row["received_at_ms"], row["attempts"], timing)
        profile = None
        if gateway_latency.enabled():
            profile = {"cloud_receive_to_worker_ms": max(0, utc_ms() - job.received_at_ms),
                       "queue_clock": "backend_wall_clock",
                       "intentional_fusion_wait_ms": 0}
            if timing.get("boot") == gateway_latency.BOOT:
                worker_start = monotonic()
                receipt = timing["received_mono"]
                profile.update(cloud_receive_to_worker_ms=(worker_start - receipt) * 1000,
                               queue_clock="process_monotonic")
                admitted_at = gateway_latency.committed_at(receipt)
                if admitted_at is not None:
                    profile["post_ingest_wait_ms"] = max(0, (worker_start - admitted_at) * 1000)
            cursor = gateway_latency.TimedCursor(cursor, profile)
        cursor.execute("SAVEPOINT gateway_job")
        try:
            with bind_processing_connection(db), gateway_latency.measure(profile):
                result = process(job, cursor)
            if profile is not None:
                result["metrics"].update(profile)
            cursor.execute(
                """
                UPDATE gateway_cloud_reports SET processed_at_ms=%s, canonical_event_id=%s,
                    processing_result=%s, metrics=%s, last_error=NULL
                WHERE id=%s;
                RELEASE SAVEPOINT gateway_job
                """,
                (utc_ms(), result.get("canonical_event_id"), result["outcome"],
                 Json(result["metrics"]), job.id),
            )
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

    def event_groups(self, event_ids: list[str]) -> dict[str, str]:
        if not event_ids:
            return {}
        with closing(self.connect()) as db, db, db.cursor() as cursor:
            cursor.execute(
                """
                SELECT o.event_id, o.group_id
                FROM event_group_observations o
                WHERE o.event_id=ANY(%s) AND EXISTS (
                    SELECT 1 FROM gateway_cloud_reports r WHERE r.canonical_event_id=o.event_id
                )
                """, (event_ids,),
            )
            return {row["event_id"]: str(row["group_id"]) for row in cursor.fetchall()}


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
        self.router.add_api_websocket_route(CLOUD_WS_PATH, self.websocket_ingest)
        self.router.add_api_route("/api/gateway/v1/status", self.status, methods=["GET"])
        self.router.add_api_route("/api/gateway/v1/diagnostics/{gateway_id}", self.diagnostics, methods=["GET"])

    async def ingest(
        self, request: Request, response: Response,
        token: Annotated[str | None, Header(alias="x-upload-token")] = None,
    ) -> dict:
        started = monotonic()
        identity = authenticate(token)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BODY_BYTES:
                raise HTTPException(413, "Gateway batch too large")
            body.extend(chunk)
        result = await self.admit_body(identity, body, started)
        response.status_code = 200 if result["duplicate"] else 201
        return result

    async def admit_body(self, identity: str, body: bytes | bytearray, started: float) -> dict:
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(413, "Gateway batch too large")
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
            validation_ms = (monotonic() - started) * 1000 if gateway_latency.enabled() else None
            result = await asyncio.to_thread(self.store.admit, batch, validation_ms)
        except PostgresError:
            logger.warning("Gateway admission database error")
            raise HTTPException(503, "Gateway storage unavailable") from None
        if self.wakeup is not None:
            self.wakeup.set()
        if validation_ms is not None:
            logger.info("Gateway batch digest=%s received_mono=%.9f", result["digest"], started)
        return result

    async def websocket_ingest(self, websocket: WebSocket):
        """A persistent authenticated channel; each text frame is one unchanged GatewayBatch."""
        token = websocket.headers.get("x-upload-token")
        try:
            identity = authenticate(token)
        except HTTPException:
            # Deny the upgrade for disabled ingestion or invalid credentials.
            await websocket.close(code=1008)
            return

        await websocket.accept()
        try:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    return
                text = message.get("text")
                if text is None:
                    await websocket.send_json({
                        "type": "error", "http_status": 422, "detail": "Gateway batch must be a text frame"
                    })
                    continue
                if len(text.encode("utf-8")) > MAX_BODY_BYTES:
                    await websocket.close(code=1009)
                    return
                started = monotonic()
                try:
                    # Keep authorization and storage identical to the HTTPS route.
                    if authenticate(token) != identity:
                        raise HTTPException(403, "Gateway identity mismatch")
                    result = await self.admit_body(identity, text.encode("utf-8"), started)
                except HTTPException as exc:
                    await websocket.send_json({
                        "type": "error", "http_status": exc.status_code, "detail": exc.detail,
                    })
                    if exc.status_code in (401, 403, 404):
                        await websocket.close(code=1008)
                        return
                else:
                    await websocket.send_json({
                        "type": "ack", "http_status": 200 if result["duplicate"] else 201, **result,
                    })
        except (WebSocketDisconnect, OSError):
            # A commit may have succeeded even when the ACK could not arrive.
            # The next submission uses the same persistent batch digest.
            return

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

    def process_ready(self, *, drain_backlog: bool = False):
        with self.processing_lock:
            return self.store.process_ready(self.process, self.chunk_size, drain_backlog=drain_backlog)

    async def publish(self, queue):
        while True:
            result = await queue.get()
            started = monotonic()
            try:
                await self.broadcast(result)
            except Exception:
                logger.exception("Gateway notification failed; durable result remains available")
            if gateway_latency.enabled():
                logger.info("Gateway notification event=%s queue_ms=%.2f publish_ms=%.2f",
                            result.get("canonical_event_id"), (started - result["publish_queued"]) * 1000,
                            (monotonic() - started) * 1000)

    async def run(self):
        try:
            self.chunk_size = max(1, min(8, int(os.getenv("GATEWAY_CLOUD_WORK_CHUNK", "4"))))
        except ValueError:
            self.chunk_size = 4
        self.wakeup = asyncio.Event()
        # Ordered, bounded notifications run after commit without serializing the database
        # worker on websocket I/O. A reconnect still uses the durable REST snapshot.
        queue = asyncio.Queue(maxsize=64)
        publisher = asyncio.create_task(self.publish(queue))
        drain_backlog = False
        try:
            while True:
                self.wakeup.clear()
                if not self.paused():
                    try:
                        results, had_jobs = await asyncio.to_thread(self.process_ready, drain_backlog=drain_backlog)
                        for result in results:
                            result["publish_queued"] = monotonic()
                            await queue.put(result)
                        if had_jobs:
                            drain_backlog = True
                            continue
                    except (PostgresError, HTTPException):
                        logger.warning("Gateway worker database temporarily unavailable")
                drain_backlog = False
                try:
                    await asyncio.wait_for(self.wakeup.wait(), 0.25)
                except TimeoutError:
                    pass
        finally:
            self.wakeup = None
            publisher.cancel()
            await asyncio.gather(publisher, return_exceptions=True)
