"""Run the Dart BR against temporary Windows Gateway and Mock Backend processes."""

import os
import secrets
import shutil
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from .smoke import free_ports, stop_process, wait_for_json


def main() -> int:
    flutter = shutil.which("flutter")
    if not flutter:
        raise RuntimeError("Flutter must be available on PATH")
    project = Path(__file__).resolve().parents[1] / "android_br_simulator"
    gateway_port, mock_port, _ = free_ports()
    origin = f"http://127.0.0.1:{gateway_port}"
    mock_origin = f"http://127.0.0.1:{mock_port}"

    with ExitStack() as stack:
        runtime = Path(stack.enter_context(TemporaryDirectory(prefix="gateway-android-")))
        env = {key: value for key, value in os.environ.items() if not key.startswith("GATEWAY_")}
        env.update(
            GATEWAY_ANDROID_SMOKE_URL=origin,
            GATEWAY_BACKEND_MODE="mock",
            GATEWAY_BACKEND_URL=f"{mock_origin}/api/test-gateway",
            GATEWAY_DB_PATH=str(runtime / "gateway.db"),
            GATEWAY_BATCH_INTERVAL_SECONDS="2",
            GATEWAY_RECEIVE_TOKEN=secrets.token_urlsafe(),
            GATEWAY_UPLOAD_TOKEN=secrets.token_urlsafe(),
        )
        processes = {}
        for service, port in (("mock", mock_port), ("gateway", gateway_port)):
            process = subprocess.Popen(
                [sys.executable, "-m", "local_gateway", service, "--port", str(port)], env=env
            )
            stack.callback(stop_process, process)
            processes[service] = process

        with httpx.Client(timeout=1, trust_env=False) as client:
            for url in (mock_origin, origin):
                wait_for_json(
                    client, url + "/health", lambda body: body["status"] == "ok", processes=processes
                )
        return subprocess.run(
            [flutter, "test", "--no-pub", "--reporter", "expanded", "test/windows_gateway_test.dart"],
            cwd=project, env=env, timeout=120, check=False,
        ).returncode


if __name__ == "__main__":
    sys.exit(main())
