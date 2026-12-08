"""Mirror delivered Local Gateway batches to the opt-in dashboard test feed."""

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from time import sleep

import httpx

from .config import env_token, loopback_url

FEED_PATH = "/api/gateway-dashboard/reports"
DEFAULT_URL = f"http://127.0.0.1:8770{FEED_PATH}"
CLOUD_URL = f"https://sound-backend.onrender.com{FEED_PATH}"
HISTORY_BATCHES = 32
POLL_SECONDS = 2


def feed_url(value: str) -> str:
    if value == CLOUD_URL:
        return value
    return loopback_url(value, FEED_PATH)


def read_batches(connection: sqlite3.Connection, after: int | None):
    if after is None:
        rows = connection.execute(
            "SELECT id, body FROM outbox WHERE state = 'delivered' ORDER BY id DESC LIMIT ?",
            (HISTORY_BATCHES,),
        ).fetchall()
        return reversed(rows)
    return connection.execute(
        "SELECT id, body FROM outbox WHERE state = 'delivered' AND id > ? ORDER BY id LIMIT ?",
        (after, HISTORY_BATCHES),
    ).fetchall()


def publish(client: httpx.Client, url: str, token: str, body: str) -> int:
    batch = json.loads(body)
    for report in batch["reports"]:
        for field in ("gps_time_ms", "latitude", "longitude"):
            report[field] = None
    count = len(batch["reports"])
    response = client.post(
        url,
        json=batch,
        headers={
            "x-gateway-dashboard-write-token": token,
            "idempotency-key": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        },
    )
    response.raise_for_status()
    ack = response.json()
    if (
        not isinstance(ack, dict) or ack.get("status") != "ok"
        or type(ack.get("report_count")) is not int or ack["report_count"] != count
        or type(ack.get("duplicate")) is not bool
    ):
        raise ValueError("Dashboard did not acknowledge the batch")
    return count


def run(path: Path, url: str, token: str, *, follow: bool) -> None:
    source = path.resolve().as_uri() + "?mode=ro"
    with (
        closing(sqlite3.connect(source, uri=True)) as connection,
        httpx.Client(timeout=8, trust_env=False, follow_redirects=False) as client,
    ):
        after = None
        delay = 1
        published = 0
        while True:
            try:
                for outbox_id, body in read_batches(connection, after):
                    published += publish(client, url, token, body)
                    after = outbox_id
                    delay = 1
            except (httpx.RequestError, httpx.HTTPStatusError) as error:
                code = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
                transient = code is None or code in (408, 425, 429) or 500 <= code < 600
                if not follow or not transient:
                    raise RuntimeError(
                        "Dashboard feed request failed" if code is None else f"Dashboard feed returned HTTP {code}"
                    ) from None
                print(f"Dashboard feed temporarily unavailable. Retrying in {delay} s.", flush=True)
                sleep(delay)
                delay = min(delay * 2, 30)
                continue
            if not follow:
                print(f"Published {published} Gateway reports to the dashboard test feed.")
                return
            sleep(POLL_SECONDS)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="Existing Local Gateway SQLite file")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--follow", action="store_true", help="Continue mirroring new delivered batches")
    args = parser.parse_args()
    try:
        run(args.db, feed_url(args.url), env_token("GATEWAY_DASHBOARD_WRITE_TOKEN"), follow=args.follow)
    except (RuntimeError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
