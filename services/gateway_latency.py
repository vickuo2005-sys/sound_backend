
"""Opt-in, process-local Gateway timings. Never collect SQL text or secrets."""

import os
from collections import OrderedDict
from threading import Lock
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic
from uuid import uuid4

BOOT = uuid4().hex
_commits = OrderedDict()
_commit_lock = Lock()
active_profile = ContextVar("gateway_latency_profile", default=None)


def enabled():
    return os.getenv("GATEWAY_LATENCY_DIAGNOSTICS", "").lower() == "true"


def note_commit(receipt):
    with _commit_lock:
        _commits[receipt] = monotonic()
        if len(_commits) > 4096:
            _commits.popitem(last=False)


def committed_at(receipt):
    with _commit_lock:
        return _commits.get(receipt)


@contextmanager
def measure(metrics):
    token = active_profile.set(metrics)
    try:
        yield
    finally:
        active_profile.reset(token)


def mark(name, value):
    metrics = active_profile.get()
    if metrics is not None:
        metrics[name] = value


class TimedCursor:
    def __init__(self, cursor, metrics):
        self.cursor = cursor
        self.metrics = metrics

    def __getattr__(self, key):
        return getattr(self.cursor, key)

    def __iter__(self):
        return iter(self.cursor)

    def __enter__(self):
        self.cursor.__enter__()
        return self

    def __exit__(self, *args):
        return self.cursor.__exit__(*args)

    def execute(self, *args, **kwargs):
        started = monotonic()
        try:
            return self.cursor.execute(*args, **kwargs)
        finally:
            self.metrics["sql_calls"] = self.metrics.get("sql_calls", 0) + 1
            self.metrics["sql_io_ms"] = self.metrics.get("sql_io_ms", 0) + (monotonic() - started) * 1000


def instrument(cursor):
    metrics = active_profile.get()
    return TimedCursor(cursor, metrics) if metrics is not None else cursor
