import pytest

from rag_lab.config import Settings
from rag_lab.ingestion.coordinator import (
    DocumentProcessingError,
    IngestionPublicationError,
    SourceIntegrityError,
)
from rag_lab.worker import is_permanent_failure, retry_delay_seconds, sanitize_failure


def test_retry_delay_is_exponential_and_capped() -> None:
    config = Settings(
        worker_retry_base_seconds=2,
        worker_retry_max_seconds=5,
        worker_retry_jitter_seconds=0,
    )
    assert [retry_delay_seconds(attempt, config) for attempt in (1, 2, 3, 4)] == [2, 4, 5, 5]


def test_retry_delay_supports_deterministic_jitter() -> None:
    config = Settings(worker_retry_base_seconds=2, worker_retry_jitter_seconds=3)
    assert retry_delay_seconds(1, config, jitter=lambda _low, _high: 1.5) == 3.5


@pytest.mark.parametrize(
    "error",
    [
        DocumentProcessingError("malformed PDF"),
        SourceIntegrityError("checksum mismatch"),
        IngestionPublicationError("version is stale"),
    ],
)
def test_permanent_failures_are_not_retried(error: Exception) -> None:
    assert is_permanent_failure(error)


def test_transient_failures_are_retryable() -> None:
    assert not is_permanent_failure(RuntimeError("Qdrant unavailable"))


def test_failure_metadata_is_sanitized() -> None:
    assert "secret-value" not in sanitize_failure(RuntimeError("api_key=secret-value"))
    assert "<redacted>" in sanitize_failure(RuntimeError("api_key=secret-value"))
