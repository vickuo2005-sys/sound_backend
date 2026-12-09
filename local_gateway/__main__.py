import argparse

import httpx
import uvicorn

from .app import create_app
from .simulators import create_mock, create_relay, send_simulated_nodes

SERVICES = {
    "gateway": (create_app, 8765),
    "mock": (create_mock, 8766),
    "relay": (create_relay, 8767),
}


def main():
    parser = argparse.ArgumentParser(prog="python -m local_gateway")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, (_, port) in SERVICES.items():
        service = commands.add_parser(name)
        service.add_argument("--host", default="127.0.0.1")
        service.add_argument("--port", default=port, type=int)
    commands.add_parser("nodes", help="send node_01 and node_02 to the BR")
    commands.add_parser("smoke", help="run the entire test flow with a temporary Mock Backend")
    args = parser.parse_args()
    try:
        if args.command == "smoke":
            from .smoke import run_smoke

            run_smoke()
        elif args.command == "nodes":
            for report in send_simulated_nodes():
                print(f"{report.device_id}: accepted")
        else:
            factory, _ = SERVICES[args.command]
            uvicorn.run(factory(), host=args.host, port=args.port)
    except (ValueError, RuntimeError, httpx.HTTPError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
