import json
from dataclasses import replace
from socket import AF_INET, SOCK_DGRAM, socket

import pytest
from fastapi.testclient import TestClient

from local_gateway.app import create_app
from local_gateway.contracts import GatewayBatch
from local_gateway.firmware_udp import convert_datagram
from local_gateway.store import Store
from test_local_gateway import auth, backend, poll, settings


RAW = {
    "version": 1, "device_id": "node_001", "sequence": 427,
    "latitude": 25.04, "longitude": 121.53, "detected": False,
    "event_id": "node_001-00000006-000001ab", "event_time_ms": 1797222979011,
    "label": "background", "confidence": 1.0, "battery": None,
}


def encoded(**updates):
    return json.dumps(RAW | updates).encode()


def test_raw_timestamp_and_event_normalization():
    report, receipt = convert_datagram(encoded(), "127.0.0.1")
    assert report.model_dump() == {
        "device_id": RAW["device_id"], "timestamp_ms": RAW["event_time_ms"],
        "gps_time_ms": None, "latitude": 25.04, "longitude": 121.53,
        "detected": False, "event_id": None, "event_time_ms": None,
        "label": None, "confidence": None, "battery": None,
    }
    assert json.loads(receipt["raw_json"]) == RAW
    assert receipt["sequence"] == 427
    assert receipt["timestamp_source"] == "event_time_ms_fallback"
    report, receipt = convert_datagram(encoded(detected=True, label="drone", timestamp_ms=1797222980000), "127.0.0.1")
    assert report.timestamp_ms == 1797222980000
    assert report.event_time_ms == RAW["event_time_ms"]
    assert report.event_id == RAW["event_id"]
    assert report.battery is None
    assert receipt["timestamp_source"] == "timestamp_ms"
    assert not convert_datagram(encoded(detected=True), "127.0.0.1")[0].detected


@pytest.mark.parametrize("payload", [
    b"not json", b"[]", b"\xff", encoded(version=True), encoded(sequence=True),
    encoded(timestamp_ms=None, event_time_ms=None), encoded(latitude=None),
    encoded(confidence=1.5), encoded(latitude=91), encoded(battery=101),
    encoded(detected=True, label="drone", event_id=None),
    encoded(detected=True, label="drone", event_time_ms=None, timestamp_ms=1),
])
def test_invalid_firmware(payload):
    with pytest.raises(ValueError):
        convert_datagram(payload, "127.0.0.1")


def test_udp_http_batch_ack_and_recovery(settings, backend, auth):
    with socket(AF_INET, SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    local = replace(settings, udp_port=port, backend_url=backend["url"], batch_interval=0.25,
                    retry_base=0.1, retry_max=0.1)
    backend["response"] = 503
    with TestClient(create_app(local)) as client, socket(AF_INET, SOCK_DGRAM) as sender:
        for payload in (encoded(), encoded(), b"bad-json", encoded(device_id="node_002", sequence=1,
                        detected=True, label="drone", event_id="node_002-event")):
            sender.sendto(payload, ("127.0.0.1", port))
        # Existing mobile HTTP path uses the same queue and still accepts its original contract.
        response = client.post("/v1/reports", headers=auth, json={
            "device_id": "node_03", "timestamp_ms": RAW["event_time_ms"],
            "detected": False, "battery": 85,
        })
        assert response.status_code == 201
        stats = poll(lambda: client.get("/stats", headers=auth).json(),
                     lambda s: s["received_reports"] == 3 and s["errors"] >= 1 and s["firmware_udp"]["invalid_datagrams"] == 1)
        assert stats["duplicate_reports"] == 1
        assert stats["firmware_udp"]["datagrams"] == 3
        assert stats["pending_reports"] == 3
    # Restart with the same database, verify durable receipts and resend the existing batch.
    backend["response"] = 200
    with TestClient(create_app(local)) as client:
        stats = poll(lambda: client.get("/stats", headers=auth).json(),
                     lambda s: s["pending_reports"] == 0 and s["delivered_batches"] >= 1)
        assert stats["distinct_nodes"] == 3 and stats["firmware_udp"]["distinct_nodes"] == 2
        assert stats["retries"] >= 1
        assert stats["last_upload"]["reason"] == "mock_backend_ack"
    store = Store(local.db_path)
    with store.connect() as db:
        row = db.execute("SELECT raw_json, datagrams FROM firmware_receipts WHERE device_id='node_001'").fetchone()
        assert json.loads(row["raw_json"]) == RAW and row["datagrams"] == 2
    batches = [GatewayBatch.model_validate_json(body) for body in backend["received"]]
    assert any(report.battery is None for batch in batches for report in batch.reports)
