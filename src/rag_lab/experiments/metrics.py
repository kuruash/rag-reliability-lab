"""Derived reliability metrics for persisted experiment observations."""

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from statistics import median
from typing import Any
from uuid import UUID

from rag_lab.experiments.persistence import ExperimentPersistence
from rag_lab.experiments.registry import DEFAULT_SCENARIO_REGISTRY, ScenarioRegistry
from rag_lab.models import ExperimentObservation


class ObservationCategory(StrEnum):
    """Semantic class used when interpreting a raw observation."""

    INJECTED_FAULT = "injected_fault"
    SYSTEM_OUTCOME = "system_outcome"
    INVARIANT_ASSERTION = "invariant_assertion"
    RECOVERY_OUTCOME = "recovery_outcome"
    RECOVERY_LATENCY = "recovery_latency"
    ENVIRONMENT_SETUP_FAILURE = "environment_setup_failure"


class MetricsError(ValueError):
    """Base class for invalid derived-metrics requests."""


class IncompatibleRunsError(MetricsError):
    """Raised when runs cannot be compared as one repeated experiment."""


@dataclass(frozen=True, slots=True)
class MetricObservation:
    """Typed view of one raw persisted observation."""

    category: ObservationCategory
    metric_name: str
    value: Any
    invariant_id: str | None
    execution_phase: str
    detail: Mapping[str, Any]
    observed_at: datetime
    observation_id: UUID


@dataclass(frozen=True, slots=True)
class InvariantMetrics:
    """Pass/fail/unevaluated counts for one invariant."""

    invariant_id: str
    pass_count: int
    fail_count: int
    unevaluated_count: int

    @property
    def evaluated_count(self) -> int:
        return self.pass_count + self.fail_count

    @property
    def pass_rate(self) -> float | None:
        if self.evaluated_count == 0:
            return None
        return self.pass_count / self.evaluated_count


@dataclass(frozen=True, slots=True)
class LatencySummary:
    """Deterministic recovery-latency summary in milliseconds."""

    sample_count: int
    minimum_ms: float | None
    median_ms: float | None
    p95_ms: float | None
    maximum_ms: float | None


@dataclass(frozen=True, slots=True)
class RunMetrics:
    """Derived metrics for one persisted experiment run."""

    run_id: UUID
    scenario_id: str
    scenario_version: int
    configuration_hash: str
    status: str
    invariant_metrics: Mapping[str, InvariantMetrics]
    recovery_success_count: int
    recovery_failure_count: int
    recovery_unevaluated_count: int
    recovery_latencies_ms: tuple[float, ...]
    injected_fault_count: int
    system_outcome_count: int
    environment_setup_failure: bool

    @property
    def completed(self) -> bool:
        return self.status == "completed"

    @property
    def execution_failed(self) -> bool:
        return self.status in {"failed", "aborted"} and not self.environment_setup_failure

    @property
    def recovery_success_rate(self) -> float | None:
        denominator = self.recovery_success_count + self.recovery_failure_count
        if denominator == 0:
            return None
        return self.recovery_success_count / denominator

    @property
    def recovery_latency(self) -> LatencySummary:
        return summarize_latencies(self.recovery_latencies_ms)


@dataclass(frozen=True, slots=True)
class AggregateMetrics:
    """Derived aggregate metrics for compatible repeated runs."""

    scenario_id: str | None
    scenario_version: int | None
    configuration_hash: str | None
    run_count: int
    completed_count: int
    execution_failure_count: int
    infrastructure_setup_failure_count: int
    scenario_completion_rate: float | None
    experiment_execution_failure_rate: float | None
    invariant_metrics: Mapping[str, InvariantMetrics]
    recovery_success_count: int
    recovery_failure_count: int
    recovery_unevaluated_count: int
    recovery_success_rate: float | None
    recovery_latency: LatencySummary


_CATEGORY_NAMES = {category.value for category in ObservationCategory}
_INJECTED_NAMES = frozenset({"duplicate_delivery", "fault_injected"})


def classify_observation(observation: ExperimentObservation) -> ObservationCategory:
    """Classify a persisted observation without changing the raw row."""

    detail = observation.detail or {}
    explicit_category = detail.get("category") if isinstance(detail, dict) else None
    if explicit_category in _CATEGORY_NAMES:
        return ObservationCategory(explicit_category)
    if observation.invariant_id is not None:
        return ObservationCategory.INVARIANT_ASSERTION
    if observation.metric_name in _INJECTED_NAMES or observation.metric_name.endswith("_injected"):
        return ObservationCategory.INJECTED_FAULT
    if observation.metric_name.startswith("environment_"):
        return ObservationCategory.ENVIRONMENT_SETUP_FAILURE
    if observation.metric_name.startswith("recovery_latency"):
        return ObservationCategory.RECOVERY_LATENCY
    if observation.metric_name.startswith("recovery_"):
        return ObservationCategory.RECOVERY_OUTCOME
    return ObservationCategory.SYSTEM_OUTCOME


def to_metric_observation(observation: ExperimentObservation) -> MetricObservation:
    """Convert one ORM observation to its typed metrics view."""

    return MetricObservation(
        category=classify_observation(observation),
        metric_name=observation.metric_name,
        value=observation.metric_value,
        invariant_id=observation.invariant_id,
        execution_phase=observation.execution_phase,
        detail=observation.detail or {},
        observed_at=observation.observed_at,
        observation_id=observation.id,
    )


def summarize_latencies(values: Iterable[float]) -> LatencySummary:
    """Summarize valid latency samples; p95 is unavailable for one sample."""

    samples = tuple(sorted(float(value) for value in values))
    if not samples:
        return LatencySummary(0, None, None, None, None)
    p95 = _percentile(samples, 0.95) if len(samples) >= 2 else None
    return LatencySummary(
        sample_count=len(samples),
        minimum_ms=samples[0],
        median_ms=float(median(samples)),
        p95_ms=p95,
        maximum_ms=samples[-1],
    )


def _has_monotonic_clock_marker(observation: MetricObservation) -> bool:
    """Require an explicit adapter-provided monotonic-clock declaration."""

    detail = observation.detail
    if not isinstance(detail, Mapping):
        return False
    return (
        detail.get("clock") == "monotonic"
        or detail.get("measurement_clock") == "monotonic"
        or detail.get("monotonic") is True
    )


def _percentile(values: tuple[float, ...], probability: float) -> float:
    position = (len(values) - 1) * probability
    lower = int(position)
    upper = min(lower + 1, len(values) - 1)
    fraction = position - lower
    return values[lower] + (values[upper] - values[lower]) * fraction


class ExperimentMetrics:
    """Extract and aggregate metrics from persisted experiment rows."""

    def __init__(
        self,
        persistence: ExperimentPersistence,
        *,
        registry: ScenarioRegistry = DEFAULT_SCENARIO_REGISTRY,
    ) -> None:
        self._persistence = persistence
        self._registry = registry

    def extract_run(self, run_id: UUID) -> RunMetrics:
        run = self._persistence.get_run(run_id)
        observations = self._persistence.list_observations(run_id)
        try:
            scenario = self._registry.get(run.scenario_id)
        except KeyError as exc:
            raise MetricsError(f"unknown scenario in persisted run: {run.scenario_id}") from exc
        if scenario.version != run.scenario_version:
            raise MetricsError(
                f"persisted scenario version {run.scenario_version} does not match registry "
                f"version {scenario.version}"
            )

        typed = tuple(
            sorted(
                (to_metric_observation(item) for item in observations),
                key=lambda item: (item.observed_at, str(item.observation_id)),
            )
        )
        invariant_counts = {
            mapping.invariant_id: [0, 0, 0] for mapping in scenario.invariant_mappings
        }
        recovery_success = 0
        recovery_failure = 0
        recovery_unevaluated = 0
        latencies: list[float] = []
        injected_faults = 0
        system_outcomes = 0
        environment_failure = False
        seen_assertions: set[tuple[str, str, str]] = set()
        seen_invariants: set[str] = set()
        for item in typed:
            if item.category == ObservationCategory.INJECTED_FAULT:
                injected_faults += 1
            elif item.category == ObservationCategory.SYSTEM_OUTCOME:
                system_outcomes += 1
            elif item.category == ObservationCategory.ENVIRONMENT_SETUP_FAILURE:
                environment_failure = True
            elif item.category == ObservationCategory.INVARIANT_ASSERTION:
                if item.invariant_id not in invariant_counts:
                    continue
                assertion_key = (
                    item.invariant_id,
                    item.metric_name,
                    item.execution_phase,
                )
                if assertion_key in seen_assertions:
                    continue
                seen_assertions.add(assertion_key)
                seen_invariants.add(item.invariant_id)
                counts = invariant_counts[item.invariant_id]
                if isinstance(item.value, bool):
                    counts[0 if item.value else 1] += 1
                else:
                    counts[2] += 1
            elif item.category == ObservationCategory.RECOVERY_OUTCOME:
                if isinstance(item.value, bool):
                    if item.value:
                        recovery_success += 1
                    else:
                        recovery_failure += 1
                else:
                    recovery_unevaluated += 1
            elif item.category == ObservationCategory.RECOVERY_LATENCY:
                if (
                    _has_monotonic_clock_marker(item)
                    and isinstance(item.value, (int, float))
                    and not isinstance(item.value, bool)
                ):
                    value = float(item.value)
                    if math.isfinite(value) and value >= 0:
                        latencies.append(value)

        for invariant_id, counts in invariant_counts.items():
            if invariant_id not in seen_invariants:
                counts[2] = 1

        invariant_metrics = {
            invariant_id: InvariantMetrics(invariant_id, *counts)
            for invariant_id, counts in sorted(invariant_counts.items())
        }
        return RunMetrics(
            run_id=run.id,
            scenario_id=run.scenario_id,
            scenario_version=run.scenario_version,
            configuration_hash=run.configuration_hash,
            status=str(run.status),
            invariant_metrics=invariant_metrics,
            recovery_success_count=recovery_success,
            recovery_failure_count=recovery_failure,
            recovery_unevaluated_count=recovery_unevaluated,
            recovery_latencies_ms=tuple(sorted(latencies)),
            injected_fault_count=injected_faults,
            system_outcome_count=system_outcomes,
            environment_setup_failure=environment_failure,
        )

    def aggregate(self, run_ids: Iterable[UUID]) -> AggregateMetrics:
        metrics = tuple(
            sorted(
                (self.extract_run(run_id) for run_id in run_ids),
                key=lambda item: str(item.run_id),
            )
        )
        if not metrics:
            return AggregateMetrics(
                None,
                None,
                None,
                0,
                0,
                0,
                0,
                None,
                None,
                {},
                0,
                0,
                0,
                None,
                summarize_latencies(()),
            )
        identity = (
            metrics[0].scenario_id,
            metrics[0].scenario_version,
            metrics[0].configuration_hash,
        )
        if any(
            (item.scenario_id, item.scenario_version, item.configuration_hash) != identity
            for item in metrics
        ):
            raise IncompatibleRunsError(
                "runs must share scenario ID, scenario version, and configuration hash"
            )

        invariant_ids = sorted(
            {invariant_id for item in metrics for invariant_id in item.invariant_metrics}
        )
        invariant_metrics = {
            invariant_id: InvariantMetrics(
                invariant_id,
                sum(item.invariant_metrics[invariant_id].pass_count for item in metrics),
                sum(item.invariant_metrics[invariant_id].fail_count for item in metrics),
                sum(item.invariant_metrics[invariant_id].unevaluated_count for item in metrics),
            )
            for invariant_id in invariant_ids
        }
        completed_count = sum(item.completed for item in metrics)
        infrastructure_failures = sum(item.environment_setup_failure for item in metrics)
        execution_failures = sum(item.execution_failed for item in metrics)
        recovery_success = sum(item.recovery_success_count for item in metrics)
        recovery_failure = sum(item.recovery_failure_count for item in metrics)
        return AggregateMetrics(
            scenario_id=identity[0],
            scenario_version=identity[1],
            configuration_hash=identity[2],
            run_count=len(metrics),
            completed_count=completed_count,
            execution_failure_count=execution_failures,
            infrastructure_setup_failure_count=infrastructure_failures,
            scenario_completion_rate=completed_count / len(metrics),
            experiment_execution_failure_rate=execution_failures / len(metrics),
            invariant_metrics=invariant_metrics,
            recovery_success_count=recovery_success,
            recovery_failure_count=recovery_failure,
            recovery_unevaluated_count=sum(item.recovery_unevaluated_count for item in metrics),
            recovery_success_rate=(
                recovery_success / (recovery_success + recovery_failure)
                if recovery_success + recovery_failure
                else None
            ),
            recovery_latency=summarize_latencies(
                value for item in metrics for value in item.recovery_latencies_ms
            ),
        )
