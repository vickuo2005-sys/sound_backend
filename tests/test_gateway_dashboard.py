import hashlib
import json
import secrets
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import main
from local_gateway.dashboard_feed import DEFAULT_URL, feed_url, publish
from services import gateway_dashboard

EXAMPLE = Path(__file__).resolve().parents[1] / "local_gateway/examples/two-node-batch.json"
URL = gateway_dashboard.FEED_PATH


@pytest.fixture
def setup(monkeypatch):
    read = secrets.token_urlsafe()
    write = secrets.token_urlsafe()
    monkeypatch.setenv("GATEWAY_DASHBOARD_ENABLED", "true")
    monkeypatch.setenv("GATEWAY_DASHBOARD_READ_TOKEN", read)
    monkeypatch.setenv("GATEWAY_DASHBOARD_WRITE_TOKEN", write)
    monkeypatch.setattr(gateway_dashboard, "feed", gateway_dashboard.RecentGatewayReports())
    return {
        "read": {"x-gateway-dashboard-read-token": read},
        "write": {"x-gateway-dashboard-write-token": write},
    }


def post(client, headers, payload):
    content = json.dumps(payload)
    return client.post(
        URL, content=content,
        headers={**headers, "Idempotency-Key": hashlib.sha256(content.encode()).hexdigest()},
    )


def test_feature_and_tab_hidden_without_explicit_configuration(monkeypatch):
    monkeypatch.delenv("GATEWAY_DASHBOARD_ENABLED", raising=False)
    monkeypatch.setattr(main, "DASHBOARD_V2_ENABLED", True)
    client = TestClient(main.app)
    assert client.get(URL).status_code == 404
    assert client.post(URL, content=b"bad json").status_code == 404
    assert client.get("/dashboard/gateway-test").status_code == 404
    assert 'data-view-target="gateway-test"' not in client.get("/dashboard").text


def test_gateway_preview_follows_existing_dashboard_nav_in_both_versions(setup, monkeypatch):
    client = TestClient(main.app)
    monkeypatch.setattr(main, "DASHBOARD_V2_ENABLED", True)
    html = client.get("/dashboard").text
    assert 'data-view-target="gateway-test"' in html
    assert 'id="gatewayTestEvents"' in html
    assert 'x-gateway-dashboard-read-token' in html
    direct = client.get("/dashboard/gateway-test")
    assert direct.status_code == 200
    assert 'id="view-gateway-test"' in direct.text
    monkeypatch.setattr(main, "DASHBOARD_V2_ENABLED", False)
    assert 'href="/dashboard/gateway-test"' in client.get("/dashboard").text


def test_ack_and_view_are_private_and_independent_of_event_database(setup, monkeypatch):
    def unexpected_db_access(*args, **kwargs):
        pytest.fail("A Gateway dashboard request accessed the application database")

    monkeypatch.setattr(main, "get_sqlite_connection", unexpected_db_access)
    payload = json.loads(EXAMPLE.read_text())
    client = TestClient(main.app)
    assert client.get(URL).status_code == 401
    assert client.get(URL, headers=setup["write"]).status_code == 401
    assert post(client, setup["read"], payload).status_code == 401
    first = post(client, setup["write"], payload)
    assert first.json() == {"status": "ok", "report_count": 2, "duplicate": False}
    assert post(client, setup["write"], payload).json()["duplicate"] is True
    result = client.get(URL, headers=setup["read"])
    assert result.headers["cache-control"] == "no-store"
    snapshot = result.json()
    assert snapshot["total_reports"] == 2
    assert {node["device_id"] for node in snapshot["nodes"]} == {"node_01", "node_02"}
    assert snapshot["events"][0]["event_id"] == "event_001"
    assert snapshot["events"][0]["event_time_ms"] == 1794650399500
    assert snapshot["events"][0]["confidence"] == 0.93
    for row in snapshot["reports"]:
        assert not {"gps_time_ms", "latitude", "longitude"} & row.keys()


def test_report_validation_and_node_latest_survive_out_of_order_delivery(setup):
    payload = json.loads(EXAMPLE.read_text())
    client = TestClient(main.app)
    headers = setup["write"]
    assert post(client, headers, {**payload, "batch_id": "wrong"}).status_code == 422
    assert post(client, headers, payload).status_code == 200
    older = payload["reports"][1] | {"timestamp_ms": 1000}
    assert post(client, headers, payload | {"reports": [older]}).status_code == 200
    latest_report = client.get(URL, headers=setup["read"]).json()["nodes"][0]
    assert latest_report["device_id"] == "node_02"
    assert latest_report["timestamp_ms"] == payload["reports"][1]["timestamp_ms"]
    later_report_for_earlier_event = payload["reports"][0] | {
        "timestamp_ms": 1794650400400, "event_time_ms": 1794650300100, "event_id": "older",
    }
    assert post(client, headers, payload | {"reports": [later_report_for_earlier_event]}).status_code == 200
    event_ids = [event["event_id"] for event in client.get(URL, headers=setup["read"]).json()["events"]]
    assert event_ids == ["event_001", "older"]


def test_exporter_redacts_gps_before_transport_and_requires_exact_ack(setup):
    raw = EXAMPLE.read_text()

    def receiver(request):
        batch = json.loads(request.content)
        assert request.headers["idempotency-key"] == hashlib.sha256(raw.encode()).hexdigest()
        assert all(report["latitude"] is None and report["gps_time_ms"] is None for report in batch["reports"])
        return httpx.Response(200, json={"status": "ok", "report_count": 2, "duplicate": False})

    with httpx.Client(transport=httpx.MockTransport(receiver)) as client:
        assert publish(client, DEFAULT_URL, setup["write"]["x-gateway-dashboard-write-token"], raw) == 2
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"status": "ok"}))) as client:
        with pytest.raises(ValueError, match="did not acknowledge"):
            publish(client, DEFAULT_URL, setup["write"]["x-gateway-dashboard-write-token"], raw)
    with pytest.raises(ValueError):
        feed_url("https://sound-backend.onrender.com/events")
