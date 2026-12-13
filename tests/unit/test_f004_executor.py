from rag_lab.experiments.f004 import evaluate_f004
from rag_lab.models import JobStatus, VersionStatus


def test_f004_passes_when_partial_index_recovers_without_activation() -> None:
    assert evaluate_f004(
        partial_point_count=2,
        expected_chunk_count=8,
        active_before_recovery=None,
        version_status_before_recovery=VersionStatus.PENDING,
        manifest_before_recovery=False,
        pre_recovery_evidence_count=0,
        pre_recovery_chat_status="insufficient_evidence",
        failed_job_status=JobStatus.RETRY_PENDING,
        recovery_job_status=JobStatus.COMPLETED,
        recovery_attempts=2,
        active_after_recovery=1,
        version_status_after_recovery=VersionStatus.ACTIVE,
        manifest_after_recovery=True,
        recovered_point_count=8,
        duplicate_point_count=0,
        post_recovery_evidence_count=5,
        post_recovery_chat_status="grounded",
    )


def test_f004_fails_if_partial_state_becomes_visible_or_duplicates_remain() -> None:
    assert not evaluate_f004(
        partial_point_count=2,
        expected_chunk_count=8,
        active_before_recovery=1,
        version_status_before_recovery=VersionStatus.ACTIVE,
        manifest_before_recovery=True,
        pre_recovery_evidence_count=1,
        pre_recovery_chat_status="grounded",
        failed_job_status=JobStatus.COMPLETED,
        recovery_job_status=JobStatus.COMPLETED,
        recovery_attempts=2,
        active_after_recovery=1,
        version_status_after_recovery=VersionStatus.ACTIVE,
        manifest_after_recovery=True,
        recovered_point_count=9,
        duplicate_point_count=1,
        post_recovery_evidence_count=5,
        post_recovery_chat_status="grounded",
    )
