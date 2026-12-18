"""Control-versus-fault comparison of persisted experiment runs."""

from __future__ import annotations

import json
from collections import defaultdict
from statistics import mean, median
from typing import Any
from uuid import UUID

from rag_lab.experiments.metrics import ExperimentMetrics
from rag_lab.experiments.persistence import ExperimentPersistence

SUPPORTED_COMPARISON_SCENARIOS = frozenset({"F-004", "F-006"})
COMPARISON_MODES = frozenset({"control", "fault"})


class ComparisonError(ValueError):
    """Raised when persisted runs cannot form a fair comparison."""


def _mode(run: Any) -> str:
    mode = (run.configuration or {}).get("execution_mode")
    if mode not in COMPARISON_MODES:
        raise ComparisonError(f"run {run.id} has no valid execution_mode")
    return mode


def _workload_configuration(run: Any) -> dict[str, Any]:
    configuration = dict(run.configuration or {})
    configuration.pop("execution_mode", None)
    return configuration


def _summary(
    persistence: ExperimentPersistence,
    metrics: ExperimentMetrics,
    runs: tuple[Any, ...],
) -> dict[str, Any]:
    run_ids = [run.id for run in runs]
    aggregate = metrics.aggregate(run_ids)
    numeric: dict[str, list[float]] = defaultdict(list)
    fault_confirmed = 0
    for run in runs:
        for observation in persistence.list_observations(run.id):
            value = observation.metric_value
            if observation.metric_name == "fault_injection_confirmed" and value is True:
                fault_confirmed += 1
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                numeric[observation.metric_name].append(float(value))
    distributions = {}
    for name, values in sorted(numeric.items()):
        distributions[name] = {
            "sample_count": len(values),
            "values": values,
            "mean": mean(values),
            "median": median(values),
            "minimum": min(values),
            "maximum": max(values),
        }
    return {
        "sample_size": len(runs),
        "run_ids": [str(run.id) for run in runs],
        "completed_count": aggregate.completed_count,
        "failure_count": aggregate.execution_failure_count,
        "fault_confirmed_count": fault_confirmed,
        "metrics": distributions,
        "invariants": {
            key: {
                "pass_count": value.pass_count,
                "fail_count": value.fail_count,
                "unevaluated_count": value.unevaluated_count,
                "pass_rate": value.pass_rate,
            }
            for key, value in aggregate.invariant_metrics.items()
        },
    }


def build_comparison(
    persistence: ExperimentPersistence,
    run_ids: list[UUID] | tuple[UUID, ...],
) -> dict[str, Any]:
    """Build a descriptive comparison from raw persisted control/fault runs."""

    if not run_ids:
        raise ComparisonError("at least one persisted run ID is required")
    runs = tuple(persistence.get_run(run_id) for run_id in sorted(set(run_ids), key=str))
    scenario_ids = {run.scenario_id for run in runs}
    if len(scenario_ids) != 1:
        raise ComparisonError("comparison runs must use one scenario")
    scenario_id = runs[0].scenario_id
    if scenario_id not in SUPPORTED_COMPARISON_SCENARIOS:
        raise ComparisonError(f"{scenario_id} has no fair control condition")
    modes = {_mode(run) for run in runs}
    if modes != COMPARISON_MODES:
        raise ComparisonError("comparison requires both control and fault runs")
    configurations = [_workload_configuration(run) for run in runs]
    if len({json.dumps(item, sort_keys=True) for item in configurations}) != 1:
        raise ComparisonError("control and fault runs must use equivalent workload configuration")
    metrics = ExperimentMetrics(persistence)
    by_mode = {mode: tuple(run for run in runs if _mode(run) == mode) for mode in sorted(modes)}
    mode_payload = {mode: _summary(persistence, metrics, items) for mode, items in by_mode.items()}
    return {
        "comparison_schema_version": 1,
        "scenario_id": scenario_id,
        "modes": mode_payload,
        "raw_run_ids": [str(run.id) for run in runs],
        "limitations": [
            "Descriptive statistics only; small samples do not establish statistical significance.",
            "Only metrics observed in persisted runs are compared; missing values are omitted.",
            "Control and fault runs share workload configuration after removing execution_mode.",
            "F-001 through F-003 and F-005 are excluded until equivalent control executors exist.",
        ],
    }
