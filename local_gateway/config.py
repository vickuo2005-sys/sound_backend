import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import TypeAdapter

from .contracts import CLOUD_BATCH_PATH, CLOUD_WS_PATH, Identifier

MOCK_URL = "http://127.0.0.1:8766/api/test-gateway"
RENDER_TEST_URL = "https://sound-backend-staging.onrender.com/api/test-gateway"
CLOUD_HOSTS = {"sound-backend.onrender.com", "sound-backend-staging.onrender.com"}
GATEWAY_URL = "http://127.0.0.1:8765/v1/reports"
RELAY_URL = "http://127.0.0.1:8767/relay"


def env_token(name: str) -> str:
    value = os.environ.get(name, "")
    if not value or any(not 33 <= ord(char) <= 126 for char in value):
        raise ValueError(f"{name} must contain a nonempty printable ASCII token without spaces")
    return value


def env_seconds(name: str, default: float, *, minimum: float = 0.001) -> float:
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        raise ValueError(f"{name} must be a number of seconds") from None
    if not math.isfinite(value) or not minimum <= value <= 3600:
        raise ValueError(f"{name} must be between {minimum} and 3600 seconds")
    return value


def loopback_url(value: str, path: str) -> str:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError(f"Expected an HTTP loopback URL for {path}") from None
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "::1"}
        or parsed.path != path
        or parsed.username is not None
        or "?" in value
        or "#" in value
        or port is None
    ):
        raise ValueError(f"Expected an HTTP loopback URL with an explicit port for {path}")
    return value


@dataclass(frozen=True)
class Settings:
    gateway_id: str
    db_path: Path
    receive_token: str = field(repr=False)
    upload_token: str = field(repr=False)
    backend_mode: str = "mock"
    backend_url: str = MOCK_URL
    batch_interval: float = 1.0
    http_timeout: float = 5.0
    retry_base: float = 1.0
    retry_max: float = 60.0
    event_coalesce_ms: int | None = None
    udp_host: str = "127.0.0.1"
    udp_port: int | None = None
    cloud_transport: str = "http"
    wss_fallback: bool = True

    def __post_init__(self):
        if self.udp_port is not None and not 1 <= self.udp_port <= 65535:
            raise ValueError("GATEWAY_UDP_PORT must be between 1 and 65535")
        if self.backend_mode == "mock":
            loopback_url(self.backend_url, "/api/test-gateway")
        elif self.backend_mode == "render-test":
            if self.backend_url != RENDER_TEST_URL:
                raise ValueError("render-test requires the staging HTTPS /api/test-gateway URL")
        elif self.backend_mode == "render-ingest":
            allowed = {f"https://{host}{CLOUD_BATCH_PATH}" for host in CLOUD_HOSTS}
            if self.backend_url not in allowed:
                loopback_url(self.backend_url, CLOUD_BATCH_PATH)
        else:
            raise ValueError("GATEWAY_BACKEND_MODE must be mock, render-test or render-ingest")
        if self.cloud_transport not in {"http", "wss"}:
            raise ValueError("GATEWAY_CLOUD_TRANSPORT must be http or wss")
        if self.cloud_transport == "wss" and self.backend_mode != "render-ingest":
            raise ValueError("WSS requires render-ingest mode")
        if self.retry_base > self.retry_max:
            raise ValueError("GATEWAY_RETRY_BASE_SECONDS must be at most GATEWAY_RETRY_MAX_SECONDS")
        if str(self.db_path) == ":memory:":
            raise ValueError("GATEWAY_DB_PATH must reference a persistent SQLite file")

    @property
    def websocket_url(self) -> str:
        parsed = urlsplit(self.backend_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        return f"{scheme}://{parsed.netloc}{CLOUD_WS_PATH}"

    @classmethod
    def from_env(cls):
        mode = os.environ.get("GATEWAY_BACKEND_MODE", "mock")
        default_url = {"mock": MOCK_URL, "render-test": RENDER_TEST_URL}.get(mode, "")
        if mode == "render-ingest" and not os.environ.get("GATEWAY_BACKEND_URL"):
            raise ValueError("GATEWAY_BACKEND_URL is required for render-ingest")

        try:
            gateway_id = TypeAdapter(Identifier).validate_python(
                os.environ.get("GATEWAY_ID", "gateway-01")
            )
        except ValueError:
            raise ValueError("GATEWAY_ID must be a nonblank string of at most 160 characters") from None

        coalesce = os.getenv("GATEWAY_EVENT_COALESCE_MS", "50" if mode == "render-ingest" else "")
        if coalesce.lower() == "off":
            coalesce = ""
        if coalesce and (not coalesce.isascii() or not coalesce.isdecimal() or int(coalesce) > 1000):
            raise ValueError("GATEWAY_EVENT_COALESCE_MS must be off or an integer from 0 to 1000")
        fallback = os.getenv("GATEWAY_WSS_HTTP_FALLBACK", "true").lower()
        if fallback not in {"true", "false"}:
            raise ValueError("GATEWAY_WSS_HTTP_FALLBACK must be true or false")
        return cls(
            cloud_transport=os.getenv("GATEWAY_CLOUD_TRANSPORT", "http").lower(),
            wss_fallback=fallback == "true",
            gateway_id=gateway_id,
            udp_host=os.getenv("GATEWAY_UDP_HOST", "127.0.0.1"),
            udp_port=int(os.environ["GATEWAY_UDP_PORT"]) if os.getenv("GATEWAY_UDP_PORT") else None,
            db_path=Path(os.environ.get("GATEWAY_DB_PATH", f".local-runtime/gateway-{mode}.db")),
            receive_token=env_token("GATEWAY_RECEIVE_TOKEN"),
            upload_token=env_token("GATEWAY_UPLOAD_TOKEN"),
            backend_mode=mode,
            event_coalesce_ms=int(coalesce) if coalesce else None,
            backend_url=os.environ.get("GATEWAY_BACKEND_URL", default_url),
            batch_interval=env_seconds("GATEWAY_BATCH_INTERVAL_SECONDS", 1.0),
            http_timeout=env_seconds("GATEWAY_HTTP_TIMEOUT_SECONDS", 5.0),
            retry_base=env_seconds("GATEWAY_RETRY_BASE_SECONDS", 1.0),
            retry_max=env_seconds("GATEWAY_RETRY_MAX_SECONDS", 60.0),
        )
