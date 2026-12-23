
"""Same Windows loopback workload against two Git checkouts and isolated PostgreSQL.

Run after installing requirements-dev.txt. The existing E2E fixture owns temporary
databases. Chrome/Edge is optional; browser measurements use a fresh headless profile.
"""

import argparse
import ctypes
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from time import monotonic, sleep, time_ns
from uuid import uuid4

import httpx
from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_multi_gateway_e2e as e2e  # noqa: E402
from local_gateway.smoke import stop_process  # noqa: E402

PROFILES = {"fixed": ("1", ""), "short": ("0.20", ""), "immediate": ("1", "0"), "coalesced": ("1", "50")}
LAUNCH = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def milliseconds():
    return time_ns() // 1_000_000


def percentiles(values):
    if not values:
        return None
    ordered = sorted(values)

    def p(fraction):
        return round(ordered[math.ceil(len(ordered) * fraction) - 1], 3)

    return {
        "n": len(ordered), "p50_ms": p(.5), "p95_ms": p(.95),
        "p99_ms": p(.99) if len(ordered) >= 100 else None,
        "max_ms": round(ordered[-1], 3), "average_ms": round(sum(ordered) / len(ordered), 3),
    }


class Lab(e2e.Lab):
    def __init__(self, dsn, root, stack, lanes, policy, diagnostics):
        super().__init__(dsn, root, stack)
        self.lanes = "ABCD"[:lanes]
        names = ["cloud", *[f"{kind}{key}" for key in self.lanes for kind in ("g", "r")]]
        self.ports = dict(zip(names, e2e.free_ports(len(names))))
        self.upload = {f"gateway-{key}": uuid4().hex for key in self.lanes}
        self.receive = {key: uuid4().hex for key in self.lanes}
        self.policy = policy
        self.diagnostics = diagnostics

    def launch(self, name, arguments, settings):
        settings["GATEWAY_LATENCY_DIAGNOSTICS"] = "true" if self.diagnostics else "false"
        if name.startswith("g"):
            settings["GATEWAY_BATCH_INTERVAL_SECONDS"], settings["GATEWAY_EVENT_COALESCE_MS"] = PROFILES[self.policy]
        super().launch(name, arguments, settings)


BROWSER_PROBE = """
(() => {
    const WS = window.WebSocket;
    window.latencyFrames = [];
    window.latencySocketReady = false;
    window.latencySocketOpens = 0;
    window.WebSocket = class extends WS {
        constructor(...args) {
            super(...args);
            this.addEventListener('open', () => {
                window.latencySocketReady = true;
                window.latencySocketOpens += 1;
            });
            this.addEventListener('close', () => window.latencySocketReady = false);
            this.addEventListener('message', message => {
                const packet = JSON.parse(message.data);
                if (!['event_trigger', 'event_group', 'localization_result', 'track_update'].includes(packet.type)) return;
                const received = performance.now();
                const group = packet.group || {};
                const loc = packet.localization || {};
                const track = packet.track || {};
                const point = track.recent_points?.at(-1) || {};
                requestAnimationFrame(() => requestAnimationFrame(() => {
                    const framed = performance.now();
                    window.latencyFrames.push({
                        kind: packet.type, event: packet.event_id || packet.gateway_latency?.event_id,
                        group: group.id || loc.group_id || point.group_id,
                        nodes: group.node_count || loc.node_count,
                        frame_ms: performance.timeOrigin + framed,
                        received_ms: performance.timeOrigin + received, apply_frame_ms: framed - received,
                        rendered_event: document.querySelector('#liveDetectionBody .detection-meta .mono')?.textContent
                    });
                }));
            });
        }
    };
})();
"""


class Browser:
    def __init__(self, stack, executable, root, origin):
        profile = root / "chromium-profile"
        process = subprocess.Popen(
            [executable, "--headless=new", "--disable-gpu", "--no-first-run", "--disable-extensions",
             "--disable-background-networking", "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=LAUNCH,
        )
        stack.callback(stop_process, process)
        endpoint = profile / "DevToolsActivePort"
        end = monotonic() + 20
        while not endpoint.exists():
            assert process.poll() is None and monotonic() < end, "Headless Chromium failed to start"
            sleep(.05)
        port = endpoint.read_text(encoding="utf-8").splitlines()[0]
        with httpx.Client(trust_env=False) as client:
            pages = client.get(f"http://127.0.0.1:{port}/json/list").raise_for_status().json()
        page = next(item for item in pages if item["type"] == "page")
        self.socket = stack.enter_context(connect(page["webSocketDebuggerUrl"], proxy=None))
        self.seq = 0
        self.rpc("Page.enable")
        self.rpc("Page.addScriptToEvaluateOnNewDocument", source=BROWSER_PROBE)
        self.rpc("Page.navigate", url=f"{origin}/dashboard")
        end = monotonic() + 15
        while not self.js("window.latencySocketReady === true"):
            assert monotonic() < end, self.js("[document.URL, typeof window.latencyFrames, typeof WebSocket]")
            sleep(.08)

    def rpc(self, method, **params):
        self.seq += 1
        self.socket.send(json.dumps(dict(id=self.seq, method=method, params=params)))
        while True:
            packet = json.loads(self.socket.recv(timeout=12))
            if packet.get("id") == self.seq:
                assert "error" not in packet, packet["error"] if "error" in packet else method
                return packet["result"]

    def js(self, expression):
        return self.rpc("Runtime.evaluate", expression=expression, returnByValue=True)["result"].get("value")


class MemoryInfo(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong), ("faults", ctypes.c_ulong),
        *[(name, ctypes.c_size_t) for name in ("peak", "current", "quota_peak_paged", "quota_paged",
           "quota_peak_nonpaged", "quota_nonpaged", "pagefile", "peak_pagefile")],
    ]


def resources(processes):
    if os.name != "nt":
        return None
    result = {}
    for name, process in processes.items():
        handle = ctypes.c_void_p(int(process._handle))
        created, exited, kernel, user = [ctypes.c_ulonglong() for _ in range(4)]
        working = MemoryInfo()
        working.cb = ctypes.sizeof(working)
        if (ctypes.windll.kernel32.GetProcessTimes(handle, *map(ctypes.byref, (created, exited, kernel, user)))
                and ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(working), working.cb)):
            result[name] = {"cpu_s": round((kernel.value + user.value) / 10_000_000, 3),
                            "peak_working_set_mib": round(working.peak / 2**20, 2)}
    return result


def make_report(node, scenario, index, anchor, expected):
    event_time = anchor + index * 55_000 + (node * 265 if expected > 3 else node * 1250)
    payload = e2e.report(node if node <= 3 else 4, f"{scenario}-{index:02}", event_time)
    payload["device_id"] = f"node_{node:02}"
    if node <= expected:
        lat, lon = e2e.COORDS[(node - 1) % len(e2e.COORDS)]
        payload.update(
            detected=True, latitude=lat + (node // 3) * 0.000003, longitude=lon,
            gps_time_ms=payload["timestamp_ms"], event_id=f"{scenario}-{index:02}-n{node:02}",
            event_time_ms=event_time, label="drone", confidence=.93,
        )
    return payload


def capture_results(lab, expected, sent_on, browser, scenario, elapsed, node_to_gateway):
    counts = {table: lab.count(table) for table in ("events", "event_groups", "target_track_points", "localization_results")}
    rows = e2e.run_sql(lab.dsn, """
        SELECT r.canonical_event_id, r.received_at_ms, r.processed_at_ms, r.metrics, o.group_id::text, r.payload
        FROM gateway_cloud_reports r LEFT JOIN event_group_observations o ON o.event_id=r.canonical_event_id
        WHERE r.processed_at_ms IS NOT NULL ORDER BY r.id
    """)
    by_event = {event_id: (received, processed, metrics, group)
                for event_id, received, processed, metrics, group, _ in rows if event_id}
    event_groups = defaultdict(list)
    for event_id, (received, processed, metrics, group) in by_event.items():
        event_groups[group].append((event_id, received, processed, metrics))
    expected_geometry = "segment" if expected == 2 else "polygon"
    geom = e2e.run_sql(lab.dsn, "SELECT region_type,count(*) FROM event_groups GROUP BY region_type")
    valid = sum(
        len(members) == expected and len({item[0].rsplit("-", 1)[0] for item in members}) == 1
        for group, members in event_groups.items() if group is not None
    )
    episode_count = len(sent_on)
    evidence = {
        **counts, "episodes": episode_count, "geometry_counts": dict(geom), "fully_correct_groups": valid,
        "missing_events": (episode_count * expected) - len(by_event),
        "duplicate_events": counts["events"] - len(by_event),
        "tracking_decisions": dict(Counter(value[2].get("tracking_decision", "unclassified")
                                           for value in by_event.values())),
    }
    metrics = defaultdict(list, node_to_gateway_ack_ms=node_to_gateway)
    for _, received, processed, data, _, _ in rows:
        for field, value in (data or {}).items():
            if (field.endswith("_ms") or field == "sql_calls") and type(value) in (int, float):
                metrics[field].append(value)
        metrics["cloud_worker_queue_estimate_ms"].append(max(0, processed - received - data["processing_ms"]))
    storage_counts = 0
    for key in lab.lanes:
        with closing(sqlite3.connect(lab.path(key))) as db:
            for total, latency in db.execute("""
                SELECT result_at_ms-queued_at_ms, latency_ms FROM inbox JOIN outbox ON outbox.id=inbox.outbox_id
            """):
                metrics["gateway_receive_to_cloud_ack_ms"].append(total)
                metrics["gateway_batch_wait_estimate_ms"].append(max(0, total-latency))
            for rtt, storage in db.execute("SELECT latency_ms,cloud_storage_ms FROM outbox WHERE state='delivered'"):
                metrics["gateway_cloud_http_rtt_ms"].append(rtt)
                if storage is not None:
                    metrics["cloud_transaction_with_commit_ms"].append(storage)
                storage_counts += 1

    log_fields = {"sqlite_ack_ms", "gateway_rtt_ms", "queue_ms", "publish_ms",
                  "sql_calls", "sql_io_ms", "commit_ms", "validation_ms"}
    for path in lab.root.glob("*.log"):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not any(marker in line for marker in ("Gateway admission", "BR forward", "Gateway persist", "Gateway notification")):
                continue
            for label, number in re.findall(r"([a-z_]+)=([0-9.]+)", line):
                if label in log_fields:
                    metrics["log_" + label].append(float(number))

    if browser:
        deadline = monotonic() + 10
        while True:
            frames = browser.js("window.latencyFrames") or []
            final = {sample.get("group") for sample in frames
                     if sample["kind"] == "event_group" and sample.get("nodes") == expected}
            if len(final) >= episode_count or monotonic() >= deadline:
                break
            sleep(.12)
        seen = defaultdict(set)
        for frame in sorted(frames, key=lambda item: item["received_ms"]):
            kind = frame["kind"]
            observed = by_event.get(frame.get("event"))
            group = frame.get("group") or (observed[3] if observed else None)
            members = event_groups.get(group)
            if not members:
                continue
            receipt = min(row[1] for row in members)
            episode = members[0][0].rsplit("-", 1)[0]
            name = None
            if kind == "event_trigger":
                name = "first_alert"
            elif kind == "event_group" and frame.get("nodes", 0) >= 2:
                name = "first_region"
            elif kind == "track_update":
                name = "tracking_update"
            if name and group not in seen[name]:
                seen[name].add(group)
                metrics[f"cloud_to_{name}_ws_ms"].append(max(0, frame["received_ms"] - receipt))
                metrics[f"cloud_to_{name}_frame_ms"].append(max(0, frame["frame_ms"] - receipt))
                if name == "first_alert":
                    metrics["node_send_to_first_alert_frame_ms"].append(max(0, frame["frame_ms"] - sent_on[episode]))
            if kind == "event_group" and frame.get("nodes") == expected and group not in seen["final"]:
                seen["final"].add(group)
                metrics["cloud_to_final_region_frame_ms"].append(max(0, frame["frame_ms"] - receipt))
                metrics["node_send_to_final_region_frame_ms"].append(max(0, frame["frame_ms"] - sent_on[episode]))
            metrics["browser_receive_to_frame_ms"].append(frame["apply_frame_ms"])
        evidence["browser_group_frames"] = len(seen["final"])
        evidence["dashboard_event_in_dom"] = any(sample.get("rendered_event") in by_event for sample in frames)
        evidence["browser_socket_open"] = bool(browser.js("window.latencySocketReady"))
        evidence["browser_socket_open_count"] = browser.js("window.latencySocketOpens")

    for members in event_groups.values():
        if len(members) == expected:
            receipt = min(item[1] for item in members)
            _, last_receipt, _, data = max(members, key=lambda item: item[2])
            metrics["cloud_first_receipt_to_full_region_localization_ms"].append(
                max(0, last_receipt + data["received_to_localization_ms"] - receipt)
            )
    assert evidence["missing_events"] == 0 and evidence["duplicate_events"] == 0, evidence
    return {
        **evidence, "batches": storage_counts, "elapsed_s": round(elapsed, 3),
        "reports_per_second": round(len(rows) / elapsed, 2),
        "event_fusion_correct_pct": 100 * valid / episode_count,
        "resources": resources(lab.processes),
        "stages": {field: percentiles(data) for field, data in metrics.items() if data},
        "expected_geometry": expected_geometry,
    }


def run_case(workspace, ref, args, name, lanes, policy, burst=False):
    directory = workspace / name
    directory.mkdir()
    e2e.ROOT = ref
    expected = {1: 2, 2: 3, 4: 7}[lanes]
    with contextmanager(e2e.lab_db.__wrapped__)() as database, ExitStack() as stack:
        lab = Lab(database, directory, stack, lanes, policy, args.diagnostics)
        lab.cloud(max_age_ms=3600000)
        for lane in lab.lanes:
            lab.gateway(lane)
            lab.relay(lane)
        browser = Browser(stack, args.browser, directory, lab.url("cloud")) if args.browser else None
        if args.soak_seconds:
            if browser is None:
                raise ValueError("WebSocket soak requires --browser")
            sleep(args.soak_seconds)
            assert browser.js("window.latencySocketOpens === 1 && window.latencySocketReady"), "WebSocket disconnected during idle soak"
        anchor = milliseconds() - args.episodes * 55_000 - 1000
        sent_on = {}
        rtts = []
        start = monotonic()

        def send(lane, lane_index, episode_index):
            for node in (lane_index * 2 + 1, lane_index * 2 + 2):
                report = make_report(node, name, episode_index, anchor, expected)
                before = monotonic()
                lab.push(lane, report)
                rtts.append((monotonic() - before) * 1000)

        with ThreadPoolExecutor(max_workers=lanes * (3 if burst else 1)) as pool:
            all_work = []
            for episode_index in range(args.episodes):
                sent_on[f"{name}-{episode_index:02}"] = milliseconds()
                futures = [pool.submit(send, lane, index, episode_index) for index, lane in enumerate(lab.lanes)]
                if burst:
                    all_work.extend(futures)
                else:
                    for future in futures:
                        future.result()
                    if args.suite == "paced":
                        sleep(.25)
            for future in all_work:
                future.result()

        lab.processed(args.episodes * lanes * 2)
        lab.wait(lambda: all(lab.stats(key)["pending_reports"] == 0 for key in lab.lanes), "all Gateway ACKs")
        results = capture_results(lab, expected, sent_on, browser, name, monotonic() - start, rtts)
        return {"lanes": lanes, "policy": policy, "burst": burst, **results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--browser")
    parser.add_argument("--episodes", type=int, default=50)
    parser.add_argument("--diagnostics", action="store_true")
    parser.add_argument("--suite", choices=("topology", "batch", "quick", "paced"), default="topology")
    parser.add_argument("--soak-seconds", type=int, default=0)
    args = parser.parse_args()
    if not e2e.LAB_DSN:
        parser.error("Set MULTI_GATEWAY_TEST_PG_DSN to the isolated local database first")
    if not 1 <= args.episodes <= 55:
        parser.error("The isolated lab accepts 1–55 episodes")
    cwd = args.work.resolve()
    cwd.mkdir(parents=True, exist_ok=True)
    scratch = cwd / ("latency-run-" + uuid4().hex[:10])
    scratch.mkdir()
    matrix = {
        "topology": [("one", 1, "short", False), ("two", 2, "short", False),
                     ("four", 4, "short", False), ("burst", 4, "short", True)],
        "batch": [(policy, 2, policy, False) for policy in PROFILES],
        "quick": [("two", 2, "short", False)],
        "paced": [("paced", 2, "short", False)],
    }[args.suite]
    checkout = args.checkout.resolve(strict=True)
    revision = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    output = {"checkout_commit": revision, "diagnostics": args.diagnostics, "soak_seconds": args.soak_seconds, "cases": {}}
    for name, lanes, policy, burst in matrix:
        print(f"Running {name} ({args.episodes} episodes, {lanes} Gateways, {policy})", flush=True)
        results = run_case(scratch, checkout, args, name, lanes, policy, burst)
        output["cases"][name] = results
        args.output.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
        print(f"{name}: {results['event_fusion_correct_pct']:.1f}% exact membership, {results['batches']} batches", flush=True)


if __name__ == "__main__":
    main()
