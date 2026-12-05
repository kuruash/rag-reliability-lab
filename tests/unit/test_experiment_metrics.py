from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from rag_lab.experiments.metrics import (
    ExperimentMetrics,
    IncompatibleRunsError,
    MetricsError,
    ObservationCategory,
    summarize_latencies,
)


class MemoryPersistence:
    def __init__(self, runs):
        self.runs = {run.id: run for run, _ in runs}
        self.observations = {run.id: observations for run, observations in runs}

    def get_run(self, run_id):
        return self.runs[run_id]

    def list_observations(self, run_id):
        return tuple(self.observations[run_id])


def run(*, status="completed", configuration_hash="config-a", version=1):
    return SimpleNamespace(
        id=uuid4(),
        scenario_id="F-002",
        scenario_version=version,
        configuration_hash=configuration_hash,
        status=status,
    )


def observation(
    metric_name,
    value,
    *,
    invariant_id=None,
    detail=None,
    offset=0,
):
    return SimpleNamespace(
        id=uuid4(),
        metric_name=metric_name,
        metric_value=value,
        invariant_id=invariant_id,
        execution_phase="verification",
        observed_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=offset),
        detail=detail or {},
    )


def metrics_for(run_value, observations):
    return ExperimentMetrics(MemoryPersistence([(run_value, observations)])).extract_run(
        run_value.id
    )


def test_successful_run_extracts_categories_and_invariant_pass() -> None:
    run_value = run()
    result = metrics_for(
        run_value,
        [
            observation("duplicate_delivery", True),
            observation("logical_chunk_count", 1),
            observation("invariant_passed", True, invariant_id="INV-03"),
        ],
    )

    assert result.invariant_metrics["INV-03"].pass_rate == 1.0
    assert result.injected_fault_count == 1
    assert result.system_outcome_count == 1
    assert result.recovery_success_rate is None
    assert result.recovery_latency.sample_count == 0


def test_mixed_invariant_results_use_evaluated_denominator() -> None:
    first = run()
    second = run()
    first_observations = [observation("invariant_passed", False, invariant_id="INV-03")]
    second_observations = [observation("invariant_passed", "not-evaluated", invariant_id="INV-03")]
    first_metrics = metrics_for(first, first_observations)
    second_metrics = metrics_for(second, second_observations)
    aggregate = ExperimentMetrics(
        MemoryPersistence([(first, first_observations), (second, second_observations)])
    )
    result = aggregate.aggregate([second.id, first.id])

    assert first_metrics.invariant_metrics["INV-03"].fail_count == 1
    assert second_metrics.invariant_metrics["INV-03"].unevaluated_count == 1
    invariant = result.invariant_metrics["INV-03"]
    assert invariant.pass_count == 0
    assert invariant.fail_count == 1
    assert invariant.unevaluated_count == 1
    assert invariant.pass_rate == 0.0


def test_unevaluated_assertions_accumulate_and_exact_duplicates_are_ignored() -> None:
    run_value = run()
    assertion = observation("invariant_check", "unknown", invariant_id="INV-03")
    duplicate = observation("invariant_check", "unknown", invariant_id="INV-03")
    result = metrics_for(run_value, [assertion, duplicate])

    invariant = result.invariant_metrics["INV-03"]
    assert invariant.pass_count == 0
    assert invariant.fail_count == 0
    assert invariant.unevaluated_count == 1


def test_latency_requires_explicit_monotonic_measurement() -> None:
    run_value = run()
    result = metrics_for(
        run_value,
        [
            observation("recovery_latency_ms", 10),
            observation(
                "recovery_latency_ms",
                20,
                detail={"measurement_clock": "monotonic", "unit": "ms"},
            ),
        ],
    )

    assert result.recovery_latencies_ms == (20.0,)


def test_empty_dataset_and_missing_recovery_are_explicitly_unavailable() -> None:
    result = ExperimentMetrics(MemoryPersistence([])).aggregate([])

    assert result.run_count == 0
    assert result.scenario_completion_rate is None
    assert result.experiment_execution_failure_rate is None
    assert result.recovery_success_rate is None
    assert result.recovery_latency.minimum_ms is None


def test_failed_aborted_and_environment_runs_are_distinguished() -> None:
    environment_run = run(status="failed")
    product_failure_run = run(status="aborted")
    environment_metrics = metrics_for(
        environment_run,
        [
            observation(
                "environment_setup_failure",
                "MinIO unavailable",
                detail={"category": ObservationCategory.ENVIRONMENT_SETUP_FAILURE.value},
            )
        ],
    )
    product_metrics = metrics_for(product_failure_run, [])

    assert environment_metrics.environment_setup_failure is True
    assert environment_metrics.execution_failed is False
    assert product_metrics.environment_setup_failure is False
    assert product_metrics.execution_failed is True


def test_recovery_rates_and_latency_are_numeric_and_deterministic() -> None:
    run_value = run()
    result = metrics_for(
        run_value,
        [
            observation("recovery_success", True),
            observation("recovery_success", False),
            observation("recovery_success", "unknown"),
            observation("recovery_latency_ms", 10, detail={"clock": "monotonic"}),
            observation("recovery_latency_ms", 30, detail={"clock": "monotonic"}),
            observation("recovery_latency_ms", 20, detail={"clock": "monotonic"}),
        ],
    )

    assert result.recovery_success_count == 1
    assert result.recovery_failure_count == 1
    assert result.recovery_unevaluated_count == 1
    assert result.recovery_success_rate == 0.5
    assert result.recovery_latency.minimum_ms == 10.0
    assert result.recovery_latency.median_ms == 20.0
    assert result.recovery_latency.p95_ms == 29.0
    assert result.recovery_latency.maximum_ms == 30.0


def test_incompatible_configurations_are_rejected() -> None:
    first = run()
    second = run(configuration_hash="config-b")
    aggregator = ExperimentMetrics(MemoryPersistence([(first, []), (second, [])]))

    with pytest.raises(IncompatibleRunsError):
        aggregator.aggregate([first.id, second.id])


def test_persisted_scenario_version_must_match_registry() -> None:
    run_value = run(version=2)

    with pytest.raises(MetricsError, match="does not match registry"):
        metrics_for(run_value, [])


def test_observation_categories_are_stable() -> None:
    run_value = run()
    result = metrics_for(
        run_value,
        [
            observation("fault_injected", True),
            observation("system_state", "ok"),
            observation("environment_setup_failure", "failed"),
        ],
    )

    assert result.injected_fault_count == 1
    assert result.system_outcome_count == 1
    assert result.environment_setup_failure is True


def test_latency_summary_is_unavailable_for_empty_or_single_sample() -> None:
    assert summarize_latencies(()).p95_ms is None
    assert summarize_latencies((5,)).p95_ms is None
