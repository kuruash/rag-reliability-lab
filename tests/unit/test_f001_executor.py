from rag_lab.experiments.f001 import evaluate_f001


def test_f001_passes_when_stale_points_are_rejected_and_reconciled() -> None:
    assert evaluate_f001(
        initial_active_version=1,
        replacement_active_version=2,
        physical_stale_points=1,
        returned_superseded_evidence=0,
        reconciliation_deleted=1,
        reconciliation_failed=0,
        second_reconciliation_deleted=0,
        second_reconciliation_failed=0,
        stale_points_after_reconciliation=0,
        active_points_after_reconciliation=1,
    )


def test_f001_fails_if_superseded_evidence_is_returned() -> None:
    assert not evaluate_f001(
        initial_active_version=1,
        replacement_active_version=2,
        physical_stale_points=1,
        returned_superseded_evidence=1,
        reconciliation_deleted=1,
        reconciliation_failed=0,
        second_reconciliation_deleted=0,
        second_reconciliation_failed=0,
        stale_points_after_reconciliation=0,
        active_points_after_reconciliation=1,
    )
