from rag_lab.experiments.f003 import evaluate_f003
from rag_lab.models import JobStatus


def test_f003_passes_when_newer_version_wins_out_of_order() -> None:
    assert evaluate_f003(
        completion_order=(2, 1),
        version_1_publication_attempted=True,
        version_1_publication_rejected=True,
        final_active_version=2,
        version_1_job_status=JobStatus.FAILED,
        version_2_job_status=JobStatus.COMPLETED,
        retrieved_versions={2},
    )


def test_f003_fails_if_delayed_version_is_active_or_retrievable() -> None:
    assert not evaluate_f003(
        completion_order=(2, 1),
        version_1_publication_attempted=True,
        version_1_publication_rejected=False,
        final_active_version=1,
        version_1_job_status=JobStatus.COMPLETED,
        version_2_job_status=JobStatus.COMPLETED,
        retrieved_versions={1, 2},
    )
