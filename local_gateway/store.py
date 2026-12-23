import hashlib
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .contracts import MAX_NODES, MAX_REPORTS, SCHEMA_VERSION, GatewayBatch, NodeReport, utc_ms

SCHEMA = """
CREATE TABLE IF NOT EXISTS queue_identity (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    gateway_id TEXT NOT NULL,
    backend_mode TEXT NOT NULL,
    backend_url TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY,
    body TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'sending', 'delivered', 'failed')),
    available_at_ms INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    result_at_ms INTEGER,
    outcome TEXT,
    reason TEXT,
    http_status INTEGER,
    latency_ms INTEGER,
    cloud_storage_ms REAL,
    transport TEXT
);
CREATE INDEX IF NOT EXISTS outbox_active ON outbox(id) WHERE state IN ('pending', 'sending');
CREATE INDEX IF NOT EXISTS outbox_result ON outbox(result_at_ms DESC, id DESC);
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY,
    device_id TEXT NOT NULL,
    identity TEXT NOT NULL,
    body TEXT NOT NULL,
    queued_at_ms INTEGER NOT NULL,
    duplicates INTEGER NOT NULL DEFAULT 0,
    outbox_id INTEGER REFERENCES outbox(id),
    UNIQUE(device_id, identity)
);
CREATE INDEX IF NOT EXISTS inbox_unbatched ON inbox(id) WHERE outbox_id IS NULL;
CREATE INDEX IF NOT EXISTS inbox_outbox ON inbox(outbox_id);
CREATE TABLE IF NOT EXISTS firmware_receipts (
    digest TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    raw_json TEXT NOT NULL,
    timestamp_source TEXT NOT NULL,
    source_address TEXT NOT NULL,
    first_received_at_ms INTEGER NOT NULL,
    last_received_at_ms INTEGER NOT NULL,
    datagrams INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS firmware_receipts_device ON firmware_receipts(device_id, sequence);
"""


@dataclass(frozen=True)
class UploadClaim:
    outbox_id: int
    body: str
    attempt: int


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self, *, write: bool = False):
        with closing(sqlite3.connect(self.path, timeout=5)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA synchronous = FULL")
            with connection:
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield connection

    def initialize(self, gateway_id: str, backend_mode: str, backend_url: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5)) as connection:
            connection.execute("PRAGMA journal_mode = WAL").fetchone()
            connection.executescript(SCHEMA)

        expected = (gateway_id, backend_mode, backend_url)
        with self.connect(write=True) as connection:
            columns = {column["name"] for column in connection.execute("PRAGMA table_info(outbox)")}
            if "cloud_storage_ms" not in columns:
                connection.execute("ALTER TABLE outbox ADD COLUMN cloud_storage_ms REAL")
            if "transport" not in columns:
                connection.execute("ALTER TABLE outbox ADD COLUMN transport TEXT")
            connection.execute(
                "INSERT INTO queue_identity VALUES (1, ?, ?, ?) ON CONFLICT DO NOTHING", expected
            )
            stored = connection.execute(
                "SELECT gateway_id, backend_mode, backend_url FROM queue_identity"
            ).fetchone()
            if tuple(stored) != expected:
                raise ValueError("Use a separate GATEWAY_DB_PATH when changing gateway or destination")

    def receive(self, report: NodeReport, *, firmware: dict | None = None) -> bool:
        body = report.model_dump_json()
        if report.detected:
            identity = f"event:{report.event_id}"
        else:
            identity = "periodic:" + hashlib.sha256(body.encode("utf-8")).hexdigest()

        with self.connect(write=True) as connection:
            if firmware is not None:
                received = utc_ms()
                connection.execute(
                    """
                    INSERT INTO firmware_receipts VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                    ON CONFLICT(digest) DO UPDATE SET
                        last_received_at_ms=excluded.last_received_at_ms,
                        datagrams=firmware_receipts.datagrams+1
                    """,
                    (firmware["digest"], report.device_id, firmware["sequence"], firmware["raw_json"],
                     firmware["timestamp_source"], firmware["source_address"], received, received),
                )
            result = connection.execute(
                """
                INSERT INTO inbox(device_id, identity, body, queued_at_ms) VALUES (?, ?, ?, ?)
                ON CONFLICT(device_id, identity) DO NOTHING
                """,
                (report.device_id, identity, body, utc_ms()),
            )
            if result.rowcount == 1:
                return True
            connection.execute(
                "UPDATE inbox SET duplicates = duplicates + 1 WHERE device_id = ? AND identity = ?",
                (report.device_id, identity),
            )
            return False

    def build(
        self, gateway_id: str, interval_ms: int, event_coalesce_ms: int | None = None,
    ) -> tuple[bool, int | None]:
        with self.connect(write=True) as connection:
            rows = connection.execute(
                """
                SELECT id, device_id, body, queued_at_ms, identity FROM inbox
                WHERE outbox_id IS NULL ORDER BY id LIMIT ?
                """,
                (MAX_REPORTS,),
            ).fetchall()
            if not rows:
                return False, None
            now = utc_ms()
            routine_deadline = rows[0]["queued_at_ms"] + interval_ms
            deadline = routine_deadline
            prefix = []
            nodes = set()
            for row in rows:
                device_id = row["device_id"]
                if len(nodes) == MAX_NODES and device_id not in nodes:
                    break
                prefix.append(row)
                nodes.add(device_id)
                if event_coalesce_ms is not None and row["identity"].startswith("event:"):
                    deadline = min(deadline, row["queued_at_ms"] + event_coalesce_ms)
            full = len(rows) == MAX_REPORTS or len(prefix) < len(rows)
            if not full and event_coalesce_ms and deadline < routine_deadline and now < routine_deadline:
                # Grow the in-memory-free inbox batch while the persistent HTTP
                # uploader is busy. A completed attempt wakes this builder again.
                is_uploading = connection.execute(
                    """SELECT 1 FROM outbox WHERE state='sending'
                       OR (state='pending' AND available_at_ms <= ?) LIMIT 1""",
                    (now,),
                ).fetchone()
                if is_uploading:
                    deadline = routine_deadline
            if not full and now < deadline:
                return False, deadline

            reports = [NodeReport.model_validate_json(row["body"]) for row in prefix]
            body = GatewayBatch(
                schema_version=SCHEMA_VERSION, gateway_id=gateway_id, reports=reports
            ).model_dump_json()
            outbox_id = connection.execute(
                "INSERT INTO outbox(body, state, available_at_ms) VALUES (?, 'pending', ?)",
                (body, now),
            ).lastrowid
            connection.executemany(
                "UPDATE inbox SET outbox_id = ? WHERE id = ?",
                ((outbox_id, row["id"]) for row in prefix),
            )
            return True, None

    def claim(self, lease_ms: int) -> tuple[UploadClaim | None, int | None]:
        with self.connect(write=True) as connection:
            row = connection.execute(
                """
                SELECT id, body, attempts, available_at_ms FROM outbox
                WHERE state IN ('pending', 'sending') ORDER BY id LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None, None
            now = utc_ms()
            if row["available_at_ms"] > now:
                return None, row["available_at_ms"]
            attempt = row["attempts"] + 1
            connection.execute(
                "UPDATE outbox SET state = 'sending', attempts = ?, available_at_ms = ? WHERE id = ?",
                (attempt, now + lease_ms, row["id"]),
            )
            return UploadClaim(row["id"], row["body"], attempt), None

    def finish(
        self,
        claim: UploadClaim,
        *,
        outcome: str,
        reason: str,
        http_status: int | None,
        latency_ms: int,
        retry_ms: int | None,
        cloud_storage_ms: float | None = None,
        transport: str | None = None,
    ) -> None:
        now = utc_ms()
        state = {"acknowledged": "delivered", "retry": "pending", "rejected": "failed"}[outcome]
        with self.connect(write=True) as connection:
            connection.execute(
                """
                UPDATE outbox SET state = ?, available_at_ms = ?, result_at_ms = ?, outcome = ?,
                    reason = ?, http_status = ?, latency_ms = ?, cloud_storage_ms = ?, transport = ?,
                    error_count = error_count + ?
                WHERE id = ? AND state = 'sending' AND attempts = ?
                """,
                (
                    state, None if retry_ms is None else now + retry_ms, now, outcome,
                    reason, http_status, latency_ms, cloud_storage_ms, transport, int(state != "delivered"),
                    claim.outbox_id, claim.attempt,
                ),
            )

    def stats(self) -> dict:
        with self.connect() as connection:
            received = dict(connection.execute(
                """
                SELECT COUNT(*) AS received_reports, COUNT(DISTINCT device_id) AS distinct_nodes,
                    COALESCE(SUM(duplicates), 0) AS duplicate_reports FROM inbox
                """
            ).fetchone())
            queue = dict(connection.execute(
                """
                SELECT COUNT(*) FILTER (
                    WHERE outbox.state IN ('pending', 'sending') OR inbox.outbox_id IS NULL
                ) AS pending_reports,
                COUNT(*) FILTER (WHERE outbox.state = 'failed') AS failed_reports,
                MIN(inbox.queued_at_ms) FILTER (
                    WHERE outbox.state IN ('pending', 'sending') OR inbox.outbox_id IS NULL
                ) AS oldest_pending_at_ms
                FROM inbox LEFT JOIN outbox ON outbox.id = inbox.outbox_id
                """
            ).fetchone())
            batches = dict(connection.execute(
                """
                SELECT COUNT(*) FILTER (WHERE state = 'delivered') AS delivered_batches,
                    COUNT(*) FILTER (WHERE state = 'failed') AS failed_batches,
                    COALESCE(SUM(MAX(attempts - 1, 0)), 0) AS retries,
                    COALESCE(SUM(error_count), 0) AS errors
                FROM outbox
                """
            ).fetchone())
            latest = connection.execute(
                """
                SELECT outcome, reason, http_status, latency_ms, cloud_storage_ms, transport, result_at_ms
                FROM outbox WHERE result_at_ms IS NOT NULL ORDER BY result_at_ms DESC, id DESC LIMIT 1
                """
            ).fetchone()

        oldest = queue.pop("oldest_pending_at_ms")
        return {
            **received, **queue, **batches,
            "oldest_pending_age_ms": None if oldest is None else max(0, utc_ms() - oldest),
            "last_upload": None if latest is None else dict(latest),
        }

    def firmware_stats(self) -> dict:
        with self.connect() as connection:
            summary = dict(connection.execute(
                """SELECT COALESCE(SUM(datagrams), 0) AS datagrams,
                   COUNT(*) AS distinct_packets, COUNT(DISTINCT device_id) AS distinct_nodes
                   FROM firmware_receipts"""
            ).fetchone())
            recent = connection.execute(
                """SELECT device_id, sequence, timestamp_source, source_address, datagrams,
                   last_received_at_ms FROM firmware_receipts
                   ORDER BY last_received_at_ms DESC LIMIT 10"""
            ).fetchall()
        return {**summary, "recent": [dict(row) for row in recent]}

    def report_timing(self, device_id: str, timestamp_ms: int) -> list[dict]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT inbox.device_id,
                    json_extract(inbox.body, '$.timestamp_ms') AS timestamp_ms,
                    json_extract(inbox.body, '$.event_id') AS event_id,
                    inbox.queued_at_ms AS gateway_received_at_ms,
                    outbox.state AS batch_state,
                    outbox.result_at_ms AS batch_upload_result_at_ms,
                    outbox.latency_ms AS batch_http_latency_ms
                FROM inbox LEFT JOIN outbox ON outbox.id = inbox.outbox_id
                WHERE inbox.device_id = ? AND json_extract(inbox.body, '$.timestamp_ms') = ?
                ORDER BY inbox.id DESC LIMIT 32
                """,
                (device_id, timestamp_ms),
            ).fetchall()
            return [dict(row) for row in rows]

    def last_batch(self) -> str | None:
        with self.connect() as connection:
            row = connection.execute("SELECT body FROM outbox ORDER BY id DESC LIMIT 1").fetchone()
            return None if row is None else row["body"]
