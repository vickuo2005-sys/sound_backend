import asyncio
import json
import logging
import sqlite3
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .contracts import Identifier, Label, NodeReport, TimestampMs, batch_digest
from .store import Store

logger = logging.getLogger("uvicorn.error.firmware_udp")


class FirmwareFormatError(ValueError):
    pass


class FirmwareReport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    version: Literal[1]
    device_id: Identifier
    sequence: Annotated[int, Field(ge=0, le=2**63-1)]
    timestamp_ms: TimestampMs | None = None
    event_time_ms: TimestampMs | None = None
    gps_time_ms: TimestampMs | None = None
    latitude: Annotated[float, Field(ge=-90, le=90)] | None = None
    longitude: Annotated[float, Field(ge=-180, le=180)] | None = None
    detected: bool
    event_id: Identifier | None = None
    label: Label | None = None
    confidence: Annotated[float, Field(ge=0, le=1)] | None = None
    battery: Annotated[int, Field(ge=0, le=100)] | None = None


def convert_datagram(data: bytes, address: str) -> tuple[NodeReport, dict]:
    raw = json.loads(data.decode("utf-8"))
    if not isinstance(raw, dict) or type(raw.get("version")) is not int:
        raise FirmwareFormatError("invalid_firmware_version_or_non_object")
    firmware = FirmwareReport.model_validate(raw)
    timestamp = firmware.timestamp_ms
    timestamp_source = "timestamp_ms"
    if timestamp is None:
        timestamp = firmware.event_time_ms
        timestamp_source = "event_time_ms_fallback"
    if timestamp is None:
        raise FirmwareFormatError("missing_timestamp_ms_and_event_time_ms")
    detected = firmware.detected and (firmware.label or "").strip().lower() != "background"
    report = NodeReport(
        device_id=firmware.device_id,
        timestamp_ms=timestamp,
        gps_time_ms=firmware.gps_time_ms,
        latitude=firmware.latitude,
        longitude=firmware.longitude,
        detected=detected,
        event_id=firmware.event_id if detected else None,
        event_time_ms=firmware.event_time_ms if detected else None,
        label=firmware.label if detected else None,
        confidence=firmware.confidence if detected else None,
        battery=firmware.battery,
    )
    raw_json = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    receipt = {
        "digest": batch_digest(raw_json),
        "sequence": firmware.sequence,
        "raw_json": raw_json,
        "timestamp_source": timestamp_source,
        "source_address": address,
    }
    return report, receipt


class FirmwareReceiver(asyncio.DatagramProtocol):
    def __init__(self, store: Store, incoming: asyncio.Event):
        self.store = store
        self.incoming = incoming
        self.queue = asyncio.Queue(maxsize=1024)
        self.invalid = 0
        self.dropped = 0
        self.storage_errors = 0
        self.last_error = None

    def datagram_received(self, data, addr):
        try:
            self.queue.put_nowait((data, addr[0]))
        except asyncio.QueueFull:
            self.dropped += 1
            self.last_error = "queue_full"
            logger.warning("UDP queue full; dropped datagram from %s", addr[0])

    def error_received(self, exc):
        self.last_error = type(exc).__name__
        logger.warning("UDP socket error: %s", self.last_error)

    async def run(self):
        while True:
            data, address = await self.queue.get()
            try:
                report, receipt = convert_datagram(data, address)
                await asyncio.to_thread(self.store.receive, report, firmware=receipt)
                self.incoming.set()
            except (ValueError, RecursionError) as exc:
                self.invalid += 1
                if isinstance(exc, ValidationError):
                    self.last_error = "validation:" + ",".join(
                        ".".join(map(str, error["loc"])) + ":" + error["type"] for error in exc.errors()
                    )
                elif isinstance(exc, FirmwareFormatError):
                    self.last_error = str(exc)
                else:
                    self.last_error = type(exc).__name__
                logger.warning("Invalid firmware UDP from %s (%s)", address, self.last_error)
            except sqlite3.Error:
                self.storage_errors += 1
                self.last_error = "sqlite_error"
                logger.warning("Firmware UDP persistence failed from %s", address)
            finally:
                self.queue.task_done()

    def stats(self):
        return {
            "invalid_datagrams": self.invalid,
            "dropped_datagrams": self.dropped,
            "storage_errors": self.storage_errors,
            "queued_datagrams": self.queue.qsize(),
            "last_error": self.last_error,
        }
