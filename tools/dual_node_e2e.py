"""Exercise the Dart BR, Windows Gateway, isolated PG17, and the real Dashboard."""

import argparse
import csv
import json
import math
import os
import re
import sqlite3
import statistics
import subprocess
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep, time_ns
from uuid import uuid4

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_multi_gateway_e2e as e2e  # noqa: E402
from local_gateway.contracts import batch_digest, utc_ms  # noqa: E402
from local_gateway.smoke import stop_process  # noqa: E402

PROBE = """
(() => {
    const Original = window.WebSocket;
    window.probe = {frames: [], received: [], open: 0, closed: 0, sockets: [], block: false};
    const probe = window.probe;
    window.WebSocket = class extends Original {
        constructor(...args) {
            super(...args);
            probe.sockets.push(this);
            this.addEventListener('open', event => {
                if (probe.block) {
                    event.stopImmediatePropagation();
                    this.close();
                }
                else probe.open++;
            });
            this.addEventListener('close', () => probe.closed++);
            this.addEventListener('message', message => {
                if (probe.block) {
                    message.stopImmediatePropagation();
                    return;
                }
                const data = JSON.parse(message.data);
                const trace = data.gateway_latency || {};
                const group = data.group || data.localization || {};
                probe.received.push({
                    kind: data.type, event: data.event_id || trace.event_id,
                    group: data.gateway_group_id || group.group_id || group.id,
                    nodes: group.reporting_node_count ?? group.node_count,
                    geometry: group.region_geojson?.type,
                    method: group.method, status: group.status,
                    sent: trace.sent_mono, received: performance.now()
                });
            });
        }
    };
    let previous = '';
    function frame() {
        if (document.getElementById('view-dashboard')?.classList.contains('active')) {
            const alert = document.querySelector('#overviewGatewayAlert:not([hidden])');
            const plot = document.querySelector('#coordinatePlot');
            const overlays = [...(plot?.querySelectorAll('[data-overlay-id] > polyline') || [])]
                .map(line => line.parentElement.dataset.overlayId);
            const polygons = plot?.querySelectorAll('[data-overlay-id] > polygon').length || 0;
            const box = alert?.getBoundingClientRect();
            const inViewport = box?.width > 0 && box.height > 0 && box.top >= 0 && box.bottom <= innerHeight;
            const event = inViewport ? alert.dataset.eventId : null;
            const badge = inViewport ? alert.textContent : null;
            const group = alert?.dataset.gatewayGroup;
            const key = JSON.stringify([event, group, overlays, polygons]);
            if (key !== previous) {
                probe.frames.push({event, group, overlays, polygons, badge, frame: performance.now()});
                previous = key;
            }
        }
        requestAnimationFrame(frame);
    }
    // Register the observer after the Dashboard's queued update in the same frame.
    requestAnimationFrame(() => requestAnimationFrame(frame));
})();
"""


def ms():
    return monotonic() * 1000


def calibrate(read, attempts=12):
    offsets = []
    for _ in range(attempts):
        before = ms()
        value = read()
        after = ms()
        offsets.append((after - before, (before + after) / 2 - value))
    width, offset = min(offsets)
    return {"offset_ms": offset, "round_trip_bound_ms": width}


class Lab(e2e.Lab):
    def __init__(self, dsn, root, stack, dart, replay):
        super().__init__(dsn, root, stack)
        self.replay = replay
        self.dart = dart

    def launch(self, name, arguments, settings):
        settings.update(GATEWAY_LATENCY_DIAGNOSTICS="true", GOOGLE_MAPS_API_KEY="")
        if self.replay and name == "cloud":
            settings["NODE_ALERT_MAX_LATENESS_SECONDS"] = "3600"
        if name == "gA":
            settings.update(GATEWAY_EVENT_COALESCE_MS="50", GATEWAY_BATCH_INTERVAL_SECONDS="1")
        super().launch(name, arguments, settings)

    def relay(self, key):
        with (self.root / "br.jsonl").open("ab") as log:
            proc = subprocess.Popen(
                [self.dart, "-DGATEWAY_LATENCY_DIAGNOSTICS=true", str(ROOT / "tools/dual_node_br.dart"),
                 self.url("gA", "/v1/reports"), str(self.ports["rA"])],
                cwd=ROOT, env={**os.environ, "GATEWAY_RECEIVE_TOKEN": self.receive[key]},
                stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        self.processes["rA"] = proc
        self.stack.callback(stop_process, proc)
        self.wait(lambda: self.get("rA", "/health"), "Dart BR health")


class Node:
    def __init__(self, lab, index):
        self.lab = lab
        self.index = index
        self.path = lab.root / f"node-{index}.db"
        with closing(self.connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY, report TEXT NOT NULL)")
            db.execute("PRAGMA journal_mode=WAL")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def generate(self, name, when=None, label="drone", lat_shift=0):
        t0 = ms()
        report = e2e.report(self.index, name, utc_ms() if when is None else when)
        report["label"] = label
        report["latitude"] += lat_shift
        if self.index == 2:
            report["longitude"] += 0.00008
        report["gps_time_ms"] = report["timestamp_ms"] - 37
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO pending VALUES (?,?)", (report["event_id"], json.dumps(report)))
        return {"payload": report, "T0": t0, "attempts": []}

    def send(self, data, expected=201, duplicate=False):
        event_id = data["payload"]["event_id"]
        with closing(self.connect()) as db, db:
            item = db.execute("SELECT report FROM pending WHERE id=?", (event_id,)).fetchone()
        assert duplicate or item, event_id
        report = data["payload"] if duplicate else json.loads(item[0])
        started = ms()
        response = self.lab.http.post(self.lab.url("rA", "/relay"), json=report, timeout=9)
        ended = ms()
        data["attempts"].append({"T1": started, "ack": ended, "status": response.status_code})
        assert response.status_code == expected, (event_id, response.status_code, response.text)
        if expected in (200, 201):
            assert response.json()["status"] == ("accepted" if expected == 201 else "duplicate")
            with closing(self.connect()) as db, db:
                db.execute("DELETE FROM pending WHERE id=?", (event_id,))
        return response

    def pending(self):
        with closing(self.connect()) as db:
            return db.execute("SELECT count(*) FROM pending").fetchone()[0]


def browser_setup(browser, lab):
    context = lab.stack.enter_context(browser.new_context(viewport={"width": 1510, "height": 1470}))
    context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(lab.url("cloud") + "/") else route.abort())
    context.add_init_script(PROBE)
    page = context.new_page()
    page.set_default_timeout(10000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(lab.url("cloud", "/dashboard"), wait_until="domcontentloaded")
    page.wait_for_function("probe.open === 1 && document.querySelector('#mapFallback').offsetWidth > 0")
    return page, errors


def heartbeat(lab, pool):
    reports = []
    for index in (1, 2):
        item = e2e.report(index, "online", utc_ms())
        if index == 2:
            item["longitude"] += 0.00008
        item.update(detected=False, event_id=None, event_time_ms=None, label=None, confidence=None)
        reports.append(item)
    for future in [pool.submit(lab.http.post, lab.url("rA", "/relay"), json=item) for item in reports]:
        response = future.result()
        assert response.status_code == 201, response.text
    return reports


def shot(page, destination, name):
    page.screenshot(path=destination / f"{name}.png", animations="disabled")


def first_alert(page, event, preliminary=False):
    page.locator(f'#liveDetectionBody [data-event-id="{event}"]').wait_for(state="visible")
    if preliminary:
        assert "初步偵測" in page.locator("#liveDetectionBody").inner_text()
    assert page.locator("#liveDetectionBody .confidence-value").inner_text() == "93.00%"


def visible_segment(page, group):
    page.wait_for_function("""id => {
        const line = document.querySelector(`#coordinatePlot [data-overlay-id="group:${id}"] > polyline`);
        return line?.ownerSVGElement.getBoundingClientRect().width > 0 &&
            line.points.length === 2 && line.getTotalLength() > 0 &&
            getComputedStyle(line).stroke !== 'none';
    }""", arg=group)
    assert page.locator("#coordinatePlot [data-overlay-id] polygon").count() == 0


def show_nodes(page, heartbeats):
    for item in heartbeats:
        device = item["device_id"]
        marker = page.locator(f'#coordinatePlot [data-map-node="{device}"]')
        marker.wait_for(state="visible")
        assert marker.count() == 1 and "offline" not in marker.get_attribute("class")
        assert f"{item['latitude']:.6f}, {item['longitude']:.6f}" in marker.get_attribute("title")
    assert page.locator("#nodesOnlineMetric").inner_text() == "2 / 2"
    page.locator('.nav-button[data-view-target="nodes"]').click()
    for item in heartbeats:
        page.locator(f'[data-select-node="{item["device_id"]}"]').click()
        assert f"{item['battery']}%" in page.locator("#view-nodes").inner_text()
    page.locator('.nav-button[data-view-target="system"]').click()
    gateway = page.locator("#gatewayCloudStatus")
    gateway.get_by_text("gateway-A", exact=False).first.wait_for()
    for item in heartbeats:
        assert item["device_id"] in gateway.inner_text()
    page.locator('.nav-button[data-view-target="dashboard"]').click()


def db_group(lab, event):
    return lab.wait(lambda: e2e.run_sql(lab.dsn, """
        SELECT g.id::text, g.node_count, g.region_type FROM event_group_observations o
        JOIN event_groups g ON g.id=o.group_id WHERE o.event_id=%s
    """, (event,)), f"group for {event}")[0]


def functional(lab, nodes, pool, page, shots):
    checks, samples = {}, {}
    heartbeats = heartbeat(lab, pool)
    lab.processed(2)
    show_nodes(page, heartbeats)
    shot(page, shots, "01-two-nodes-online")
    checks["node_gps_battery_online_and_gateway"] = True
    assert page.evaluate("probe.received.filter(m => m.kind === 'location_update').length") >= 2

    a, b = nodes
    first = a.generate("staggered")
    a.send(first)
    first_id = first["payload"]["event_id"]
    group, count, shape = db_group(lab, first_id)
    assert (count, shape) == (1, "single_node")
    page.locator(f'#overviewGatewayAlert[data-event-id="{first_id}"]').wait_for(state="visible")
    page.locator('.nav-button[data-view-target="detections"]').click()
    first_alert(page, first_id, preliminary=True)
    shot(page, shots, "02-first-node-alert")
    page.locator('.nav-button[data-view-target="dashboard"]').click()
    second = b.generate("staggered")
    b.send(second)
    lab.processed(4)
    assert db_group(lab, second["payload"]["event_id"]) == (group, 2, "segment")
    visible_segment(page, group)
    assert "已融合" in page.locator("#overviewGatewayAlert").inner_text()
    shot(page, shots, "03-fused-two-node-segment")
    page.locator("#mapFallback").screenshot(path=shots / "04-map-segment.png", animations="disabled")
    samples["staggered"] = [first, second]
    checks["single_node_then_staggered_fusion"] = True

    # Distinct alert labels within the same fresh interval must not fuse.
    historical = utc_ms() - 45_000
    split = [a.generate("unrelated", historical), b.generate("unrelated", historical, label="aircraft")]
    for task in [pool.submit(node.send, item) for node, item in zip(nodes, split)]:
        task.result()
    lab.processed(6)
    distinct = [db_group(lab, item["payload"]["event_id"]) for item in split]
    assert all(value[1:] == (1, "single_node") for value in distinct)
    assert len({group, *(value[0] for value in distinct)}) == 3
    samples["unrelated_replay"] = split
    checks["unrelated_alerts_not_cross_fused"] = True

    a.send(first, expected=200, duplicate=True)
    assert lab.stats("A")["duplicate_reports"] == 1 and lab.count("events") == 4
    checks["packet_retry_deduplication"] = True
    for route in ("/stats", "/debug/last-batch"):
        assert lab.http.get(lab.url("gA", route)).status_code == 401
    assert lab.http.get(lab.url("gA", "/health")).json() == {"status": "ok"}
    assert lab.http.get(lab.url("rA", "/health")).status_code == 200
    # Non-authorized requests are tested without submitting an event.
    assert lab.http.post(lab.url("gA", "/v1/reports"), json={}).status_code == 401
    checks["gateway_token_and_diagnostics"] = True

    locked = a.generate("locked", lat_shift=0.000015)
    with closing(sqlite3.connect(lab.path("A"))) as db, db:
        db.execute("BEGIN IMMEDIATE")
        task = pool.submit(a.send, locked)
        sleep(.2)
        assert not task.done(), "BR ACKed before SQLite could commit"
    task.result()
    with closing(sqlite3.connect(lab.path("A"))) as db:
        assert db.execute("SELECT count(*) FROM inbox WHERE identity=?", (
            "event:" + locked["payload"]["event_id"],
        )).fetchone() == (1,)
    lab.processed(7)
    samples["sqlite_lock"] = [locked]
    checks["br_waits_for_gateway_sqlite_commit"] = True
    page.wait_for_function("""() => {
        const path = document.querySelector('#coordinatePlot [data-coordinate-track]');
        return path?.ownerSVGElement.getBoundingClientRect().width > 0 && path.getTotalLength() > 0;
    }""")
    checks["websocket_updates_visible_track"] = True

    lab.stop("gA")
    lab.stop("cloud")
    retry = b.generate("offline")
    b.send(retry, 503)
    assert b.pending() == 1
    # A fresh simulator instance opens the same Node SQLite database.
    b = Node(lab, 2)
    lab.gateway("A")
    b.send(retry)
    assert b.pending() == 0
    lab.wait(lambda: lab.stats("A")["errors"] > 0, "Gateway offline upload failure")
    with closing(sqlite3.connect(lab.path("A"))) as db:
        before = db.execute("SELECT body FROM outbox WHERE state <> 'delivered'").fetchall()
    assert len(before) == 1
    lab.stop("gA")
    lab.gateway("A")
    lab.cloud()
    lab.processed(8)
    lab.wait(lambda: lab.stats("A")["pending_reports"] == 0, "recovered persistent outbox")
    with closing(sqlite3.connect(lab.path("A"))) as db:
        after = db.execute("SELECT state, attempts FROM outbox WHERE body=?", (before[0][0],)).fetchone()
    assert after[0] == "delivered" and after[1] >= 2
    samples["gateway_restart"] = [retry]
    checks["node_retry_and_gateway_offline_restart"] = True
    page.wait_for_function("probe.open >= 2")

    fault = a.generate("postgres-failure")
    e2e.run_sql(lab.dsn, """
        CREATE FUNCTION lab_reject_batch() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'isolated admission failure'; END; $$;
        CREATE TRIGGER lab_reject_batch BEFORE INSERT ON gateway_cloud_batches
        FOR EACH ROW EXECUTE FUNCTION lab_reject_batch()
    """)
    before = lab.stats("A")["delivered_batches"]
    a.send(fault)
    lab.wait(lambda: (lab.stats("A")["last_upload"] or {}).get("http_status") == 503,
             "failed PostgreSQL transaction")
    assert lab.stats("A")["delivered_batches"] == before and lab.stats("A")["pending_reports"] == 1
    assert lab.count("events") == 6
    e2e.run_sql(lab.dsn, "DROP TRIGGER lab_reject_batch ON gateway_cloud_batches")
    lab.processed(9)
    lab.wait(lambda: lab.stats("A")["delivered_batches"] == before + 1, "successful PostgreSQL retry")
    samples["postgres_failure"] = [fault]
    checks["postgres_failure_no_early_cloud_ack_then_recovery"] = True

    # Send a distinct group while the Dashboard's actual WebSocket is closed.
    current_open = page.evaluate("probe.open")
    page.evaluate("probe.block = true; probe.sockets.at(-1).close()")
    page.wait_for_function("document.querySelector('#wsStatus').textContent.includes('重連中')")
    shot(page, shots, "05-websocket-disconnected")
    gap = [a.generate("socket-gap", label="aircraft"), b.generate("socket-gap", label="aircraft")]
    for task in [pool.submit(node.send, item) for node, item in zip((a, b), gap)]:
        task.result()
    lab.processed(11)
    gap_id = gap[1]["payload"]["event_id"]
    gap_group = db_group(lab, gap_id)[0]
    gap_ids = [item["payload"]["event_id"] for item in gap]
    assert page.evaluate("ids => probe.received.every(packet => !ids.includes(packet.event))", gap_ids)
    page.evaluate("probe.block = false")
    page.wait_for_function("count => probe.open > count", arg=current_open)
    page.wait_for_function("id => [...document.querySelectorAll('#overviewEvents [data-overview-event]')].some(el => el.dataset.overviewEvent === id)", arg=gap_id)
    visible_segment(page, gap_group)
    samples["websocket_gap"] = gap
    shot(page, shots, "06-websocket-recovered")
    checks["websocket_gap_api_resync"] = True

    page.reload(wait_until="domcontentloaded")
    page.wait_for_function("probe.open === 1")
    visible_segment(page, gap_group)
    for item in heartbeats:
        marker = page.locator(f'#coordinatePlot [data-map-node="{item["device_id"]}"]')
        assert marker.count() == 1 and marker.is_visible()
    page.locator('.nav-button[data-view-target="tracks"]').click()
    assert lab.count("target_track_points") > 0
    assert page.locator("#historyTrackList [data-replay-track]").count() >= 1
    shot(page, shots, "07-tracking-after-reload")
    checks["reload_and_tracking"] = True
    return checks, samples, {
        "events": lab.count("events"), "track_points": lab.count("target_track_points"),
        "groups": lab.count("event_groups"), "gateway": lab.stats("A"),
    }


def unrelated(lab, nodes, pool, page, shots):
    now = utc_ms()
    items = [nodes[0].generate("different", now), nodes[1].generate("different", now, "aircraft")]
    for task in [pool.submit(node.send, item) for node, item in zip(nodes, items)]:
        task.result()
    lab.processed(2)
    groups = [db_group(lab, item["payload"]["event_id"]) for item in items]
    assert groups[0][0] != groups[1][0] and all(group[1:] == (1, "single_node") for group in groups)
    page.wait_for_function("probe.received.filter(p => p.kind === 'event_group' && p.nodes === 1).length === 2")
    page.wait_for_function("document.querySelectorAll('#coordinatePlot [data-map-node]:not([data-map-node=\"\"])').length === 2")
    rendered = page.locator("#coordinatePlot [data-overlay-id] > :is(polyline, polygon)").evaluate_all(
        "items => items.map(item => [item.parentElement.dataset.overlayId, item.outerHTML])")
    assert not rendered, rendered
    assert page.locator("#coordinatePlot [data-map-estimate]").count() == 0
    shot(page, shots, "08-independent-events")
    return {"checks": {"simultaneous_unrelated_reports_stay_separate": True},
            "functional_events": {"same_time_different_class": items},
            "counts": {"events": lab.count("events"), "groups": lab.count("event_groups"),
                       "track_points": lab.count("target_track_points")}}


def percentile(values, fraction):
    return sorted(values)[math.ceil(len(values) * fraction) - 1]


def stats(values):
    if not values:
        return {"n": 0}
    return {"n": len(values), "p50_ms": percentile(values, .5), "p95_ms": percentile(values, .95),
            "p99_ms": percentile(values, .99), "mean_ms": statistics.mean(values),
            "min_ms": min(values), "max_ms": max(values)}


def matched(pattern, path):
    return [match.groupdict() for match in re.finditer(pattern, path.read_text(encoding="utf-8", errors="replace"))]


def collect(lab, groups, packets, frames, offset, wall):
    postgres = e2e.run_sql(lab.dsn, """
        SELECT r.canonical_event_id, r.payload, r.metrics, o.group_id::text, g.region_type,
            g.region_geojson, g.node_count, e.timestamp, s.gateway_id
        FROM gateway_cloud_reports r
        JOIN events e ON r.canonical_event_id=e.event_id
        JOIN event_group_observations o ON o.event_id=e.event_id
        JOIN event_groups g ON g.id=o.group_id
        JOIN gateway_cloud_report_sources s ON s.report_id=r.id
    """)
    by_event = {row[0]: row for row in postgres}
    members = defaultdict(set)
    for event, _, _, group, *_ in postgres:
        members[group].add(event)
    with closing(sqlite3.connect(lab.path("A"))) as db:
        all_batches = db.execute("SELECT body, latency_ms, cloud_storage_ms FROM outbox WHERE state='delivered'").fetchall()
    event_batch = {}
    for body, rtt, storage in all_batches:
        for report in json.loads(body)["reports"]:
            event_batch[report["event_id"]] = (batch_digest(body), rtt, storage)
    persist = {
        m["event"]: m for m in matched(
            r"Gateway persist event='(?P<event>[^']+)' .* received_mono=(?P<t4>[\d.]+) persisted_mono=(?P<t5>[\d.]+) inserted=1",
            lab.root / "gA.log")
    }
    upload = {m["digest"]: float(m["t6"])*1000 for m in matched(
        r"Gateway upload digest=(?P<digest>[a-f0-9]+) started_mono=(?P<t6>[\d.]+)", lab.root / "gA.log")}
    intake = {m["digest"]: float(m["t7"])*1000 for m in matched(
        r"Gateway batch digest=(?P<digest>[a-f0-9]+) received_mono=(?P<t7>[\d.]+)", lab.root / "cloud.log")}
    relay = {}
    for line in (lab.root / "br.jsonl").read_text(encoding="utf-8").splitlines():
        if line.startswith("{"):
            row = json.loads(line)
            if row["status"] == "accepted":
                relay[row["event_id"]] = row
    values = defaultdict(list)
    result = {}
    for name, items in groups.items():
        ids = {item["payload"]["event_id"] for item in items}
        rows = [by_event[event] for event in ids if event in by_event]
        entry = {"events": [], "missing": len(ids) - len(rows), "fusion_exact": False,
                 "dashboard_alert": False, "dashboard_segment": False, "dash_localization_ws": False}
        result[name] = entry
        if len(rows) != len(ids):
            continue
        group = rows[0][3]
        shape = rows[0][5]
        if isinstance(shape, str):
            shape = json.loads(shape)
        expected_points = {(item["payload"]["longitude"], item["payload"]["latitude"]) for item in items}
        entry.update(group=group, region_type=rows[0][4], geometry=shape,
                     fusion_exact=members[group] == ids and all(row[3] == group for row in rows),
                     segment_correct=shape["type"] == "LineString" and
                     {tuple(point) for point in shape["coordinates"]} == expected_points)
        alerts = [item for item in packets if item.get("event") in ids and item["kind"] == "event_trigger"]
        fused = [item for item in packets if item.get("group") == group and item["kind"] == "event_group"
                 and item.get("nodes") == 2 and item.get("geometry") == "LineString"]
        fused_events = {item["event"] for item in fused}
        loc = [item for item in packets if item.get("group") == group and item["kind"] == "localization_result"
               and item.get("event") in fused_events]
        entry["dash_localization_ws"] = bool(loc)
        first_alert_frame = next((frame for frame in frames if frame.get("event") in ids), None)
        full_frame = next((frame for frame in frames if f"group:{group}" in frame["overlays"]
                           and frame["polygons"] == 0), None)
        entry["dashboard_alert"] = first_alert_frame is not None
        entry["dashboard_segment"] = full_frame is not None
        entry["alert_ws_count"] = len(alerts)
        entry["full_segment_ws_count"] = len(fused)
        entry["websocket_event_ids_unique"] = len(alerts) == len(ids) and {item["event"] for item in alerts} == ids
        for item in items:
            event = item["payload"]["event_id"]
            _, saved, metrics, _, _, _, _, timestamp, source = by_event[event]
            assert item["payload"] == saved and source == "gateway-A"
            assert round(datetime.fromisoformat(timestamp).timestamp()*1000) == saved["event_time_ms"]
            br = relay[event]
            digest, rtt, storage = event_batch[event]
            t = {"T0": item["T0"], "T1": item["attempts"][0]["T1"],
                 "T2": br["br_received_at_ms"] + wall, "T3": br["br_forwarded_at_ms"] + wall,
                 "T4": float(persist[event]["t4"])*1000, "T5": float(persist[event]["t5"])*1000,
                 "T6": upload[digest], "T7": intake[digest], "T8": metrics["localization_done_mono"]*1000}
            entry["events"].append({
                "payload": saved, "timing_mono_ms": t, "ack": item["attempts"][0]["ack"],
                "batch_digest": digest, "http_rtt_ms": rtt, "db_tx_ms": storage, "backend_metrics": metrics,
                "relay_raw": br,
            })
            for key, lo, hi in [
                ("node_to_br", "T1", "T2"), ("br_to_gateway", "T3", "T4"),
                ("gateway_sqlite", "T4", "T5"), ("gateway_batch_wait", "T5", "T6"),
                ("gateway_to_backend", "T6", "T7"), ("backend_receipt_to_localization", "T7", "T8"),
            ]:
                values[key].append(t[hi] - t[lo])
            values["backend_fusion_localization"].append(metrics["fusion_ms"] + metrics["localization_ms"])
            if "post_ingest_wait_ms" in metrics:
                values["backend_post_commit_worker_wait"].append(metrics["post_ingest_wait_ms"])
            values["node_to_durable_ack_rtt"].append(item["attempts"][0]["ack"] - t["T1"])
        send_times = [event["timing_mono_ms"]["T1"] for event in entry["events"]]
        receipts = [event["timing_mono_ms"]["T7"] for event in entry["events"]]
        done = max(event["timing_mono_ms"]["T8"] for event in entry["events"])
        values["last_backend_receipt_to_full_localization"].append(done - max(receipts))
        if alerts and first_alert_frame:
            alert = next(packet for packet in alerts if packet["event"] == first_alert_frame["event"])
            render = first_alert_frame["frame"] + offset
            received = alert["received"] + offset
            entry["alert_timing_mono_ms"] = {"T9": alert["sent"]*1000, "T10": received, "T11": render}
            values["websocket_alert"].append(received - alert["sent"]*1000)
            values["browser_alert_render"].append(render - received)
            values["websocket_alert_and_render"].append(render - alert["sent"]*1000)
            values["first_node_to_first_alert"].append(render - min(send_times))
            alert_receipt = next(event["timing_mono_ms"]["T7"] for event in entry["events"]
                                 if event["payload"]["event_id"] == alert["event"])
            values["backend_to_first_alert"].append(render - alert_receipt)
        if fused and full_frame:
            fused_packet = fused[0]
            render = full_frame["frame"] + offset
            received = fused_packet["received"] + offset
            entry["fusion_timing_mono_ms"] = {"T9": fused_packet["sent"]*1000, "T10": received, "T12": render}
            values["websocket_fusion"].append(received - fused_packet["sent"]*1000)
            values["browser_fusion_render"].append(render - received)
            values["websocket_fusion_and_render"].append(render - fused_packet["sent"]*1000)
            values["first_node_to_fusion"].append(render - min(send_times))
            values["last_node_to_fusion"].append(render - max(send_times))
    total = {
        "intended_events": 2*len(groups), "actual_events": lab.count("events"), "unique_reports": len(by_event),
        "groups_exact": sum(item["fusion_exact"] and item["segment_correct"] for item in result.values()),
        "missing_events": sum(item["missing"] for item in result.values()),
        "duplicate_events": lab.count("events") - len(by_event),
        "incorrect_groups": sum(not item["fusion_exact"] for item in result.values()),
        "displayed_first_alerts": sum(item["dashboard_alert"] for item in result.values()),
        "displayed_segments": sum(item["dashboard_segment"] for item in result.values()),
        "localization_websocket_groups": sum(item["dash_localization_ws"] for item in result.values()),
        "unique_websocket_alert_observations": sum(item["websocket_event_ids_unique"] for item in result.values()),
        "batches": len(all_batches), "reports_per_batch": [len(json.loads(row[0])["reports"]) for row in all_batches],
        "track_points": lab.count("target_track_points"),
    }
    return {"counts": total, "episodes": result, "stats_ms": {k: stats(v) for k, v in values.items()},
            "raw_stage_ms": dict(values), "ws_packets": packets, "render_frames": frames}


def workload(lab, nodes, pool, page, case, episodes):
    wall_pre = calibrate(lambda: time_ns()/1_000_000)
    browser_pre = calibrate(lambda: page.evaluate("performance.now()"))
    # Occurrence times replay a series of independent sounds, separated beyond
    # the default fusion + late-attach windows. Dispatch time is a distinct clock.
    start = ms() + 20
    event_anchor = utc_ms() - (episodes-1)*55_000 - 2000
    all_futures = []
    groups = {}
    for i in range(episodes):
        target = start + i*250 if case == "paced" else start
        sleep(max(0, (target-ms())/1000))
        key = f"{case}-{i+1:02}"
        items = [node.generate(key, event_anchor+i*55_000) for node in nodes]
        groups[key] = items
        all_futures.extend(pool.submit(node.send, row) for node, row in zip(nodes, items))
    for future in all_futures:
        future.result()
    lab.processed(2*episodes)
    lab.wait(lambda: lab.stats("A")["pending_reports"] == 0, "all durable ACKs")
    page.wait_for_function("n => probe.received.filter(p => p.kind === 'localization_result').length >= n", arg=2*episodes)
    page.wait_for_timeout(100)
    packets, frames = page.evaluate("[probe.received, probe.frames]")
    browser_post = calibrate(lambda: page.evaluate("performance.now()"))
    wall_post = calibrate(lambda: time_ns()/1_000_000)
    calibration = {"browser_pre": browser_pre, "browser_post": browser_post,
                   "wall_pre": wall_pre, "wall_post": wall_post}
    for first, last in [(browser_pre, browser_post), (wall_pre, wall_post)]:
        assert abs(first["offset_ms"] - last["offset_ms"]) < 5, calibration
    result = collect(lab, groups, packets, frames, browser_pre["offset_ms"], wall_pre["offset_ms"])
    result["clock_calibration"] = calibration
    return result


def verify_event_history(lab, nodes, pool, page, result, case, shots):
    episodes = result["episodes"]
    expected = {event["payload"]["event_id"]: episode["group"]
                for episode in episodes.values() for event in episode["events"]}
    # Put two later observations ahead of the timed workload to move entries
    # off the latest page. They must not contribute to the timing samples.
    filler = [node.generate(f"{case}-history-page", label="aircraft") for node in nodes]
    for task in [pool.submit(node.send, item) for node, item in zip(nodes, filler)]:
        task.result()
    lab.processed(2 * len(episodes) + len(filler))

    page.reload(wait_until="domcontentloaded")
    page.wait_for_function("probe.open === 1")
    page.locator('.nav-button[data-view-target="events"]').click()
    rows = page.locator("#allEventsBody tr[data-event-id]")
    seen = dict(rows.evaluate_all("rows => rows.map(row => [row.dataset.eventId, row.dataset.gatewayGroup])"))
    assert rows.count() == len(seen), "Duplicate event ID on the latest page"
    latest_count = len(expected.keys() & seen.keys())
    pages = 1
    if len(expected) > latest_count:
        older = page.locator("#olderEventsButton")
        while len(expected.keys() & seen.keys()) < len(expected):
            with page.expect_response(lambda response: "before_id=" in response.url) as response:
                older.click()
            received = response.value.json()["events"]
            assert received, "Event history ended before all measured rows were found"
            page.wait_for_function("""id => Array.from(document.querySelectorAll('#allEventsBody tr'))
                .some(row => row.dataset.eventId === id)""", arg=received[0]["event_id"])
            older_rows = dict(rows.evaluate_all("rows => rows.map(row => [row.dataset.eventId, row.dataset.gatewayGroup])"))
            assert len(older_rows) == len(received) and not (seen.keys() & older_rows.keys())
            seen.update(older_rows)
            pages += 1
        rows.first.click()
        page.locator("#eventDetail .raw-ids").get_by_text("融合群組", exact=False).wait_for()
        shot(page, shots, f"09-{case}-event-history")
        page.locator("#latestEventsButton").click()
        assert rows.count() == 100

    for episode in episodes.values():
        episode["history_view"] = all(seen.get(event["payload"]["event_id"]) == episode["group"]
                                      for event in episode["events"])
    result["counts"].update(history_groups=sum(episode["history_view"] for episode in episodes.values()),
                            history_events=sum(seen.get(event) == group for event, group in expected.items()),
                            history_pages=pages)
    assert result["counts"]["history_groups"] == len(episodes)


def write_csv(path, cases):
    keys = ["case", "episode", "event_ids", "node_ids", "expected_events", "received_events", "group", "fusion_exact",
            "segment_correct", "dashboard_alert", "dashboard_segment", "dash_localization_ws",
            "alert_ws_count", "full_segment_ws_count", "history_view", "result"]
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, keys)
        writer.writeheader()
        for name, result in cases.items():
            for check, passed in result.get("checks", {}).items():
                writer.writerow({"case": name, "episode": check, "result": "pass" if passed else "fail"})
            for episode, items in result.get("functional_events", {}).items():
                writer.writerow({"case": name, "episode": episode,
                                 "event_ids": " ".join(item["payload"]["event_id"] for item in items),
                                 "node_ids": " ".join(item["payload"]["device_id"] for item in items),
                                 "expected_events": len(items), "received_events": len(items), "result": "pass"})
            for episode, data in result.get("episodes", {}).items():
                writer.writerow({"case": name, "episode": episode, "expected_events": 2,
                                 "event_ids": " ".join(item["payload"]["event_id"] for item in data["events"]),
                                 "node_ids": " ".join(item["payload"]["device_id"] for item in data["events"]),
                                 "received_events": 2-data["missing"], "result": "pass" if
                                 all(data.get(k) for k in ("fusion_exact", "segment_correct",
                                                          "dashboard_alert", "dashboard_segment")) else "partial",
                                 **{k: data[k] for k in keys[6:-1] if k in data}})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--dart", required=True)
    parser.add_argument("--browser", required=True)
    parser.add_argument("--case", nargs="+", choices=("functional", "different", "paced", "burst"),
                        default=["functional", "different", "paced", "burst"])
    parser.add_argument("--episodes", type=int, default=50)
    args = parser.parse_args()
    if not e2e.LAB_DSN or not 1 <= args.episodes <= 55:
        parser.error("Use a dedicated loopback MULTI_GATEWAY_TEST_PG_DSN and 1–55 episodes")
    shots = args.output / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)
    scratch = args.work.resolve() / f"dual-node-{uuid4().hex[:10]}"
    scratch.mkdir(parents=True)
    summary = {"work": str(scratch), "transport": "HTTP loopback", "browser_map": "Dashboard coordinate view",
               "backend_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
               "cases": {}}
    with sync_playwright() as pw, pw.chromium.launch(
        executable_path=args.browser, headless=True, args=["--disable-background-networking"],
    ) as browser:
        summary["browser"] = browser.version
        for name in args.case:
            directory = scratch / name
            directory.mkdir()
            print(f"Starting {name}; logs at {directory}", flush=True)
            with contextmanager(e2e.lab_db.__wrapped__)() as database, ExitStack() as stack:
                replay = name in ("paced", "burst")
                lab = Lab(database, directory, stack, args.dart, replay=replay)
                version, = e2e.run_sql(database, "SHOW server_version")
                assert version[0].startswith("17."), version
                summary["postgres"] = version[0]
                lab.cloud(max_age_ms=3600000 if replay else 120000)
                lab.gateway("A")
                lab.relay("A")
                page, errors = browser_setup(browser, lab)
                nodes = [Node(lab, index) for index in (1, 2)]
                with ThreadPoolExecutor(max_workers=12) as pool:
                    if name == "functional":
                        checks, samples, counts = functional(lab, nodes, pool, page, shots)
                        case_result = {"checks": checks, "counts": counts,
                                       "functional_events": samples}
                    elif name == "different":
                        case_result = unrelated(lab, nodes, pool, page, shots)
                    else:
                        case_result = workload(lab, nodes, pool, page, name, args.episodes)
                        verify_event_history(lab, nodes, pool, page, case_result, name, shots)
                case_result["javascript_errors"] = errors
                summary["cases"][name] = case_result
                (args.output / "dual-node-latency-results.json").write_text(
                    json.dumps(summary, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
                write_csv(args.output / "dual-node-test-results.csv", summary["cases"])
                print(json.dumps({"case": name, **case_result["counts"], "js_errors": errors}, default=str), flush=True)
                assert not errors, errors


if __name__ == "__main__":
    main()
