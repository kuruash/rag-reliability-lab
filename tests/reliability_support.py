"""Deterministic helpers used only by the asynchronous reliability tests."""

import time
from collections.abc import Callable
from threading import Event
from typing import Any

from rag_lab.embeddings import EmbeddingProvider


class DeterministicEmbeddingProvider:
    """A local, fixed 384-dimensional provider for integration tests."""

    model_identifier = "sentence-transformers/all-MiniLM-L6-v2"
    model_revision = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
    dimension = 384

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0, 1.0] + [0.0] * 382 for _ in texts]


class NonClosingClient:
    """Keep a fixture-owned client alive when a FastAPI route closes its client."""

    def __init__(self, client: Any):
        self.client = client

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)

    def close(self) -> None:
        return None


class BlockingQueryClient:
    """Pause a real Qdrant query so a test can commit a concurrent deletion."""

    def __init__(self, client: Any, started: Event, release: Event):
        self.client = client
        self.started = started
        self.release = release

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)

    def query_points(self, **kwargs: Any) -> Any:
        self.started.set()
        if not self.release.wait(5):
            raise AssertionError("controlled Qdrant query was not released")
        return self.client.query_points(**kwargs)


def make_pdf(text: str) -> bytes:
    from io import BytesIO

    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


class PublishThenRaise:
    """Publish to the real stream, then simulate a dispatcher crash."""

    def __init__(self, publisher: Any):
        self.publisher = publisher
        self.published = False

    def publish(self, event):
        self.publisher.publish(event)
        self.published = True
        raise RuntimeError("injected crash after Redis XADD")


class FailBeforePublish:
    """Fail before XADD while retaining the real publisher interface."""

    def __init__(self, publisher: Any):
        self.publisher = publisher

    def publish(self, event):
        raise RuntimeError("injected failure before Redis XADD")


class FailAfterAcknowledgment:
    """Leave a real consumer-group message pending after durable completion."""

    def __init__(self, consumer: Any):
        self.consumer = consumer
        self.failed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.consumer, name)

    def acknowledge(self, message_id: str) -> None:
        if not self.failed:
            self.failed = True
            raise RuntimeError("injected crash before Redis XACK")
        self.consumer.acknowledge(message_id)


class PartialUpsertQdrant:
    """Use the real Qdrant write, then fail at the processing boundary."""

    def __init__(self, client: Any):
        self.client = client

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)

    def upsert(self, **kwargs: Any) -> Any:
        self.client.upsert(**kwargs)
        raise RuntimeError("injected failure after partial Qdrant upsert")


def wait_for_pending_idle(redis_client: Any, stream: str, group: str, idle_ms: int) -> None:
    """Wait for Redis to report a pending message old enough for XAUTOCLAIM."""

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        pending = redis_client.xpending_range(stream, group, "-", "+", 10)
        if pending and all(int(item["time_since_delivered"]) >= idle_ms for item in pending):
            return
        time.sleep(0.01)
    raise AssertionError("pending Redis message did not reach the reclaim threshold")


def coordinator_with_provider(provider: EmbeddingProvider) -> Callable[..., Any]:
    """Return a coordinator delegate that still invokes the production coordinator."""

    from rag_lab.indexing import IndexConfiguration
    from rag_lab.ingestion.coordinator import ingest_document_version

    def coordinate(**kwargs: Any) -> Any:
        return ingest_document_version(
            **kwargs,
            embedding_provider=provider,
            config=IndexConfiguration.from_settings(kwargs["app_settings"]),
        )

    return coordinate


class BlockingEvent:
    """Small explicit barrier for tests that need a deterministic hand-off."""

    def __init__(self) -> None:
        self.started = Event()
        self.release = Event()
