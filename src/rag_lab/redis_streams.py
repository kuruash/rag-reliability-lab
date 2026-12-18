import json
import uuid
from dataclasses import dataclass
from typing import Any

from redis import Redis

from rag_lab.config import Settings, settings


class RedisStreamError(RuntimeError):
    """Raised when a Redis stream operation cannot complete."""


class InvalidOutboxEventError(ValueError):
    """Raised when an outbox event cannot be represented safely on the stream."""


@dataclass(frozen=True, slots=True)
class StreamEvent:
    event_id: uuid.UUID
    job_id: uuid.UUID
    tenant_id: uuid.UUID
    document_id: uuid.UUID
    version: int
    event_type: str
    payload_schema_version: int
    payload: dict[str, Any]
    trace_id: str | None = None


def create_redis_client(config: Settings = settings) -> Redis:
    return Redis.from_url(
        config.redis_url,
        socket_connect_timeout=config.redis_timeout_seconds,
        socket_timeout=config.redis_timeout_seconds,
        decode_responses=True,
    )


def validate_stream_event(event: StreamEvent) -> None:
    if event.version < 1:
        raise InvalidOutboxEventError("event version must be positive")
    if not event.event_type.strip():
        raise InvalidOutboxEventError("event type must not be empty")
    if event.payload_schema_version < 1:
        raise InvalidOutboxEventError("payload schema version must be positive")
    required = {
        "job_id": str(event.job_id),
        "tenant_id": str(event.tenant_id),
        "document_id": str(event.document_id),
        "version": event.version,
        "payload_schema_version": event.payload_schema_version,
    }
    if any(event.payload.get(key) != value for key, value in required.items()):
        raise InvalidOutboxEventError("event payload identity does not match its columns")


class RedisStreamPublisher:
    def __init__(self, client: Redis, config: Settings = settings):
        self._client = client
        self._stream = config.redis_stream

    def publish(self, event: StreamEvent) -> str:
        validate_stream_event(event)
        fields = {
            "event_id": str(event.event_id),
            "job_id": str(event.job_id),
            "tenant_id": str(event.tenant_id),
            "document_id": str(event.document_id),
            "version": str(event.version),
            "event_type": event.event_type,
            "payload_schema_version": str(event.payload_schema_version),
            "payload": json.dumps(event.payload, sort_keys=True, separators=(",", ":")),
        }
        if event.trace_id:
            fields["trace_id"] = event.trace_id
        try:
            message_id = self._client.xadd(self._stream, fields)
        except Exception as exc:
            raise RedisStreamError("Redis stream publication failed") from exc
        if not message_id:
            raise RedisStreamError("Redis returned no stream message ID")
        return str(message_id)


class RedisStreamConsumer:
    """Small Redis Streams consumer-group adapter used by ingestion workers."""

    def __init__(self, client: Redis, config: Settings = settings):
        self._client = client
        self._stream = config.redis_stream
        self._group = config.redis_consumer_group

    def ensure_group(self) -> None:
        try:
            self._client.xgroup_create(self._stream, self._group, id="0-0", mkstream=True)
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise RedisStreamError("Redis consumer group setup failed") from exc

    def read(self, consumer: str, *, count: int, block_ms: int) -> list[tuple[str, dict[str, str]]]:
        try:
            batches = self._client.xreadgroup(
                self._group,
                consumer,
                {self._stream: ">"},
                count=count,
                block=block_ms,
            )
        except Exception as exc:
            raise RedisStreamError("Redis consumer-group read failed") from exc
        return batches[0][1] if batches else []

    def reclaim(
        self, consumer: str, *, min_idle_ms: int, count: int
    ) -> list[tuple[str, dict[str, str]]]:
        try:
            result = self._client.xautoclaim(
                self._stream,
                self._group,
                consumer,
                min_idle_ms,
                start_id="0-0",
                count=count,
            )
        except Exception as exc:
            raise RedisStreamError("Redis pending-message reclaim failed") from exc
        return result[1] if result else []

    def acknowledge(self, message_id: str) -> None:
        try:
            if self._client.xack(self._stream, self._group, message_id) != 1:
                raise RedisStreamError("Redis did not acknowledge the stream message")
        except RedisStreamError:
            raise
        except Exception as exc:
            raise RedisStreamError("Redis stream acknowledgment failed") from exc


def parse_stream_message(message_id: str, fields: dict[str, str]) -> StreamEvent:
    try:
        event = StreamEvent(
            event_id=uuid.UUID(fields["event_id"]),
            job_id=uuid.UUID(fields["job_id"]),
            tenant_id=uuid.UUID(fields["tenant_id"]),
            document_id=uuid.UUID(fields["document_id"]),
            version=int(fields["version"]),
            event_type=fields["event_type"],
            payload_schema_version=int(fields["payload_schema_version"]),
            payload=json.loads(fields["payload"]),
            trace_id=fields.get("trace_id"),
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise InvalidOutboxEventError(f"malformed stream message {message_id}") from exc
    if not isinstance(event.payload, dict):
        raise InvalidOutboxEventError("stream event payload must be an object")
    validate_stream_event(event)
    return event
