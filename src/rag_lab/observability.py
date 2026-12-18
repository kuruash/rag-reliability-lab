"""Small, dependency-free observability primitives for local operation.

The module deliberately keeps labels bounded and redacts untrusted values. It
can be replaced by an OpenTelemetry exporter later without changing business
logic or public authorization boundaries.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_context: ContextVar[dict[str, str] | None] = ContextVar("rag_observability_context", default=None)
_metrics_lock = threading.Lock()
_counters: defaultdict[tuple[str, tuple[tuple[str, str], ...]], int] = defaultdict(int)
_histograms: defaultdict[tuple[str, tuple[tuple[str, str], ...]], list[float]] = defaultdict(list)
_gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_SENSITIVE = re.compile(r"(?i)(api[_ -]?key|password|secret|token|authorization|cookie)")
_URI_CREDENTIALS = re.compile(r"(?P<prefix>://)(?P<credentials>[^/@\s]+)@")
_ALLOWED_LABELS = frozenset({"operation", "outcome", "status", "failure_category"})
_CORRELATION_FIELDS = frozenset(
    {"request_id", "trace_id", "job_id", "document_id", "document_version", "event_id"}
)
_LOG_RECORD_FIELDS = frozenset(logging.LogRecord(None, 0, "", 0, "", (), None).__dict__)


def new_trace_id() -> str:
    """Return a non-secret identifier suitable for logs and message tracing."""

    return uuid.uuid4().hex


def current_context() -> dict[str, str]:
    return dict(_context.get() or {})


@contextmanager
def observability_context(**fields: str | None) -> Iterator[None]:
    merged = current_context()
    for key, value in fields.items():
        if value is not None and key in _CORRELATION_FIELDS:
            merged[key] = str(value)
    token = _context.set(merged)
    try:
        yield
    finally:
        _context.reset(token)


def _labels(labels: dict[str, str]) -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted((key, str(value)) for key, value in labels.items() if key in _ALLOWED_LABELS)
    )


def increment(metric: str, amount: int = 1, **labels: str) -> None:
    with _metrics_lock:
        _counters[(metric, _labels(labels))] += amount


def observe(metric: str, value: float, **labels: str) -> None:
    with _metrics_lock:
        values = _histograms[(metric, _labels(labels))]
        values.append(float(value))
        if len(values) > 1000:
            del values[:-1000]


def set_gauge(metric: str, value: float, **labels: str) -> None:
    with _metrics_lock:
        _gauges[(metric, _labels(labels))] = float(value)


def metrics_snapshot() -> dict[str, Any]:
    with _metrics_lock:
        counters = [
            {"name": name, "labels": dict(labels), "value": value}
            for (name, labels), value in sorted(_counters.items())
        ]
        histograms = [
            {
                "name": name,
                "labels": dict(labels),
                "count": len(values),
                "sum": sum(values),
                "minimum": min(values),
                "maximum": max(values),
            }
            for (name, labels), values in sorted(_histograms.items())
            if values
        ]
        gauges = [
            {"name": name, "labels": dict(labels), "value": value}
            for (name, labels), value in sorted(_gauges.items())
        ]
    return {"counters": counters, "gauges": gauges, "histograms": histograms}


def reset_metrics() -> None:
    with _metrics_lock:
        _counters.clear()
        _gauges.clear()
        _histograms.clear()


def _safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): "<redacted>" if _SENSITIVE.search(str(key)) else _safe(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, str):
            redacted = re.sub(
                r"(?i)(api[_ -]?key|password|secret|token)\s*[=:]\s*\S+",
                r"\1=<redacted>",
                value,
            )
            return _URI_CREDENTIALS.sub(r"\g<prefix><redacted>@", redacted)[:300]
        return value
    return str(value)[:300]


class JsonFormatter(logging.Formatter):
    """Emit JSON records with correlation fields and safe application fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": _safe(record.getMessage()),
            **current_context(),
        }
        event_name = getattr(record, "event_name", None)
        if event_name:
            payload["event_name"] = event_name
        for key, value in record.__dict__.items():
            if key.startswith("_") or key in _LOG_RECORD_FIELDS:
                continue
            if key in {"event_name", "message", "args", "msg"} or _SENSITIVE.search(key):
                continue
            if key in _CORRELATION_FIELDS or key in {
                "attempt",
                "retry_attempt",
                "failure_category",
            }:
                payload[key] = _safe(value)
        if record.exc_info:
            payload["exception"] = record.exc_info[0].__name__
        return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def configure_logging(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        root.addHandler(handler)
    root.setLevel(level)


def log_event(
    logger: logging.Logger, event_name: str, level: int = logging.INFO, **fields: Any
) -> None:
    safe_fields = {
        key: _safe(value)
        for key, value in fields.items()
        if key in _CORRELATION_FIELDS | {"attempt", "retry_attempt", "failure_category", "outcome"}
        and not _SENSITIVE.search(key)
    }
    logger.log(level, event_name, extra={"event_name": event_name, **safe_fields})


def elapsed_ms(start: float) -> float:
    return (time.monotonic() - start) * 1000
