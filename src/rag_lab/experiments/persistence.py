"""Persistence service for Phase 5 experiment runs and observations."""

import hashlib
import json
import math
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from rag_lab.experiments.registry import (
    DEFAULT_SCENARIO_REGISTRY,
    VALID_INVARIANT_IDS,
    ScenarioRegistry,
)
from rag_lab.models import ExperimentObservation, ExperimentRun, ExperimentRunStatus


class ExperimentPersistenceError(ValueError):
    """Base error for invalid experiment persistence operations."""


class ExperimentNotFoundError(ExperimentPersistenceError):
    """Raised when an experiment run does not exist."""


class ExperimentScenarioError(ExperimentPersistenceError):
    """Raised when a run references an unknown or mismatched scenario."""


class InvalidExperimentTransitionError(ExperimentPersistenceError):
    """Raised when a run status transition is not allowed."""


RUN_TRANSITIONS: dict[ExperimentRunStatus, frozenset[ExperimentRunStatus]] = {
    ExperimentRunStatus.PLANNED: frozenset(
        {ExperimentRunStatus.RUNNING, ExperimentRunStatus.FAILED, ExperimentRunStatus.ABORTED}
    ),
    ExperimentRunStatus.RUNNING: frozenset(
        {ExperimentRunStatus.COMPLETED, ExperimentRunStatus.FAILED, ExperimentRunStatus.ABORTED}
    ),
    ExperimentRunStatus.COMPLETED: frozenset(),
    ExperimentRunStatus.FAILED: frozenset(),
    ExperimentRunStatus.ABORTED: frozenset(),
}


def normalize_json(value: Any) -> Any:
    """Return JSON-compatible data with recursively sorted object keys."""

    if isinstance(value, Mapping):
        normalized = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ExperimentPersistenceError("JSON object keys must be strings")
            normalized[key] = normalize_json(item)
        return {key: normalized[key] for key in sorted(normalized)}
    if isinstance(value, (list, tuple)):
        return [normalize_json(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise ExperimentPersistenceError("non-finite floats are not JSON-compatible")
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    raise ExperimentPersistenceError(f"value of type {type(value).__name__} is not JSON-compatible")


def configuration_hash(configuration: Mapping[str, Any]) -> str:
    """Hash canonical normalized configuration JSON."""

    normalized = normalize_json(configuration)
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class ExperimentPersistence:
    """Transactional repository for experiment lifecycle and raw observations."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        *,
        registry: ScenarioRegistry = DEFAULT_SCENARIO_REGISTRY,
    ) -> None:
        self._session_factory = session_factory
        self._registry = registry

    def create_run(
        self,
        *,
        scenario_id: str,
        scenario_version: int,
        seed: int,
        repetition_index: int,
        base_seed: int | None = None,
        configuration: Mapping[str, Any],
        dataset_metadata: Mapping[str, Any] | None = None,
        dependency_metadata: Mapping[str, Any] | None = None,
        git_commit: str | None = None,
        git_dirty: bool = False,
    ) -> ExperimentRun:
        self._validate_scenario(scenario_id, scenario_version)
        if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
            raise ExperimentPersistenceError("seed must be a nonnegative integer")
        if base_seed is not None and (
            isinstance(base_seed, bool) or not isinstance(base_seed, int) or base_seed < 0
        ):
            raise ExperimentPersistenceError("base_seed must be a nonnegative integer")
        if (
            isinstance(repetition_index, bool)
            or not isinstance(repetition_index, int)
            or repetition_index < 0
        ):
            raise ExperimentPersistenceError("repetition_index must be a nonnegative integer")
        if not isinstance(git_dirty, bool):
            raise ExperimentPersistenceError("git_dirty must be a boolean")

        normalized_configuration = normalize_json(configuration)
        if not isinstance(normalized_configuration, dict):
            raise ExperimentPersistenceError("configuration must be a JSON object")
        normalized_dataset = normalize_json(dataset_metadata or {})
        normalized_dependencies = normalize_json(dependency_metadata or {})
        if not isinstance(normalized_dataset, dict) or not isinstance(
            normalized_dependencies, dict
        ):
            raise ExperimentPersistenceError("metadata values must be JSON objects")

        run = ExperimentRun(
            scenario_id=scenario_id,
            scenario_version=scenario_version,
            base_seed=seed if base_seed is None else base_seed,
            seed=seed,
            repetition_index=repetition_index,
            status=ExperimentRunStatus.PLANNED,
            configuration=normalized_configuration,
            configuration_hash=configuration_hash(normalized_configuration),
            dataset_metadata=normalized_dataset,
            dependency_metadata=normalized_dependencies,
            git_commit=git_commit,
            git_dirty=git_dirty,
        )
        with self._session_factory() as session, session.begin():
            session.add(run)
            session.flush()
        return run

    def start_run(self, run_id: UUID) -> ExperimentRun:
        return self._transition(run_id, ExperimentRunStatus.RUNNING, started_at=datetime.now(UTC))

    def complete_run(self, run_id: UUID) -> ExperimentRun:
        return self._transition(
            run_id, ExperimentRunStatus.COMPLETED, completed_at=datetime.now(UTC)
        )

    def fail_run(self, run_id: UUID, error_summary: str) -> ExperimentRun:
        if not error_summary.strip():
            raise ExperimentPersistenceError("error_summary must be a non-empty string")
        return self._transition(
            run_id,
            ExperimentRunStatus.FAILED,
            completed_at=datetime.now(UTC),
            error_summary=error_summary,
        )

    def abort_run(self, run_id: UUID, error_summary: str | None = None) -> ExperimentRun:
        if error_summary is not None and not error_summary.strip():
            raise ExperimentPersistenceError("error_summary must be non-empty when provided")
        return self._transition(
            run_id,
            ExperimentRunStatus.ABORTED,
            completed_at=datetime.now(UTC),
            error_summary=error_summary,
        )

    def record_observation(
        self,
        run_id: UUID,
        *,
        metric_name: str,
        metric_value: Any,
        execution_phase: str,
        invariant_id: str | None = None,
        detail: Mapping[str, Any] | None = None,
        observed_at: datetime | None = None,
    ) -> ExperimentObservation:
        if not metric_name.strip():
            raise ExperimentPersistenceError("metric_name must be a non-empty string")
        if not execution_phase.strip():
            raise ExperimentPersistenceError("execution_phase must be a non-empty string")
        if invariant_id is not None and invariant_id not in VALID_INVARIANT_IDS:
            raise ExperimentPersistenceError(f"unknown invariant ID: {invariant_id}")

        normalized_value = normalize_json(metric_value)
        normalized_detail = normalize_json(detail or {})
        if not isinstance(normalized_detail, dict):
            raise ExperimentPersistenceError("detail must be a JSON object")
        timestamp = observed_at or datetime.now(UTC)
        if timestamp.tzinfo is None:
            raise ExperimentPersistenceError("observed_at must be timezone-aware")

        observation = ExperimentObservation(
            run_id=run_id,
            metric_name=metric_name,
            metric_value=normalized_value,
            invariant_id=invariant_id,
            execution_phase=execution_phase,
            observed_at=timestamp,
            detail=normalized_detail,
        )
        with self._session_factory() as session, session.begin():
            run = session.get(ExperimentRun, run_id, with_for_update=True)
            if run is None:
                raise ExperimentNotFoundError(f"experiment run not found: {run_id}")
            if run.status != ExperimentRunStatus.RUNNING:
                raise InvalidExperimentTransitionError(
                    f"observations require a running experiment, found {run.status.value}"
                )
            session.add(observation)
            session.flush()
        return observation

    def get_run(self, run_id: UUID) -> ExperimentRun:
        with self._session_factory() as session:
            run = session.get(ExperimentRun, run_id)
            if run is None:
                raise ExperimentNotFoundError(f"experiment run not found: {run_id}")
            return run

    def list_observations(self, run_id: UUID) -> tuple[ExperimentObservation, ...]:
        with self._session_factory() as session:
            if session.get(ExperimentRun, run_id) is None:
                raise ExperimentNotFoundError(f"experiment run not found: {run_id}")
            observations = session.scalars(
                select(ExperimentObservation)
                .where(ExperimentObservation.run_id == run_id)
                .order_by(ExperimentObservation.observed_at.asc(), ExperimentObservation.id.asc())
            ).all()
            return tuple(observations)

    def _validate_scenario(self, scenario_id: str, scenario_version: int) -> None:
        try:
            scenario = self._registry.get(scenario_id)
        except KeyError as exc:
            raise ExperimentScenarioError(f"unknown scenario ID: {scenario_id}") from exc
        if scenario.version != scenario_version:
            raise ExperimentScenarioError(
                f"scenario {scenario_id} requires version {scenario.version}, "
                f"got {scenario_version}"
            )

    def _transition(
        self, run_id: UUID, target: ExperimentRunStatus, **values: Any
    ) -> ExperimentRun:
        with self._session_factory() as session, session.begin():
            run = session.get(ExperimentRun, run_id, with_for_update=True)
            if run is None:
                raise ExperimentNotFoundError(f"experiment run not found: {run_id}")
            allowed = RUN_TRANSITIONS[ExperimentRunStatus(run.status)]
            if target not in allowed:
                raise InvalidExperimentTransitionError(
                    f"cannot transition experiment {run_id} from {run.status} to {target.value}"
                )
            run.status = target
            for name, value in values.items():
                setattr(run, name, value)
            session.flush()
        return run
