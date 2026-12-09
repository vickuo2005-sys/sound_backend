import asyncio
import json
import os
import secrets
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from socket import socket
from threading import Thread
from time import monotonic, sleep

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import ValidationError

from local_gateway.app import create_app
from local_gateway.config import RENDER_TEST_URL, Settings
from local_gateway.contracts import SCHEMA_VERSION, GatewayBatch, NodeReport, utc_ms
from local_gateway.simulators import create_mock
from local_gateway.store import Store
from local_gateway.uploader import ACK_MESSAGE, retry_delay_ms, upload

EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "local_gateway/examples/two-node-batch.json"


def periodic(device_id="node_02", timestamp_ms=1794650400300, **extra):
    return {"device_id": device_id, "timestamp_ms": timestamp_ms, "detected": False, "battery": 71, **extra}


def event(**extra):
    return {
        "device_id": "node_01",
        "timestamp_ms": 1794650400000,
        "gps_time_ms": 1794650400000,
        "latitude": 25.0478,
        "longitude": 121.517,
        "detected": True,
        "event_id": "event_001",
        "event_time_ms": 1794650399500,
        "label": "drone",
        "confidence": 0.93,
        "battery": 85,
    } | extra


def packet(*reports):
    return {
        "schema_version": SCHEMA_VERSION,
        "gateway_id": "gateway-01",
        "reports": [NodeReport.model_validate(report).model_dump() for report in reports],
    }


def test_event_coalesce_advances_routine_batch_without_letting_retries_change_it(tmp_path, monkeypatch):
    clock = iter([1000, 1010, 1050, 1060, 1060, 1061])
    monkeypatch.setattr("local_gateway.store.utc_ms", lambda: next(clock))
    store = Store(tmp_path / "timing.db")
    store.initialize("gateway-01", "mock", "isolated")
    assert store.receive(NodeReport.model_validate(periodic()))
    assert store.receive(NodeReport.model_validate(event()))
    assert store.build("gateway-01", 1000, 50) == (False, 1060)
    assert store.build("gateway-01", 1000, 50) == (True, None)
    claim, _ = store.claim(4000)
    assert json.loads(claim.body) == packet(periodic(), event())
    assert store.build("gateway-01", 1000, 50) == (False, None)


def poll(read, ready, timeout=5):
    deadline = monotonic() + timeout
    result = read()
    while not ready(result) and monotonic() < deadline:
        sleep(0.01)
        result = read()
    assert ready(result), result
    return result


@pytest.fixture
def settings(monkeypatch, tmp_path):
    for key in os.environ:
        if key.startswith("GATEWAY_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GATEWAY_DB_PATH", str(tmp_path / "gateway.db"))
    monkeypatch.setenv("GATEWAY_RECEIVE_TOKEN", secrets.token_urlsafe())
    monkeypatch.setenv("GATEWAY_UPLOAD_TOKEN", secrets.token_urlsafe())
    return Settings.from_env()


@pytest.fixture
def auth(settings):
    return {"x-gateway-token": settings.receive_token}


@pytest.fixture
def backend(settings):
    mock = FastAPI()
    state = {"response": 200, "received": [], "retry_after": None}

    @mock.post("/api/test-gateway")
    async def accept(request: Request):
        if request.headers.get("x-upload-token") != settings.upload_token:
            return JSONResponse(status_code=401, content={})
        body = await request.body()
        state["received"].append(body)
        status = state["response"]
        if status == "invalid_ack":
            return {"status": "ok", "message": ACK_MESSAGE, "received_at_ms": utc_ms(), "received": {}}
        headers = {"Retry-After": state["retry_after"]} if state["retry_after"] is not None else {}
        return JSONResponse(
            status_code=status,
            headers=headers,
            content={
                "status": "ok" if status == 200 else "error",
                "message": ACK_MESSAGE,
                "received_at_ms": utc_ms(),
                "received": json.loads(body),
            },
        )

    with socket() as listener:
        listener.bind(("127.0.0.1", 0))
        state["url"] = f"http://127.0.0.1:{listener.getsockname()[1]}/api/test-gateway"
        server = uvicorn.Server(uvicorn.Config(mock, log_level="error", access_log=False, lifespan="off"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            poll(lambda: server.started, bool)
            yield state
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


@pytest.fixture
def configured(settings, backend):
    return replace(settings, backend_url=backend["url"], batch_interval=0.15, retry_base=0.2, retry_max=0.4)


def stats(client, auth):
    response = client.get("/stats", headers=auth)
    response.raise_for_status()
    return response.json()


def test_example_and_mock_validate_independent_batch(settings):
    payload = json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))
    assert payload == packet(event(), periodic())
    with TestClient(create_mock()) as client:
        url = "/api/test-gateway"
        assert client.post(url, json=payload).status_code == 401
        headers = {"x-upload-token": settings.upload_token}
        response = client.post(url, json=payload, headers=headers)
        assert response.status_code == 200
        assert response.json()["received"] == payload
        assert client.post(url, json={**payload, "batch_id": "old"}, headers=headers).status_code == 422


@pytest.mark.parametrize("changes", [
    {"timestamp_ms": None},
    {"timestamp_ms": "1794650400300"},
    {"timestamp_ms": True},
    {"gps_time_ms": -1},
    {"battery": -1},
    {"battery": 101},
    {"battery": 50.5},
    {"battery": True},
    {"latitude": 25},
    {"latitude": 91, "longitude": 121},
    {"latitude": 25, "longitude": 181},
    {"latitude": float("nan"), "longitude": 121},
    {"detected": "false"},
    {"device_id": " "},
    {"event_id": "unexpected"},
    {"event_time_ms": 0},
    {"label": "drone"},
    {"confidence": 0},
    {"version": 1},
    {"sequence": 1},
    {"extra": "data"},
])
def test_invalid_periodic_reports(changes):
    with pytest.raises(ValidationError):
        NodeReport.model_validate(periodic() | changes)


@pytest.mark.parametrize("key", ["device_id", "timestamp_ms", "detected", "battery"])
def test_missing_required_report_fields(key):
    report = periodic()
    report.pop(key)
    with pytest.raises(ValidationError):
        NodeReport.model_validate(report)


@pytest.mark.parametrize("changes", [
    {"event_id": None},
    {"event_id": " "},
    {"event_time_ms": None},
    {"label": None},
    {"label": " "},
    {"confidence": 1.01},
    {"confidence": -0.01},
])
def test_invalid_detected_reports(changes):
    with pytest.raises(ValidationError):
        NodeReport.model_validate(event(**changes))


def test_nullable_fields_and_boundaries():
    assert NodeReport.model_validate(event(confidence=None)).confidence is None
    assert NodeReport.model_validate(event(event_time_ms=0, confidence=1, battery=0)).event_time_ms == 0
    assert NodeReport.model_validate(periodic(battery=100, latitude=90, longitude=-180)).battery == 100


def test_receiver_rejects_wrong_token_and_invalid_body(configured, auth):
    with TestClient(create_app(configured)) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/stats").status_code == 401
        assert client.get("/debug/last-batch").status_code == 401
        assert client.post("/v1/reports", json=periodic()).status_code == 401
        wrong = {"x-gateway-token": secrets.token_urlsafe()}
        assert client.post("/v1/reports", json=periodic(), headers=wrong).status_code == 401
        assert client.post("/v1/reports", json={"device_id": "node_02"}, headers=auth).status_code == 422
        assert client.get("/debug/last-batch", headers=auth).status_code == 404
        assert stats(client, auth)["received_reports"] == 0


def test_two_nodes_same_timestamp_and_out_of_order_preserve_originals(configured, auth, backend):
    timestamp = 1794650400300
    reports = [
        periodic(timestamp_ms=timestamp),
        event(timestamp_ms=timestamp),
        periodic(timestamp_ms=timestamp - 900),
    ]
    with TestClient(create_app(replace(configured, batch_interval=0.4))) as client:
        for report in reports:
            assert client.post("/v1/reports", headers=auth, json=report).status_code == 201
        result = poll(lambda: stats(client, auth), lambda result: result["delivered_batches"] == 1)
        assert result["received_reports"] == 3
        assert result["distinct_nodes"] == 2
        assert result["pending_reports"] == 0
        assert result["last_upload"]["reason"] == "mock_backend_ack"
        assert result["last_upload"]["latency_ms"] >= 0
        response = client.get("/debug/last-batch", headers=auth)
        assert response.content == backend["received"][0]
        assert response.json() == packet(*reports)


def test_duplicate_submissions_arent_stored_twice_even_after_restart(configured, auth):
    configured = replace(configured, batch_interval=3)
    with TestClient(create_app(configured)) as client:
        with ThreadPoolExecutor(max_workers=6) as executor:
            statuses = list(executor.map(
                lambda _: client.post("/v1/reports", headers=auth, json=event()).status_code,
                range(8),
            ))
        assert sorted(statuses) == [200] * 7 + [201]
        assert client.post("/v1/reports", headers=auth, json=periodic()).status_code == 201
        assert client.post("/v1/reports", headers=auth, json=packet(periodic())["reports"][0]).status_code == 200
    with TestClient(create_app(configured)) as client:
        for report, expected in [
            (event(battery=83), 200),
            (event(device_id="node_02"), 201),
            (periodic(battery=70), 201),
        ]:
            assert client.post("/v1/reports", headers=auth, json=report).status_code == expected
        result = stats(client, auth)
        assert result["received_reports"] == 4
        assert result["duplicate_reports"] == 9


def test_one_node_inbox_recovers_after_restart(configured, auth, backend):
    with TestClient(create_app(replace(configured, batch_interval=10))) as client:
        assert client.post("/v1/reports", headers=auth, json=event()).status_code == 201
        assert client.get("/debug/last-batch", headers=auth).status_code == 404
        assert stats(client, auth)["pending_reports"] == 1
    with TestClient(create_app(configured)) as client:
        poll(lambda: stats(client, auth), lambda result: result["delivered_batches"] == 1)
        assert json.loads(backend["received"][0]) == packet(event())


@pytest.mark.parametrize("first_status", [429, 503])
def test_retry_recovers_after_restart_with_identical_bytes(configured, auth, backend, first_status):
    backend["response"] = first_status
    backend["retry_after"] = "1"
    configured = replace(configured, retry_max=1.0)
    with TestClient(create_app(configured)) as client:
        assert client.post("/v1/reports", headers=auth, json=event()).status_code == 201
        failed = poll(lambda: stats(client, auth), lambda result: result["errors"] >= 1)
        assert failed["last_upload"]["http_status"] == first_status
        assert failed["last_upload"]["outcome"] == "retry"
        assert failed["pending_reports"] == 1
        assert failed["delivered_batches"] == 0
        assert failed["failed_reports"] == 0
    backend["response"] = 200
    with TestClient(create_app(configured)) as client:
        result = poll(lambda: stats(client, auth), lambda result: result["delivered_batches"] == 1)
        assert result["retries"] >= 1
        assert result["pending_reports"] == 0
        assert all(item == backend["received"][0] for item in backend["received"])
        assert json.loads(backend["received"][0]) == packet(event())


def test_interrupted_upload_recovers_after_lease(configured, auth, backend):
    store = Store(configured.db_path)
    store.initialize(configured.gateway_id, configured.backend_mode, configured.backend_url)
    store.receive(NodeReport.model_validate(event()))
    assert store.build(configured.gateway_id, 0)[0]
    claim, _ = store.claim(lease_ms=250)
    assert claim is not None

    with TestClient(create_app(configured)) as client:
        result = poll(lambda: stats(client, auth), lambda result: result["delivered_batches"] == 1)
        assert result["retries"] == 1
        assert backend["received"] == [claim.body.encode("utf-8")]
        # A stale worker cannot overwrite the newer successful attempt.
        store.finish(claim, outcome="rejected", reason="http_error", http_status=401,
                     latency_ms=20, retry_ms=None)
        assert stats(client, auth)["delivered_batches"] == 1


@pytest.mark.parametrize("failure", [401, 403, 422, 307, "invalid_ack"])
def test_permanent_errors_keep_reports_and_move_on(configured, auth, backend, failure):
    backend["response"] = failure
    with TestClient(create_app(configured)) as client:
        assert client.post("/v1/reports", headers=auth, json=event()).status_code == 201
        failed = poll(lambda: stats(client, auth), lambda result: result["failed_batches"] == 1)
        assert failed["failed_reports"] == 1
        assert failed["errors"] == 1
        assert failed["pending_reports"] == 0
        assert failed["delivered_batches"] == 0
        assert client.get("/debug/last-batch", headers=auth).json() == packet(event())
        with Store(configured.db_path).connect() as connection:
            assert json.loads(connection.execute("SELECT body FROM inbox").fetchone()[0]) == event()

        backend["response"] = 200
        assert client.post("/v1/reports", headers=auth, json=periodic()).status_code == 201
        result = poll(lambda: stats(client, auth), lambda result: result["delivered_batches"] == 1)
        assert result["failed_reports"] == 1
        assert result["retries"] == 0
        assert len(backend["received"]) == 2


def test_report_count_triggers_early_batch_and_splits(configured, auth, backend):
    with TestClient(create_app(replace(configured, batch_interval=30))) as client:
        for offset in range(65):
            report = periodic(timestamp_ms=1794650400300 + offset)
            assert client.post("/v1/reports", headers=auth, json=report).status_code == 201
        result = poll(lambda: stats(client, auth), lambda result: result["delivered_batches"] == 1)
        assert result["pending_reports"] == 1
        assert len(json.loads(backend["received"][0])["reports"]) == 64
    with TestClient(create_app(configured)) as client:
        poll(lambda: stats(client, auth), lambda result: result["delivered_batches"] == 2)
        assert json.loads(backend["received"][1]) == packet(periodic(timestamp_ms=1794650400364))


def test_33_distinct_nodes_split_without_losing_any(configured, auth, backend):
    with TestClient(create_app(replace(configured, batch_interval=10))) as client:
        reports = [periodic(device_id=f"node_{i:02}") for i in range(33)]
        for report in reports:
            assert client.post("/v1/reports", headers=auth, json=report).status_code == 201
        with pytest.raises(ValidationError):
            GatewayBatch.model_validate(packet(*reports))
    with TestClient(create_app(configured)) as client:
        result = poll(lambda: stats(client, auth), lambda result: result["delivered_batches"] == 2)
        assert result["distinct_nodes"] == 33
        assert [json.loads(body) for body in backend["received"]] == [packet(*reports[:32]), packet(reports[32])]


@pytest.mark.parametrize("failure", [httpx.ConnectError("offline"), httpx.ReadTimeout("timeout")])
def test_network_errors_retry_without_reporting_ack(settings, failure):
    async def check():
        def request_handler(_request):
            raise failure

        async with httpx.AsyncClient(transport=httpx.MockTransport(request_handler)) as client:
            result, _ = await upload(client, settings, json.dumps(packet(event())))
        assert result.outcome == "retry"
        assert result.reason in {"network_error", "timeout"}

    asyncio.run(check())


def test_exponential_retry_and_retry_after(settings):
    assert retry_delay_ms(settings, 1, None) == 1000
    assert retry_delay_ms(settings, 2, None) == 2000
    assert retry_delay_ms(settings, 3, "9") == 9000
    assert retry_delay_ms(settings, 5000, None) == 60_000
    assert retry_delay_ms(settings, 1, "garbage") == 1000


def test_production_routes_are_rejected_by_configuration(settings, monkeypatch):
    monkeypatch.setenv("GATEWAY_BACKEND_MODE", "render-test")
    assert Settings.from_env().backend_url == RENDER_TEST_URL
    for url in (
        "https://sound-backend.onrender.com/api/test-gateway",
        "https://sound-backend-staging.onrender.com/events",
        "https://sound-backend-staging.onrender.com/telemetry/v1",
    ):
        monkeypatch.setenv("GATEWAY_BACKEND_URL", url)
        with pytest.raises(ValueError):
            Settings.from_env()


def test_queue_cannot_be_reused_by_different_destinations(settings):
    store = Store(settings.db_path)
    store.initialize(settings.gateway_id, settings.backend_mode, settings.backend_url)
    with pytest.raises(ValueError, match="separate GATEWAY_DB_PATH"):
        store.initialize(settings.gateway_id, "render-test", RENDER_TEST_URL)


def test_existing_render_test_api_ack_contract_in_process(settings, monkeypatch):
    import main as backend_app

    monkeypatch.setenv("UPLOAD_TOKEN", settings.upload_token)
    staging = replace(settings, backend_mode="render-test", backend_url=RENDER_TEST_URL)

    async def check():
        transport = httpx.ASGITransport(app=backend_app.app)
        async with httpx.AsyncClient(transport=transport) as client:
            result, _ = await upload(client, staging, json.dumps(packet(event(), periodic())))
        assert result.outcome == "acknowledged"
        assert result.reason == "render_test_api_ack"

    asyncio.run(check())


def test_windows_style_smoke_uses_real_loopback_servers(settings, monkeypatch):
    monkeypatch.setenv("GATEWAY_BACKEND_MODE", "render-test")
    result = subprocess.run(
        [sys.executable, "-m", "local_gateway", "smoke"],
        cwd=EXAMPLE_PATH.parents[2], capture_output=True, check=False, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stderr
    batch = GatewayBatch.model_validate_json(result.stdout)
    assert [(report.device_id, report.detected) for report in batch.reports] == [
        ("node_01", True), ("node_02", False),
    ]
    assert batch.reports[0].event_time_ms == batch.reports[0].timestamp_ms - 500
    assert "Mock Backend ACK verified: 2 reports, 2 nodes, 1 batch." in result.stderr
