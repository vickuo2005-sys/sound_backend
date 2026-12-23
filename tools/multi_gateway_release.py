
"""Apply the reviewed Gateway migration or run a read-only release smoke check."""

import argparse
import os
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import psycopg2
from psycopg2.extensions import parse_dsn

MIGRATION = Path(__file__).resolve().parents[1] / "migrations/v7_0_multi_gateway_ingestion.sql"
LEGACY_SCHEMA = ("events", "device_status", "event_groups", "event_group_observations",
                 "localization_results", "target_tracks", "target_track_points")


def migrate(expected_host, expected_database):
    dsn = os.environ.get("GATEWAY_MIGRATION_DATABASE_URL", "")
    if not dsn:
        raise RuntimeError("GATEWAY_MIGRATION_DATABASE_URL is required")
    try:
        target = parse_dsn(dsn)
        if target.get("host") != expected_host or target.get("dbname") != expected_database:
            raise RuntimeError("Migration target does not match the explicitly selected host and database")
        with closing(psycopg2.connect(dsn, connect_timeout=10)) as db, db, db.cursor() as cursor:
            cursor.execute("SELECT current_database()")
            if cursor.fetchone()[0] != expected_database:
                raise RuntimeError("Connected database does not match the selected name")
            cursor.execute("SELECT to_regclass(name) IS NOT NULL FROM unnest(%s::text[]) AS name",
                           (list(LEGACY_SCHEMA),))
            if not all(row[0] for row in cursor.fetchall()):
                raise RuntimeError("The existing backend schema must be installed first")
            cursor.execute(MIGRATION.read_text(encoding="utf-8"))
    except psycopg2.Error as error:
        raise RuntimeError(f"Migration database error ({type(error).__name__})") from None
    print("Gateway cloud migration applied")


def smoke(origin, expect_enabled):
    url = urlsplit(origin)
    if (url.hostname is None or url.username is not None or url.query or url.fragment or url.path not in ("", "/")
        or not (url.scheme == "https" or url.scheme == "http" and url.hostname in ("127.0.0.1", "::1"))):
        raise RuntimeError("Use an HTTPS origin or an HTTP loopback origin")
    with httpx.Client(base_url=origin, timeout=10, trust_env=False, follow_redirects=False) as client:
        for route in ("/health", "/dashboard", "/device-status", "/event-groups?limit=1", "/tracks?limit=1"):
            result = client.get(route)
            if result.status_code != 200:
                raise RuntimeError(f"{route} returned HTTP {result.status_code}")
        response = client.get("/api/gateway/v1/status")
        if expect_enabled and (response.status_code != 200 or not isinstance(response.json().get("gateways"), list)):
            raise RuntimeError("Gateway status is unavailable")
        if not expect_enabled and response.status_code != 404:
            raise RuntimeError("Gateway status must return 404 while disabled")
    print("Read-only release smoke passed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    apply = actions.add_parser("migrate")
    apply.add_argument("--expect-host", required=True)
    apply.add_argument("--expect-database", required=True)
    check = actions.add_parser("smoke")
    check.add_argument("origin")
    check.add_argument("--expect-enabled", action="store_true")
    options = parser.parse_args()
    try:
        if options.action == "migrate":
            migrate(options.expect_host, options.expect_database)
        else:
            smoke(options.origin, options.expect_enabled)
    except (RuntimeError, httpx.HTTPError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
