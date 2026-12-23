"""Send a diagnostic single-node UDP JSON packet. Use Mock mode for local tests."""
import argparse
import json
import socket
import time
from pathlib import Path
from uuid import uuid4


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7892)
    parser.add_argument("--file", type=Path, help="Replay a hardware capture exactly")
    parser.add_argument("--node", default="demo-udp-test-01")
    parser.add_argument("--repeat", type=int, choices=range(1, 4), default=1)
    args = parser.parse_args()
    if args.file:
        data = args.file.read_bytes()
    else:
        timestamp = time.time_ns() // 1_000_000
        report = {
            "version": 1, "device_id": args.node, "sequence": 1,
            "latitude": None, "longitude": None, "detected": False,
            "event_id": f"{args.node}-{uuid4().hex}", "event_time_ms": timestamp,
            "label": "background", "confidence": 1.0, "battery": None,
        }
        data = json.dumps(report).encode()
    with socket.socket(socket.AF_INET6 if ":" in args.host else socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _ in range(args.repeat):
            sock.sendto(data, (args.host, args.port))
    print(f"Sent {args.repeat} UDP datagram(s) to {args.host}:{args.port}. Check Gateway statistics for persistence and ACK.")


if __name__ == "__main__":
    main()
