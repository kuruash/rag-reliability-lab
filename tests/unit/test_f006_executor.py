from rag_lab.experiments.f006 import evaluate_f006


def test_f006_evaluation_requires_durable_recovery_and_idempotency() -> None:
    assert evaluate_f006(
        before_published=False,
        before_retryable=True,
        before_job_preserved=True,
        before_recovered=True,
        after_retryable=True,
        after_duplicate_delivery=True,
        after_recovered=True,
        unique_chunks=2,
        evidence_count=2,
        active_versions=(1, 1),
    )


def test_f006_evaluation_rejects_published_event_before_recovery() -> None:
    assert not evaluate_f006(
        before_published=True,
        before_retryable=True,
        before_job_preserved=True,
        before_recovered=True,
        after_retryable=True,
        after_duplicate_delivery=True,
        after_recovered=True,
        unique_chunks=2,
        evidence_count=2,
        active_versions=(1, 1),
    )
