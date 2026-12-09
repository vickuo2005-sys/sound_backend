import json
import os
import secrets
import socket
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

import httpx


def free_ports() -> list[int]:
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(3)]
        for listener in sockets:
            listener.bind(("127.0.0.1", 0))
        return [listener.getsockname()[1] for listener in sockets]


def stop_process(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def wait_for_json(client: httpx.Client, url: str, ready, *, processes, headers=None) -> dict:
    deadline = monotonic() + 20
    while monotonic() < deadline:
        for name, process in processes.items():
            if process.poll() is not None:
                raise RuntimeError(f"{name} exited with code {process.returncode}")
        try:
            response = client.get(url, headers=headers)
            if response.status_code == 200 and ready(response.json()):
                return response.json()
        except httpx.RequestError:
            pass
        sleep(0.05)
    raise RuntimeError(f"Timed out waiting for {url}")


def run_smoke() -> None:
    with ExitStack() as stack:
        runtime = Path(stack.enter_context(TemporaryDirectory(prefix="local-gateway-")))
        gateway_port, mock_port, relay_port = free_ports()
        gateway = f"http://127.0.0.1:{gateway_port}"
        mock = f"http://127.0.0.1:{mock_port}"
        relay = f"http://127.0.0.1:{relay_port}"
        # Ignore inherited Gateway configuration. This run always uses an isolated Mock Backend.
        env = {key: value for key, value in os.environ.items() if not key.startswith("GATEWAY_")}
        env.update({
            "GATEWAY_BACKEND_MODE": "mock",
            "GATEWAY_BACKEND_URL": f"{mock}/api/test-gateway",
            "GATEWAY_DB_PATH": str(runtime / "gateway.db"),
            "GATEWAY_RECEIVE_TOKEN": secrets.token_urlsafe(),
            "GATEWAY_UPLOAD_TOKEN": secrets.token_urlsafe(),
            "GATEWAY_RELAY_TARGET": f"{gateway}/v1/reports",
            "GATEWAY_RELAY_URL": f"{relay}/relay",
        })
        processes = {}
        for command, port in (("mock", mock_port), ("gateway", gateway_port), ("relay", relay_port)):
            process = subprocess.Popen(
                [sys.executable, "-m", "local_gateway", command, "--port", str(port)],
                env=env, stdout=sys.stderr,
            )
            stack.callback(stop_process, process)
            processes[command] = process

        client = stack.enter_context(httpx.Client(timeout=1, trust_env=False))
        for url in (mock, gateway, relay):
            wait_for_json(client, url + "/health", lambda body: body["status"] == "ok", processes=processes)
        sent = subprocess.run(
            [sys.executable, "-m", "local_gateway", "nodes"],
            env=env, stdout=sys.stderr, check=False, timeout=20,
        )
        if sent.returncode:
            raise RuntimeError(f"Node Simulator exited with code {sent.returncode}")

        headers = {"x-gateway-token": env["GATEWAY_RECEIVE_TOKEN"]}
        stats = wait_for_json(
            client, gateway + "/stats", lambda body: body["delivered_batches"] >= 1,
            processes=processes, headers=headers,
        )
        response = client.get(gateway + "/debug/last-batch", headers=headers)
        response.raise_for_status()
        batch = response.json()
        reports = batch["reports"]
        if (
            stats["received_reports"] != 2
            or stats["distinct_nodes"] != 2
            or stats["pending_reports"] != 0
            or stats["delivered_batches"] != 1
            or stats["last_upload"]["reason"] != "mock_backend_ack"
            or [(report["device_id"], report["detected"]) for report in reports]
            != [("node_01", True), ("node_02", False)]
        ):
            raise RuntimeError("The smoke test did not yield one acknowledged batch of two reports")
        print("Mock Backend ACK verified: 2 reports, 2 nodes, 1 batch.", file=sys.stderr)
        print(json.dumps(batch, indent=2, ensure_ascii=False))
