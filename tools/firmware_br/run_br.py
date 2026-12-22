"""Start the existing Gateway service with a local Windows stop file."""
import argparse
import asyncio
import msvcrt
import logging
import os
from pathlib import Path

import uvicorn

from local_gateway.app import create_app
from local_gateway.simulators import create_mock


async def watch_stop(server, stop):
    while not stop.exists():
        await asyncio.sleep(0.25)
    server.should_exit = True


async def serve(args):
    mock = None
    mock_task = None
    if args.mode == "mock":
        mock = uvicorn.Server(uvicorn.Config(create_mock(), host="127.0.0.1", port=8766))
        mock_task = asyncio.create_task(mock.serve())
        while not mock.started and not mock_task.done():
            await asyncio.sleep(0.05)
        if not mock.started:
            raise RuntimeError("Mock Backend could not bind loopback port 8766")
    server = uvicorn.Server(uvicorn.Config(create_app(), host=args.host, port=args.port))
    log_handler = logging.FileHandler(args.runtime / "gateway.log", encoding="utf-8")
    log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.getLogger("uvicorn.error").addHandler(log_handler)
    watcher = asyncio.create_task(watch_stop(server, args.runtime / "stop.request"))
    try:
        await server.serve()
        if not server.started:
            raise RuntimeError("Gateway failed to start")
    finally:
        watcher.cancel()
        logging.getLogger("uvicorn.error").removeHandler(log_handler)
        log_handler.close()
        await asyncio.gather(watcher, return_exceptions=True)
        if mock is not None:
            mock.should_exit = True
            await mock_task


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--mode", choices=("production", "mock"), required=True)
    args = parser.parse_args()
    args.runtime.mkdir(parents=True, exist_ok=True)
    with (args.runtime / "instance.lock").open("a+b") as lock:
        lock.seek(0)
        if not lock.read(1):
            lock.write(b"1")
            lock.flush()
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            parser.exit(1, "Gateway is already running for this mode.\n")
        pid = args.runtime / "running.pid"
        stop = args.runtime / "stop.request"
        stop.unlink(missing_ok=True)
        pid.write_text(str(os.getpid()))
        try:
            asyncio.run(serve(args))
        finally:
            pid.unlink(missing_ok=True)
            stop.unlink(missing_ok=True)
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


if __name__ == "__main__":
    main()
