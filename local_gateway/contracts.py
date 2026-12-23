import hashlib
from time import time_ns
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

SCHEMA_VERSION = "gateway.telemetry.batch.v1"
CLOUD_BATCH_PATH = "/api/gateway/v1/batches"
CLOUD_WS_PATH = "/api/gateway/v1/ws"
CLOUD_ACK_MESSAGE = "gateway batch persisted"
MAX_REPORTS = 64
MAX_NODES = 32
MAX_TIMESTAMP_MS = 253_402_300_799_999
TimestampMs = Annotated[int, Field(strict=True, ge=0, le=MAX_TIMESTAMP_MS)]


def nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value


Identifier = Annotated[str, Field(strict=True, min_length=1, max_length=160), AfterValidator(nonblank)]
Label = Annotated[str, Field(strict=True, min_length=1, max_length=80), AfterValidator(nonblank)]


def batch_digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def utc_ms() -> int:
    return time_ns() // 1_000_000


class NodeReport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    device_id: Identifier
    timestamp_ms: TimestampMs
    gps_time_ms: TimestampMs | None = None
    latitude: Annotated[float, Field(ge=-90, le=90)] | None = None
    longitude: Annotated[float, Field(ge=-180, le=180)] | None = None
    detected: bool
    event_id: Identifier | None = None
    event_time_ms: TimestampMs | None = None
    label: Label | None = None
    confidence: Annotated[float, Field(ge=0, le=1)] | None = None
    battery: Annotated[int, Field(ge=0, le=100)] | None

    @model_validator(mode="after")
    def validate_groups(self):
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("latitude and longitude must be supplied together")
        required_event_fields = (self.event_id, self.event_time_ms, self.label)
        if self.detected and None in required_event_fields:
            raise ValueError("detected reports require event_id, event_time_ms and label")
        if not self.detected and any(
            value is not None for value in (*required_event_fields, self.confidence)
        ):
            raise ValueError("periodic reports require null event fields")
        return self


class GatewayBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal["gateway.telemetry.batch.v1"]
    gateway_id: Identifier
    reports: Annotated[list[NodeReport], Field(min_length=1, max_length=MAX_REPORTS)]

    @model_validator(mode="after")
    def validate_node_limit(self):
        if len({report.device_id for report in self.reports}) > MAX_NODES:
            raise ValueError("a batch can contain at most 32 distinct nodes")
        return self
