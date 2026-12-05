"""Reusable execution contracts and orchestration for Phase 5 experiments."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy.engine import make_url

from rag_lab.config import Settings
from rag_lab.experiments.persistence import ExperimentPersistence
from rag_lab.experiments.registry import DEFAULT_SCENARIO_REGISTRY, ScenarioRegistry
from rag_lab.models import ExperimentRun


class ExperimentEnvironmentError(ValueError):
    """Raised when execution is not explicitly configured for an isolated environment."""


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
        git_dirty: bool = False,
    ) -> ExperimentRunResult:
        scenario = self._registry.get(scenario_id)
        try:
            executor = self._executors[scenario.scenario_id]
        except KeyError as exc:
            raise ExperimentEnvironmentError(
                f"no executor is registered for {scenario.scenario_id}"
            ) from exc

        run = self._persistence.create_run(
            scenario_id=scenario.scenario_id,
            scenario_version=scenario.version,
            seed=seed,
            repetition_index=repetition_index,
            configuration=configuration,
            dataset_metadata=dataset_metadata,
            dependency_metadata=dependency_metadata,
            git_commit=git_commit,
            git_dirty=git_dirty,
        )
        self._persistence.start_run(run.id)
        context = ExperimentContext(
            run_id=run.id,
            seed=seed,
            configuration=configuration,
            resource_isolation=self._resource_ids(run.id),
            dependency_metadata=dependency_metadata or {},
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

    def _resource_ids(self, run_id: UUID) -> dict[str, str]:
        prefix = f"{self._environment.resource_prefix}-{run_id.hex}"
        return {
            "bucket": f"{prefix}-bucket",
            "collection": f"{prefix}-collection",
            "stream": f"{prefix}-stream",
            "consumer_group": f"{prefix}-group",
        }
