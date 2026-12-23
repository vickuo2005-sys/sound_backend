
"""Isolated five-process acceptance tests with durable PostgreSQL and the real legacy pipeline."""

import json
import math
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx
import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

from local_gateway.contracts import CLOUD_ACK_MESSAGE, CLOUD_BATCH_PATH, CLOUD_WS_PATH, SCHEMA_VERSION, GatewayBatch, batch_digest, utc_ms
from local_gateway.smoke import stop_process
from services.gateway_cloud import GatewayCloudStore

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations/v7_0_multi_gateway_ingestion.sql"
LAB_DSN = os.getenv("MULTI_GATEWAY_TEST_PG_DSN", "")
LAB_DB = re.compile(r"gateway_e2e_[0-9a-f]{12}")
pytestmark = pytest.mark.skipif(not LAB_DSN, reason="Set MULTI_GATEWAY_TEST_PG_DSN to a disposable local PostgreSQL server")


def run_sql(dsn, query, parameters=None):
    with closing(psycopg2.connect(dsn)) as db, db, db.cursor() as cursor:
        cursor.execute(query, parameters)
        return cursor.fetchall() if cursor.description else None


@pytest.fixture
def lab_db():
    target = urlsplit(LAB_DSN)
    assert target.scheme in ("postgres", "postgresql")
    assert target.hostname in ("127.0.0.1", "::1") and target.port
    assert target.path == "/postgres" and target.query in ("", "sslmode=disable")
    name = f"gateway_e2e_{uuid4().hex[:12]}"
    assert LAB_DB.fullmatch(name)
    dsn = urlunsplit(target._replace(path=f"/{name}"))
    with closing(psycopg2.connect(LAB_DSN)) as admin, admin.cursor() as cursor:
        admin.autocommit = True
        cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            # PostgreSQL 17 executes the same reviewed SQL twice to check repeatability.
            for _ in range(2):
                run_sql(dsn, MIGRATION.read_text(encoding="utf-8"))
            yield dsn
        finally:
            cursor.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def free_ports(count):
    with ExitStack() as stack:
        listeners = [stack.enter_context(socket.socket()) for _ in range(count)]
        for listener in listeners:
            listener.bind(("127.0.0.1", 0))
        return [listener.getsockname()[1] for listener in listeners]


class Lab:
    def __init__(self, dsn, root, stack):
        self.dsn = dsn
        self.root = root
        self.stack = stack
        self.ports = dict(zip(("cloud", "gA", "gB", "rA", "rB"), free_ports(5)))
        self.upload = {key: secrets.token_urlsafe() for key in ("gateway-A", "gateway-B")}
        self.receive = {key: secrets.token_urlsafe() for key in ("A", "B")}
        self.legacy_token = secrets.token_urlsafe()
        self.preview_read = secrets.token_urlsafe()
        self.preview_write = secrets.token_urlsafe()
        self.processes = {}
        self.http = stack.enter_context(httpx.Client(timeout=4, trust_env=False))

    def url(self, service, suffix=""):
        return f"http://127.0.0.1:{self.ports[service]}{suffix}"

    def path(self, key):
        return self.root / f"gateway-{key}.db"

    def launch(self, name, arguments, settings):
        port = self.ports[name]
        base_env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("DATABASE_", "PG", "GATEWAY_", "SUPABASE_", "REDIS_",
                                   "POSTGRES_", "GOOGLE_", "APP_ENV", "PRODUCTION_"))
        }
        with (self.root / f"{name}.log").open("ab") as log:
            process = subprocess.Popen(
                [sys.executable, *arguments, "--port", str(port)],
                cwd=ROOT, env={**base_env, **settings}, stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        self.processes[name] = process
        self.stack.callback(stop_process, process)
        self.wait(lambda: self.get(name, "/health"), f"{name} health")

    def stop(self, name):
        stop_process(self.processes.pop(name))

    def cloud(self, *, paused=False, enabled=True, max_age_ms=120000, ws_fault=None):
        arguments = (
            ["-c", "import sys, main, uvicorn; main.gateway_cloud.paused=lambda: True; "
                   "uvicorn.run(main.app, port=int(sys.argv[-1]))"]
            if paused else ["-m", "uvicorn", "main:app"]
        )
        if ws_fault == "disabled":
            arguments = ["-m", "uvicorn", "main:app", "--ws", "none"]
        elif ws_fault == "lost_ack":
            arguments = ["-c", """
import sys, uvicorn
from fastapi import WebSocket
from time import monotonic
from services.gateway_cloud import GatewayCloud, authenticate
original = GatewayCloud.websocket_ingest
lost_ack = False

async def lose_first_ack(self, websocket: WebSocket):
    global lost_ack
    if lost_ack:
        return await original(self, websocket)
    identity = authenticate(websocket.headers.get('x-upload-token'))
    await websocket.accept()
    text = await websocket.receive_text()
    await self.admit_body(identity, text.encode('utf-8'), monotonic())
    lost_ack = True
    await websocket.close(code=1011)

GatewayCloud.websocket_ingest = lose_first_ack
import main
uvicorn.run(main.app, port=int(sys.argv[-1]))
"""]
        self.launch("cloud", arguments, {
            "DATABASE_URL": self.dsn,
            "APP_ENV": "development",
            "POSTGRES_SCHEMA_AUTO_INIT": "true",
            "GATEWAY_CLOUD_ENABLED": str(enabled).lower(),
            "GATEWAY_CLOUD_TOKENS_JSON": json.dumps(self.upload),
            "UPLOAD_TOKEN": self.legacy_token,
            "GATEWAY_DASHBOARD_ENABLED": "true",
            "GATEWAY_DASHBOARD_READ_TOKEN": self.preview_read,
            "GATEWAY_DASHBOARD_WRITE_TOKEN": self.preview_write,
            "DASHBOARD_V2_ENABLED": "true",
            "LOCALIZATION_ENABLED": "true",
            "TRACKING_ENABLED": "true",
            "TRACK_MIN_REGION_NODES": "2",
            "OBSERVATION_LIVE_TRACKING_MAX_AGE_MS": str(max_age_ms),
        })

    def gateway(self, key, udp_port=None, *, transport="http", fallback=True):
        self.launch(f"g{key}", ["-m", "local_gateway", "gateway"], {
            "GATEWAY_ID": f"gateway-{key}",
            "GATEWAY_DB_PATH": str(self.path(key)),
            "GATEWAY_BACKEND_MODE": "render-ingest",
            "GATEWAY_BACKEND_URL": self.url("cloud", CLOUD_BATCH_PATH),
            "GATEWAY_RECEIVE_TOKEN": self.receive[key],
            "GATEWAY_UPLOAD_TOKEN": self.upload[f"gateway-{key}"],
            "GATEWAY_BATCH_INTERVAL_SECONDS": "0.20",
            "GATEWAY_HTTP_TIMEOUT_SECONDS": "1.5",
            "GATEWAY_CLOUD_TRANSPORT": transport,
            "GATEWAY_WSS_HTTP_FALLBACK": str(fallback).lower(),
            "GATEWAY_RETRY_BASE_SECONDS": "0.2",
            "GATEWAY_RETRY_MAX_SECONDS": "0.8",
            **({"GATEWAY_UDP_PORT": str(udp_port)} if udp_port is not None else {}),
        })

    def relay(self, key):
        self.launch(f"r{key}", ["-m", "local_gateway", "relay"], {
            "GATEWAY_RELAY_TARGET": self.url(f"g{key}", "/v1/reports"),
            "GATEWAY_RECEIVE_TOKEN": self.receive[key],
        })

    def bring_up(self, **options):
        self.cloud(**options)
        for key in "AB":
            self.gateway(key)
            self.relay(key)

    def get(self, name, route, headers=None):
        return self.http.get(self.url(name, route), headers=headers).raise_for_status().json()

    def wait(self, read, label, timeout=35):
        deadline = monotonic() + timeout
        last = None
        while monotonic() < deadline:
            for name, process in self.processes.items():
                assert process.poll() is None, f"{name} exited; see {self.root / (name + '.log')}"
            try:
                last = read()
                if last:
                    return last
            except (httpx.RequestError, httpx.HTTPStatusError):
                pass
            sleep(0.04)
        pytest.fail(f"Timed out waiting for {label}, last={last!r}; logs: {self.root}")

    def push(self, key, payload, expected=201):
        response = self.http.post(self.url(f"r{key}", "/relay"), json=payload)
        assert response.status_code == expected, response.text
        assert response.json() == payload

    def batch(self, key, reports):
        return {"schema_version": SCHEMA_VERSION, "gateway_id": f"gateway-{key}", "reports": reports}

    def cloud_post(self, body, key="A", **kwargs):
        headers = {"x-upload-token": self.upload[f"gateway-{key}"]}
        return self.http.post(self.url("cloud", CLOUD_BATCH_PATH), headers=headers, json=body, **kwargs)

    def stats(self, key):
        return self.get(f"g{key}", "/stats", {"x-gateway-token": self.receive[key]})

    def diagnostics(self, key):
        gateway = f"gateway-{key}"
        return self.get("cloud", f"/api/gateway/v1/diagnostics/{gateway}", {"x-upload-token": self.upload[gateway]})

    def count(self, table):
        return run_sql(self.dsn, sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table)))[0][0]

    def processed(self, expected):
        return self.wait(lambda: run_sql(
            self.dsn, "SELECT count(*) FROM gateway_cloud_reports WHERE processed_at_ms IS NOT NULL"
        )[0][0] == expected, f"{expected} processed reports", timeout=90)

    def groups(self):
        return self.get("cloud", "/event-groups?limit=100")["event_groups"]

    def release_check(self, *args, **env):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools/multi_gateway_release.py"), *args],
            env={**os.environ, **env}, capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert result.returncode == 0, result.stderr

    def direct(self, report):
        payload = {key: report[key] for key in ("event_id", "device_id", "latitude", "longitude", "label")}
        payload["timestamp"] = datetime.fromtimestamp(report["event_time_ms"] / 1000, timezone.utc).isoformat()
        return self.http.post(self.url("cloud", "/events"), json=payload,
                              headers={"x-upload-token": self.legacy_token})


@pytest.fixture
def lab(lab_db, tmp_path):
    with ExitStack() as stack:
        yield Lab(lab_db, tmp_path, stack)


# A compact triangle means the move from a segment midpoint to the hull centroid
# remains within the default speed gate even with reports a fraction of a second apart.
COORDS = [(25.0478, 121.5170), (25.0479, 121.5170), (25.0478, 121.51712)]


def report(node, episode, event_time, *, stamp=None):
    stamp = utc_ms() if stamp is None else stamp
    detected = node != 4
    lat, lon = COORDS[node - 1] if detected else (None, None)
    return {
        "device_id": f"node_{node:02}", "timestamp_ms": stamp,
        "gps_time_ms": stamp if detected else None, "latitude": lat, "longitude": lon,
        "detected": detected, "event_id": f"{episode}-{node}" if detected else None,
        "event_time_ms": event_time if detected else None, "label": "drone" if detected else None,
        "confidence": 0.93 if detected else None, "battery": 80 - node,
    }


def test_two_relays_fuse_and_preserve_legacy_isolation(lab):
    from websockets.sync.client import connect

    lab.bring_up()
    now = utc_ms() - 4000
    a, b, c, d = [report(node, "joint", now + offset, stamp=now + 1000)
                  for node, offset in enumerate((0, 900, 600, 0), start=1)]
    with connect(lab.url("cloud", "/ws/dashboard").replace("http://", "ws://")) as ws:
        lab.push("A", a)
        first = lab.wait(lambda: next(iter(lab.groups()), None), "single-node group")
        assert first["region_type"] == "single_node"
        lab.push("A", b)
        segment = lab.wait(lambda: next((g for g in lab.groups() if g["node_count"] == 2), None), "two-node region")
        assert segment["id"] == first["id"]
        assert segment["region_geojson"]["type"] == "LineString"

        with ThreadPoolExecutor(max_workers=2) as pool:
            sent = [pool.submit(lab.push, "B", item) for item in (c, d)]
            for pending in sent:
                pending.result()
        lab.processed(4)
        (merged,) = lab.groups()
        assert merged["id"] == first["id"] and merged["node_count"] == 3
        assert merged["region_geojson"]["type"] == "Polygon"
        assert merged["gateway_ids"] == ["gateway-A", "gateway-B"]
        (lanes,) = run_sql(lab.dsn, "SELECT payload FROM gateway_cloud_batches WHERE gateway_id='gateway-B'")
        assert sorted(lanes[0]["reports"], key=lambda item: item["device_id"]) == [c, d]

        latest = lab.get("cloud", f"/event-groups/{merged['id']}/localization")["latest"]
        assert latest and latest["group_id"] == merged["id"]
        assert lab.count("target_track_points") > 0
        websocket_types = set()
        deadline = monotonic() + 10
        wanted = {"event_group", "event_trigger", "location_update", "localization_result", "track_update"}
        while wanted - websocket_types and monotonic() < deadline:
            websocket_types.add(json.loads(ws.recv(timeout=2))["type"])
        assert wanted <= websocket_types

    assert lab.count("events") == 3
    assert lab.stats("A")["last_upload"]["reason"] == "render_persisted_ack"
    assert lab.stats("B")["last_upload"]["reason"] == "render_persisted_ack"
    batch_a = lab.batch("A", [a])
    repeats = lab.cloud_post(batch_a)
    assert repeats.status_code == 200
    assert repeats.json()["duplicate"] is True and repeats.json()["message"] == CLOUD_ACK_MESSAGE

    start = (lab.count("events"), lab.count("localization_results"), lab.count("target_track_points"))
    retransmit = lab.cloud_post(lab.batch("B", [a]), "B")
    assert retransmit.status_code == 201 and retransmit.json()["accepted_reports"] == 0
    lab.push("A", a, expected=200)
    assert run_sql(lab.dsn, """SELECT count(*) FROM gateway_cloud_report_sources s
        JOIN gateway_cloud_reports r ON r.id=s.report_id WHERE r.report_key='event:joint-1'""") == [(2,)]
    assert lab.direct(a).is_success
    lab.processed(4)
    assert start == (lab.count("events"), lab.count("localization_results"), lab.count("target_track_points"))

    assert lab.cloud_post(lab.batch("B", [a])).status_code == 403
    assert lab.http.post(lab.url("cloud", CLOUD_BATCH_PATH), json=batch_a,
                         headers={"x-upload-token": "incorrect"}).status_code == 401
    assert lab.cloud_post({**batch_a, "batch_id": "forbidden"}).status_code == 422
    assert lab.cloud_post(lab.batch("A", [a] * 65)).status_code == 422
    assert lab.cloud_post(lab.batch("A", [{**a, "device_id": f"distinct-{i}"} for i in range(33)])).status_code == 422
    assert lab.http.post(lab.url("cloud", CLOUD_BATCH_PATH), content=b"x" * 131073,
                         headers={"x-upload-token": lab.upload["gateway-A"]}).status_code == 413
    assert lab.diagnostics("A")["processed"] == 2
    assert lab.http.get(lab.url("cloud", "/api/gateway/v1/diagnostics/gateway-B"),
                        headers={"x-upload-token": lab.upload["gateway-A"]}).status_code == 403

    status = lab.get("cloud", "/api/gateway/v1/status")["gateways"]
    assert [row["gateway_id"] for row in status] == ["gateway-A", "gateway-B"]
    assert {n["device_id"] for n in status[1]["nodes"]} == {"node_01", "node_03", "node_04"}
    assert all(set(n) == {"device_id", "timestamp_ms"} for g in status for n in g["nodes"])

    dashboard = lab.http.get(lab.url("cloud", "/dashboard")).raise_for_status().text
    assert 'id="gatewayCloudStatus"' in dashboard and "/api/gateway/v1/status" in dashboard
    assert lab.http.get(lab.url("cloud", "/dashboard/gateway-test")).is_success

    original = lab.count("gateway_cloud_reports")
    test_ack = lab.http.post(lab.url("cloud", "/api/test-gateway"), json=batch_a,
                             headers={"x-upload-token": lab.legacy_token})
    preview_ack = lab.http.post(
        lab.url("cloud", "/api/gateway-dashboard/reports"), json=batch_a,
        headers={"x-gateway-dashboard-write-token": lab.preview_write,
                 "idempotency-key": batch_digest(json.dumps(batch_a))},
    )
    assert test_ack.is_success and preview_ack.is_success, (test_ack.text, preview_ack.text)
    assert lab.count("gateway_cloud_reports") == original and lab.count("events") == 3

    legacy = report(3, "legacy-first", utc_ms() - 1000)
    assert lab.direct(legacy).is_success
    lab.wait(lambda: run_sql(lab.dsn, "SELECT 1 FROM event_group_observations WHERE event_id=%s",
                              (legacy["event_id"],)), "direct Android event reaches fusion")
    lab.push("B", legacy)
    lab.processed(5)
    assert lab.count("events") == 4
    assert run_sql(lab.dsn, "SELECT processing_result FROM gateway_cloud_reports WHERE canonical_event_id=%s",
                   (legacy["event_id"],)) == [("legacy_duplicate",)]


def test_offline_independent_delivery_and_recovery_after_ack(lab):
    lab.cloud(paused=True)
    for key in "AB":
        lab.gateway(key)
        lab.relay(key)
    now = utc_ms() - 1000
    p = report(4, "recovery", now, stamp=now)
    lab.stop("gA")
    blocked = lab.http.post(lab.url("rA", "/relay"), json=report(1, "recovery", now))
    assert blocked.status_code == 503
    lab.push("B", p)
    lab.wait(lambda: lab.stats("B")["delivered_batches"] == 1, "B independently gets durable cloud ACK")
    assert lab.count("gateway_cloud_reports") == 1 and lab.count("events") == 0
    assert lab.diagnostics("B")["pending"] == 1

    lab.stop("cloud")
    lab.gateway("A")
    retained = report(1, "recovery", now, stamp=now)
    lab.push("A", retained)
    lab.wait(lambda: lab.stats("A")["errors"] >= 1, "A outbox retries while cloud offline")
    with closing(sqlite3.connect(lab.path("A"))) as db:
        (before,) = db.execute("SELECT body FROM outbox").fetchone()
    lab.stop("gA")
    lab.gateway("A")
    lab.cloud()
    lab.processed(2)
    lab.wait(lambda: lab.stats("A")["delivered_batches"] == 1, "A acknowledges retained JSON after reboot")
    with closing(sqlite3.connect(lab.path("A"))) as db:
        after, attempts = db.execute("SELECT body, attempts FROM outbox").fetchone()
    assert after == before and attempts >= 2
    assert json.loads(after)["reports"] == [retained]
    assert run_sql(lab.dsn, """SELECT payload, processing_result FROM gateway_cloud_reports
        ORDER BY device_id""") == [(retained, "fused_live"), (p, "periodic")]
    assert lab.count("events") == 1


def test_failed_derived_write_rolls_back_and_retries_durable_report(lab):
    lab.cloud(paused=True)
    run_sql(lab.dsn, """
        CREATE FUNCTION fail_gateway_fixture() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'injected ledger failure'; END;
        $$;
        CREATE TRIGGER fail_gateway_fixture BEFORE UPDATE OF processed_at_ms
        ON gateway_cloud_reports FOR EACH ROW EXECUTE FUNCTION fail_gateway_fixture();
    """)
    now = utc_ms() - 800
    payload = report(1, "atomic-retry", now)
    assert lab.cloud_post(lab.batch("A", [payload])).status_code == 201
    lab.stop("cloud")
    lab.cloud()
    lab.wait(lambda: lab.diagnostics("A")["processing_retries"] >= 1, "derived write rolled back")
    assert lab.count("events") == lab.count("event_groups") == lab.count("localization_results") == 0
    assert lab.count("gateway_cloud_reports") == 1
    run_sql(lab.dsn, "DROP TRIGGER fail_gateway_fixture ON gateway_cloud_reports")
    lab.processed(1)
    assert lab.count("events") == lab.count("event_groups") == lab.count("localization_results") == 1

    old = utc_ms() - 600_000
    reports = [report(node, "history", old + node * 1200, stamp=old + 8000) for node in (1, 2, 3)]
    assert lab.cloud_post(lab.batch("B", reports), "B").status_code == 201
    lab.processed(4)
    assert lab.count("events") == 4 and lab.count("target_track_points") == 0
    assert run_sql(lab.dsn, "SELECT count(*) FROM gateway_cloud_reports WHERE processing_result='fused_historical'") == [(3,)]
    history = next(g for g in lab.groups() if g["node_count"] == 3)
    assert history["region_geojson"]["type"] == "Polygon" and history["is_live_alert"] is False


def test_backlog_commit_keeps_success_when_next_report_fails(lab_db, monkeypatch):
    monkeypatch.setattr("services.gateway_cloud.monotonic", lambda: 1.0)
    store = GatewayCloudStore(lambda: psycopg2.connect(lab_db, cursor_factory=RealDictCursor))
    now = utc_ms()
    reports = [report(1, f"savepoint-{index}", now + index) for index in range(4)]
    ids = [item["event_id"] for item in reports]
    batch = GatewayBatch(gateway_id="gateway-A", schema_version=SCHEMA_VERSION, reports=reports)
    assert store.admit(batch)["accepted_reports"] == 4
    run_sql(lab_db, """
        CREATE FUNCTION fail_second_report() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.payload->>'event_id' = 'savepoint-1-1' THEN
                RAISE EXCEPTION 'injected second report failure';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER fail_second_report BEFORE UPDATE OF processed_at_ms
        ON gateway_cloud_reports FOR EACH ROW EXECUTE FUNCTION fail_second_report();
    """)

    def process(job, cursor):
        event_id = job.report.event_id
        cursor.execute("INSERT INTO gateway_cloud_gateways VALUES (%s, %s, %s)", (event_id, now, now))
        return {"outcome": "event_saved", "canonical_event_id": event_id, "metrics": {}}

    results, had_jobs = store.process_ready(process, 4, drain_backlog=True)
    assert had_jobs
    assert [result["canonical_event_id"] for result in results] == [ids[0]]
    assert run_sql(lab_db, """
        SELECT payload->>'event_id', processed_at_ms IS NOT NULL, attempts
        FROM gateway_cloud_reports ORDER BY sort_time_ms
    """) == [(ids[0], True, 0), (ids[1], False, 1), (ids[2], False, 0), (ids[3], False, 0)]
    assert run_sql(lab_db, "SELECT gateway_id FROM gateway_cloud_gateways ORDER BY gateway_id") == [
        ("gateway-A",), (ids[0],),
    ]
    run_sql(lab_db, """
        DROP TRIGGER fail_second_report ON gateway_cloud_reports;
        UPDATE gateway_cloud_reports SET next_attempt_at_ms=0 WHERE processed_at_ms IS NULL;
    """)
    store.process_ready(process, 4, drain_backlog=True)
    assert run_sql(lab_db, "SELECT count(*) FROM gateway_cloud_reports WHERE processed_at_ms IS NOT NULL") == [(4,)]


def test_database_write_stall_never_yields_early_cloud_ack(lab):
    lab.bring_up()
    observed = report(1, "database-stall", utc_ms() - 900)
    with closing(psycopg2.connect(lab.dsn)) as db, db, db.cursor() as cursor:
        cursor.execute("LOCK TABLE gateway_cloud_batches IN ACCESS EXCLUSIVE MODE")
        lab.push("A", observed)
        lab.wait(lambda: lab.stats("A")["errors"] >= 1, "timeout while PostgreSQL is blocked")
        assert lab.stats("A")["delivered_batches"] == 0
        assert lab.stats("A")["pending_reports"] == 1
    lab.processed(1)
    lab.wait(lambda: lab.stats("A")["delivered_batches"] == 1, "durable ACK after PostgreSQL resumes")
    assert lab.count("events") == lab.count("gateway_cloud_reports") == lab.count("gateway_cloud_batches") == 1


def test_disabled_feature_keeps_existing_dashboard_and_api(lab):
    lab.cloud(enabled=False)
    assert lab.cloud_post(lab.batch("A", [report(1, "disabled", utc_ms())])).status_code == 404
    assert lab.http.get(lab.url("cloud", "/api/gateway/v1/status")).status_code == 404
    dashboard = lab.http.get(lab.url("cloud", "/dashboard")).raise_for_status().text
    assert 'id="gatewayCloudStatus"' not in dashboard
    assert lab.http.get(lab.url("cloud", "/dashboard/gateway-test")).is_success
    assert lab.count("gateway_cloud_reports") == 0
    lab.release_check("smoke", lab.url("cloud"))
    db = urlsplit(lab.dsn)
    lab.release_check("migrate", "--expect-host", db.hostname, "--expect-database", db.path.lstrip("/"),
                      GATEWAY_MIGRATION_DATABASE_URL=lab.dsn)


def percentiles(samples):
    ordered = sorted(samples)
    return dict(n=len(ordered), p50_ms=round(ordered[math.ceil(len(ordered) * 0.5) - 1], 2),
                p95_ms=round(ordered[math.ceil(len(ordered) * 0.95) - 1], 2), max_ms=round(ordered[-1], 2))


def test_fifty_episode_benchmark(lab):
    lab.bring_up(max_age_ms=3600000)
    episode_count = 50
    anchor = utc_ms() - episode_count * 55_000 - 1000
    for ix in range(episode_count):
        now = anchor + ix * 55_000
        serial = f"bench-{ix:02}"
        with ThreadPoolExecutor(max_workers=2) as pool:
            for reached in (
                pool.submit(lambda: [lab.push("A", report(node, serial, now + node * 1250)) for node in (1, 2)]),
                pool.submit(lambda: [lab.push("B", report(node, serial, now + node * 1250)) for node in (3, 4)]),
            ):
                reached.result()
    lab.processed(episode_count * 4)
    lab.wait(lambda: all(lab.stats(key)["pending_reports"] == 0 for key in "AB"), "both outboxes acknowledged")
    assert lab.count("events") == episode_count * 3
    assert lab.count("event_groups") == episode_count
    assert run_sql(lab.dsn, "SELECT count(*) FROM event_groups WHERE region_type = 'polygon'") == [(episode_count,)]
    assert lab.count("localization_results") >= episode_count
    assert lab.count("target_track_points") >= episode_count

    with ExitStack() as stack:
        dbs = [stack.enter_context(closing(sqlite3.connect(lab.path(key)))) for key in "AB"]
        timing = [row for db in dbs for row in db.execute(
            "SELECT result_at_ms - queued_at_ms, latency_ms FROM inbox JOIN outbox ON outbox.id=inbox.outbox_id"
        )]
        storage = [value for db in dbs for (value,) in db.execute(
            "SELECT cloud_storage_ms FROM outbox WHERE state='delivered'"
        )]
        assert all(value is not None for value in storage)
    stages = [row[0] for row in run_sql(lab.dsn, """
        SELECT metrics || jsonb_build_object('received_to_processing_end_ms', processed_at_ms-received_at_ms)
        FROM gateway_cloud_reports WHERE processing_result='fused_live'
    """)]
    results = {
        "episodes": episode_count,
        "events": lab.count("events"),
        "polygons": episode_count,
        "localizations": lab.count("localization_results"),
        "track_points": lab.count("target_track_points"),
        "gateway_receive_to_upload_start_estimate": percentiles([max(0, elapsed - http) for elapsed, http in timing]),
        "gateway_receive_to_cloud_ack": percentiles([elapsed for elapsed, _ in timing]),
        "cloud_storage_with_commit": percentiles(storage),
        "ingest_sql_before_commit": percentiles([x[0] for x in run_sql(
            lab.dsn, "SELECT ingest_ms FROM gateway_cloud_batches"
        )]),
    }
    for key in ("event_db_ms", "fusion_ms", "localization_ms", "tracking_ms", "received_to_localization_ms", "received_to_processing_end_ms"):
        results[key] = percentiles([m[key] for m in stages if key in m])
    output = json.dumps(results, indent=2)
    if path := os.getenv("MULTI_GATEWAY_BENCHMARK_OUTPUT"):
        Path(path).write_text(output + "\n", encoding="utf-8")
    print(output)



@pytest.mark.parametrize("transport", ["http", "wss"])
def test_firmware_udp_and_phone_share_real_cloud_pipeline(lab, transport):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
        listener.bind(("127.0.0.1", 0))
        udp_port = listener.getsockname()[1]
    lab.cloud()
    lab.gateway("A", udp_port, transport=transport, fallback=False)
    lab.relay("A")
    now = utc_ms()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        def firmware(node, sequence, *, detected=True):
            data = report(node, "firmware-e2e", now, stamp=now)
            data.update(version=1, sequence=sequence, battery=None)
            data.pop("timestamp_ms")
            if not detected:
                data.update(event_id="firmware-background", event_time_ms=now,
                            label="background", confidence=1.0, detected=False)
            payload = json.dumps(data).encode()
            sender.sendto(payload, ("127.0.0.1", udp_port))
            return payload

        first = firmware(1, 427)
        lab.wait(lambda: next((g for g in lab.groups() if g["node_count"] == 1), None),
                 "firmware single node")
        firmware(2, 428)
        segment = lab.wait(lambda: next((g for g in lab.groups() if g["node_count"] == 2), None),
                           "firmware two node")
        assert segment["region_geojson"]["type"] == "LineString"
        # The phone simulator's original HTTP contract reaches the same durable pipeline.
        lab.push("A", report(3, "firmware-e2e", now, stamp=now))
        polygon = lab.wait(lambda: next((g for g in lab.groups() if g["node_count"] == 3), None),
                           "mixed three-node polygon")
        assert polygon["region_geojson"]["type"] == "Polygon" and polygon["id"] == segment["id"]
        firmware(4, 429, detected=False)
        sender.sendto(first, ("127.0.0.1", udp_port))
    lab.processed(4)
    def delivered():
        stats = lab.stats("A")
        if stats["pending_reports"] == 0 and stats["duplicate_reports"] == 1:
            return stats

    stats = lab.wait(delivered, "cloud ACK and UDP dedup")
    assert stats["last_upload"]["reason"] == "render_persisted_ack"
    assert stats["last_upload"]["transport"] == transport
    if transport == "wss":
        assert stats["wss"]["connected"] and stats["wss"]["connections"] == 1
        assert stats["wss"]["https_fallback_attempts"] == 0
    assert stats["firmware_udp"]["distinct_nodes"] == 3
    assert lab.count("events") == 3
    assert run_sql(lab.dsn, "SELECT battery FROM device_status WHERE device_id='node_01'") == [(None,)]
    assert run_sql(lab.dsn, "SELECT payload->>'event_id', payload->>'label' FROM gateway_cloud_reports WHERE device_id='node_04'") == [(None, None)]



def test_cross_protocol_dedup_authentication_and_heartbeat(lab):
    from websockets.exceptions import InvalidStatus
    from websockets.sync.client import connect

    lab.cloud()
    ws_url = lab.url("cloud", CLOUD_WS_PATH).replace("http://", "ws://")
    with pytest.raises(InvalidStatus):
        with connect(ws_url, additional_headers={"x-upload-token": "invalid"}, proxy=None):
            pass

    now = utc_ms()
    first = lab.batch("A", [report(1, "cross", now)])
    second = lab.batch("A", [report(2, "cross", now + 100)])
    first_body = GatewayBatch.model_validate(first).model_dump_json()
    second_body = GatewayBatch.model_validate(second).model_dump_json()

    with connect(ws_url, additional_headers={"x-upload-token": lab.upload["gateway-A"]}, proxy=None) as ws:
        assert ws.ping(b"heartbeat").wait(timeout=3)
        ws.send("invalid JSON")
        error = json.loads(ws.recv(timeout=3))
        assert error["type"] == "error" and error["http_status"] == 422
        ws.send(first_body)
        ack = json.loads(ws.recv(timeout=6))
        assert ack["type"] == "ack" and ack["http_status"] == 201
        assert ack["accepted_reports"] == 1 and ack["digest"] == batch_digest(first_body)
        duplicate = lab.cloud_post(first)
        assert duplicate.status_code == 200 and duplicate.json()["duplicate"] is True
        created = lab.cloud_post(second)
        assert created.status_code == 201 and created.json()["accepted_reports"] == 1
        ws.send(second_body)
        ack = json.loads(ws.recv(timeout=6))
        assert ack["type"] == "ack" and ack["http_status"] == 200
        assert ack["duplicate"] and ack["accepted_reports"] == 0
        assert ack["digest"] == batch_digest(second_body)
        # Same event with a different Gateway and batch digest is also deduplicated.
        different_gateway = lab.batch("B", [first["reports"][0]])
        assert lab.cloud_post(different_gateway, key="B").json()["accepted_reports"] == 0
        ws.send(GatewayBatch.model_validate(different_gateway).model_dump_json())
        assert json.loads(ws.recv(timeout=6))["http_status"] == 403

    lab.processed(2)
    assert lab.count("gateway_cloud_reports") == 2
    assert lab.count("events") == 2
    assert lab.count("event_group_observations") == 2
    (group,) = lab.groups()
    assert group["node_count"] == 2 and group["region_geojson"]["type"] == "LineString"


@pytest.mark.parametrize("fallback", [False, True])
def test_committed_batch_with_lost_wss_ack_is_retried_once(lab, fallback):
    lab.cloud(ws_fault="lost_ack")
    lab.gateway("A", transport="wss", fallback=fallback)
    lab.relay("A")
    lab.push("A", report(1, "lost-ack", utc_ms()))
    lab.processed(1)

    def delivered():
        stats = lab.stats("A")
        if stats["delivered_batches"] == 1:
            return stats

    stats = lab.wait(delivered, "lost ACK recovery")
    assert stats["pending_reports"] == stats["failed_reports"] == 0
    assert stats["last_upload"]["reason"] == "render_persisted_ack"
    assert stats["last_upload"]["http_status"] == 200
    assert stats["last_upload"]["transport"] == ("http" if fallback else "wss")
    assert stats["wss"]["https_fallback_attempts"] == int(fallback)
    if not fallback:
        assert stats["retries"] >= 1 and stats["wss"]["connections"] >= 2
    assert lab.count("gateway_cloud_batches") == lab.count("gateway_cloud_reports") == lab.count("events") == 1


def test_old_https_api_and_fallback_when_websocket_unavailable(lab):
    lab.cloud(ws_fault="disabled")
    lab.gateway("A", transport="wss", fallback=True)
    lab.relay("A")
    lab.push("A", report(1, "fallback", utc_ms()))
    lab.processed(1)
    def delivered():
        stats = lab.stats("A")
        if stats["delivered_batches"] == 1:
            return stats

    stats = lab.wait(delivered, "HTTP fallback")
    assert stats["last_upload"]["transport"] == "http"
    assert stats["wss"]["https_fallback_attempts"] >= 1
    assert lab.count("events") == 1


def test_wss_outage_and_restart_recover_same_sqlite_queue(lab):
    lab.cloud()
    lab.gateway("A", transport="wss", fallback=False)
    lab.relay("A")
    lab.wait(lambda: lab.stats("A")["wss"]["connected"], "initial WSS connection")
    lab.stop("cloud")
    lab.push("A", report(1, "offline-wss", utc_ms()))
    lab.wait(lambda: lab.stats("A")["pending_reports"] == 1, "queued offline WSS data")
    lab.stop("gA")
    lab.cloud()
    lab.gateway("A", transport="wss", fallback=False)
    lab.processed(1)
    lab.wait(lambda: lab.stats("A")["delivered_batches"] == 1, "recovered SQLite WSS ack")
    stats = lab.stats("A")
    assert stats["last_upload"]["transport"] == "wss"
    assert stats["pending_reports"] == 0 and lab.count("events") == 1
