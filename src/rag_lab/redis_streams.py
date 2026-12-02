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
        try:
            message_id = self._client.xadd(self._stream, fields)
        except Exception as exc:
            raise RedisStreamError("Redis stream publication failed") from exc
        if not message_id:
            raise RedisStreamError("Redis returned no stream message ID")
        return str(message_id)
