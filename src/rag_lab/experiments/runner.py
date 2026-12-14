"""Reusable execution contracts and orchestration for Phase 5 experiments."""

import hashlib
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy.engine import make_url

from rag_lab.config import Settings
from rag_lab.experiments.persistence import (
    ExperimentPersistence,
    ExperimentPersistenceError,
    normalize_json,
)
from rag_lab.experiments.registry import DEFAULT_SCENARIO_REGISTRY, ScenarioRegistry
from rag_lab.models import ExperimentRun


class ExperimentEnvironmentError(ValueError):
    """Raised when execution is not explicitly configured for an isolated environment."""


MAX_REPETITIONS = 1000
SEED_DERIVATION_VERSION = "sha256-v1"
EXECUTION_MODES = frozenset({"control", "fault"})


def derive_trial_seed(
    scenario_id: str,
    scenario_version: int,
    base_seed: int,
    repetition_index: int,
) -> int:
    """Derive a stable nonnegative 63-bit seed for one repetition."""

    if not scenario_id.strip():
        raise ExperimentPersistenceError("scenario_id must be a non-empty string")
    if isinstance(scenario_version, bool) or not isinstance(scenario_version, int):
        raise ExperimentPersistenceError("scenario_version must be an integer")
    if scenario_version < 1:
        raise ExperimentPersistenceError("scenario_version must be positive")
    if isinstance(base_seed, bool) or not isinstance(base_seed, int) or base_seed < 0:
        raise ExperimentPersistenceError("base_seed must be a nonnegative integer")
    if (
        isinstance(repetition_index, bool)
        or not isinstance(repetition_index, int)
        or repetition_index < 0
    ):
        raise ExperimentPersistenceError("repetition_index must be a nonnegative integer")
    material = (
        f"rag-reliability-lab:{SEED_DERIVATION_VERSION}:{scenario_id}:"
        f"{scenario_version}:{base_seed}:{repetition_index}"
    )
    return int.from_bytes(hashlib.sha256(material.encode("utf-8")).digest()[:8], "big") >> 1


def collect_git_metadata() -> tuple[str | None, bool]:
    """Return Git commit and dirty state when this code runs inside a checkout."""

    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        ).stdout.strip()
        dirty = bool(
            subprocess.run(
                ["git", "status", "--porcelain"],
                check=True,
                capture_output=True,
                text=True,
                timeout=2,
            ).stdout.strip()
        )
        return commit or None, dirty
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None, False


@dataclass(frozen=True, slots=True)
class ExperimentEnvironment:
    """Explicit test configuration required before a scenario may execute."""

    settings: Settings
    normal_database_url: str
    resource_prefix: str

    def __post_init__(self) -> None:
        if self.settings.environment != "test":
            raise ExperimentEnvironmentError("experiments require environment=test")
        if not self.resource_prefix.strip():
            raise ExperimentEnvironmentError("resource_prefix must be non-empty")
        if make_url(self.settings.database_url).database in {None, "rag_lab"}:
            raise ExperimentEnvironmentError(
                "experiments require a dedicated non-production database"
            )
        if self._database_identity(self.settings.database_url) == self._database_identity(
            self.normal_database_url
        ):
            raise ExperimentEnvironmentError(
                "experiment database must differ from the normal development database"
            )

    @staticmethod
    def _database_identity(database_url: str) -> tuple[str, str, int | None, str | None]:
        parsed = make_url(database_url)
        host = parsed.host or ""
        if host in {"localhost", "127.0.0.1", "::1"}:
            host = "local"
        return parsed.drivername, host, parsed.port, parsed.database


@dataclass(frozen=True, slots=True)
class ExperimentContext:
    """Immutable inputs shared by one scenario execution."""

    run_id: UUID
    seed: int
    configuration: Mapping[str, Any]
    resource_isolation: Mapping[str, str]
    dependency_metadata: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class ObservationDraft:
    """One observation returned by a scenario executor."""

    metric_name: str
    metric_value: Any
    execution_phase: str
    invariant_id: str | None = None
    detail: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ScenarioResult:
    """Structured result returned after scenario work and local assertions."""

    passed: bool
    observations: tuple[ObservationDraft, ...]
    error_summary: str | None = None


class ScenarioExecutor(Protocol):
    """Protocol implemented by executable registered scenarios."""

    def execute(self, context: ExperimentContext) -> ScenarioResult:
        """Execute one scenario using the supplied run-scoped context."""

    def cleanup(self, context: ExperimentContext) -> tuple[str, ...]:
        """Release run-scoped resources and return cleanup failures."""


@dataclass(frozen=True, slots=True)
class ExperimentRunResult:
    """Persisted run and executor result returned by ``run_once``."""

    run: ExperimentRun
    scenario: ScenarioResult


@dataclass(frozen=True, slots=True)
class RepeatedExperimentResult:
    """Results for the independently persisted trials in one repetition batch."""

    base_seed: int
    results: tuple[ExperimentRunResult, ...]
    stopped_early: bool


class ExperimentRunner:
    """Run one registered scenario and persist every durable outcome."""

    def __init__(
        self,
        *,
        persistence: ExperimentPersistence,
        environment: ExperimentEnvironment,
        executors: Mapping[str, ScenarioExecutor],
        registry: ScenarioRegistry = DEFAULT_SCENARIO_REGISTRY,
    ) -> None:
        self._persistence = persistence
        self._environment = environment
        self._executors = dict(executors)
        self._registry = registry

    def run_once(
        self,
        *,
        scenario_id: str,
        seed: int,
        configuration: Mapping[str, Any],
        repetition_index: int = 0,
        dataset_metadata: Mapping[str, Any] | None = None,
        dependency_metadata: Mapping[str, Any] | None = None,
        git_commit: str | None = None,
        git_dirty: bool | None = None,
        base_seed: int | None = None,
        mode: str | None = None,
    ) -> ExperimentRunResult:
        scenario = self._registry.get(scenario_id)
        try:
            executor = self._executors[scenario.scenario_id]
        except KeyError as exc:
            raise ExperimentEnvironmentError(
                f"no executor is registered for {scenario.scenario_id}"
            ) from exc
        normalized_configuration = self._configuration(configuration)
        configured_mode = normalized_configuration.get("execution_mode", mode or "fault")
        if configured_mode not in EXECUTION_MODES:
            raise ExperimentEnvironmentError("mode must be 'control' or 'fault'")
        if mode is not None and configured_mode != mode:
            raise ExperimentEnvironmentError(
                "configuration execution_mode does not match the requested mode"
            )
        if mode is not None:
            normalized_configuration["execution_mode"] = mode
        normalized_dependencies = self._metadata(dependency_metadata)
        if git_commit is None or git_dirty is None:
            detected_commit, detected_dirty = collect_git_metadata()
            git_commit = git_commit or detected_commit
            git_dirty = detected_dirty if git_dirty is None else git_dirty
        resolved_base_seed = seed if base_seed is None else base_seed

        run = self._persistence.create_run(
            scenario_id=scenario.scenario_id,
            scenario_version=scenario.version,
            seed=seed,
            repetition_index=repetition_index,
            base_seed=resolved_base_seed,
            configuration=normalized_configuration,
            dataset_metadata=dataset_metadata,
            dependency_metadata=normalized_dependencies,
            git_commit=git_commit,
            git_dirty=git_dirty,
        )
        self._persistence.start_run(run.id)
        context = ExperimentContext(
            run_id=run.id,
            seed=seed,
            configuration=normalized_configuration,
            resource_isolation=self._resource_ids(run.id),
            dependency_metadata=normalized_dependencies,
        )
        result: ScenarioResult | None = None
        failures: list[str] = []
        try:
            result = executor.execute(context)
        except Exception as exc:
            failures.append(f"execution failed: {type(exc).__name__}: {exc}")
        finally:
            try:
                cleanup_failures = executor.cleanup(context)
                failures.extend(f"cleanup failed: {failure}" for failure in cleanup_failures)
            except Exception as exc:
                failures.append(f"cleanup failed: {type(exc).__name__}: {exc}")

        if result is None:
            result = ScenarioResult(passed=False, observations=())
        for observation in result.observations:
            try:
                self._persistence.record_observation(
                    run.id,
                    metric_name=observation.metric_name,
                    metric_value=observation.metric_value,
                    execution_phase=observation.execution_phase,
                    invariant_id=observation.invariant_id,
                    detail=observation.detail,
                )
            except Exception as exc:
                failures.append(f"observation persistence failed: {type(exc).__name__}: {exc}")

        if result.error_summary:
            failures.append(result.error_summary)
        if not result.passed:
            failures.append("scenario assertions failed")

        if failures:
            self._persistence.fail_run(run.id, "; ".join(failures)[:2000])
        else:
            self._persistence.complete_run(run.id)
        return ExperimentRunResult(run=self._persistence.get_run(run.id), scenario=result)

    def run_repeated(
        self,
        *,
        scenario_id: str,
        base_seed: int,
        configuration: Mapping[str, Any],
        repetitions: int,
        dataset_metadata: Mapping[str, Any] | None = None,
        dependency_metadata: Mapping[str, Any] | None = None,
        fail_fast: bool = True,
        mode: str | None = None,
    ) -> RepeatedExperimentResult:
        """Run independently persisted trials with deterministic derived seeds."""

        if isinstance(repetitions, bool) or not isinstance(repetitions, int):
            raise ExperimentPersistenceError("repetitions must be an integer")
        if repetitions < 1 or repetitions > MAX_REPETITIONS:
            raise ExperimentPersistenceError(f"repetitions must be between 1 and {MAX_REPETITIONS}")
        if not isinstance(fail_fast, bool):
            raise ExperimentPersistenceError("fail_fast must be a boolean")
        normalized_configuration = self._configuration(configuration)
        configured_mode = normalized_configuration.get("execution_mode", mode or "fault")
        if configured_mode not in EXECUTION_MODES:
            raise ExperimentEnvironmentError("mode must be 'control' or 'fault'")
        if mode is not None and configured_mode != mode:
            raise ExperimentEnvironmentError(
                "configuration execution_mode does not match the requested mode"
            )
        if mode is not None:
            normalized_configuration["execution_mode"] = mode
        normalized_dependencies = self._metadata(dependency_metadata)
        scenario = self._registry.get(scenario_id)
        normalized_dependencies["experiment_runner"] = {
            "seed_derivation": SEED_DERIVATION_VERSION,
            "scenario_id": scenario.scenario_id,
            "scenario_version": scenario.version,
            "base_seed": base_seed,
            "repetitions": repetitions,
            "fail_fast": fail_fast,
        }
        if mode is not None:
            normalized_dependencies["experiment_runner"]["mode"] = mode
        git_commit, git_dirty = collect_git_metadata()
        results: list[ExperimentRunResult] = []
        stopped_early = False
        for repetition_index in range(repetitions):
            result = self.run_once(
                scenario_id=scenario_id,
                seed=derive_trial_seed(
                    scenario.scenario_id,
                    scenario.version,
                    base_seed,
                    repetition_index,
                ),
                base_seed=base_seed,
                configuration=normalized_configuration,
                repetition_index=repetition_index,
                dataset_metadata=dataset_metadata,
                dependency_metadata=normalized_dependencies,
                git_commit=git_commit,
                git_dirty=git_dirty,
                mode=mode,
            )
            results.append(result)
            if fail_fast and result.run.status != "completed":
                stopped_early = True
                break
        return RepeatedExperimentResult(
            base_seed=base_seed,
            results=tuple(results),
            stopped_early=stopped_early,
        )

    @staticmethod
    def _configuration(configuration: Mapping[str, Any]) -> dict[str, Any]:
        normalized = normalize_json(configuration)
        if not isinstance(normalized, dict):
            raise ExperimentPersistenceError("configuration must be a JSON object")
        return normalized

    @staticmethod
    def _metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
        normalized = normalize_json(metadata or {})
        if not isinstance(normalized, dict):
            raise ExperimentPersistenceError("dependency metadata must be a JSON object")
        return normalized

    def _resource_ids(self, run_id: UUID) -> dict[str, str]:
        prefix = f"{self._environment.resource_prefix}-{run_id.hex}"
        return {
            "bucket": f"{prefix}-bucket",
            "collection": f"{prefix}-collection",
            "stream": f"{prefix}-stream",
            "consumer_group": f"{prefix}-group",
        }
