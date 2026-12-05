from uuid import uuid4

import pytest

from rag_lab.config import Settings
from rag_lab.experiments.runner import (
    ExperimentEnvironment,
    ExperimentEnvironmentError,
    ExperimentRunner,
    ObservationDraft,
    ScenarioResult,
)
from rag_lab.models import ExperimentRunStatus


class FakePersistence:
    def __init__(self) -> None:
        self.run_id = uuid4()
        self.status = ExperimentRunStatus.PLANNED
        self.observations = []

    def create_run(self, **kwargs):
        self.created = kwargs
        return type("Run", (), {"id": self.run_id})()

    def start_run(self, run_id):
        self.status = ExperimentRunStatus.RUNNING

    def record_observation(self, run_id, **kwargs):
        self.observations.append(kwargs)

    def complete_run(self, run_id):
        self.status = ExperimentRunStatus.COMPLETED

    def fail_run(self, run_id, error_summary):
        self.status = ExperimentRunStatus.FAILED
        self.error_summary = error_summary

    def get_run(self, run_id):
        return type("Run", (), {"id": run_id, "status": self.status})()


class FakeExecutor:
    def __init__(self, *, cleanup_failures=(), execution_error=None):
        self.cleanup_failures = cleanup_failures
        self.execution_error = execution_error
        self.context = None
        self.cleaned = False

    def execute(self, context):
        self.context = context
        if self.execution_error is not None:
            raise self.execution_error
        return ScenarioResult(
            passed=True,
            observations=(
                ObservationDraft("zero", 0, "verification"),
                ObservationDraft("false", False, "verification"),
                ObservationDraft("null", None, "verification"),
            ),
        )

    def cleanup(self, context):
        self.cleaned = True
        return self.cleanup_failures


def environment() -> ExperimentEnvironment:
    return ExperimentEnvironment(
        settings=Settings(
            _env_file=None,
            environment="test",
            database_url="postgresql+psycopg://user:password@localhost:55433/rag_lab_test",
        ),
        normal_database_url="postgresql+psycopg://user:password@localhost:55433/rag_lab",
        resource_prefix="experiment",
    )


def test_runner_persists_observations_and_completes_run() -> None:
    persistence = FakePersistence()
    executor = FakeExecutor()
    result = ExperimentRunner(
        persistence=persistence,
        environment=environment(),
        executors={"F-002": executor},
    ).run_once(scenario_id="F-002", seed=7, configuration={"mode": "duplicate"})

    assert result.run.status == ExperimentRunStatus.COMPLETED
    assert persistence.status == ExperimentRunStatus.COMPLETED
    assert [item["metric_value"] for item in persistence.observations] == [0, False, None]
    assert executor.context.resource_isolation["stream"].startswith("experiment-")


def test_cleanup_failure_is_recorded_as_failed_run() -> None:
    persistence = FakePersistence()
    executor = FakeExecutor(cleanup_failures=("bucket could not be removed",))
    result = ExperimentRunner(
        persistence=persistence,
        environment=environment(),
        executors={"F-002": executor},
    ).run_once(scenario_id="F-002", seed=7, configuration={})

    assert result.run.status == ExperimentRunStatus.FAILED
    assert "cleanup failed: bucket could not be removed" in persistence.error_summary


def test_execution_exception_runs_cleanup_and_preserves_failure() -> None:
    persistence = FakePersistence()
    executor = FakeExecutor(execution_error=RuntimeError("injected failure"))
    result = ExperimentRunner(
        persistence=persistence,
        environment=environment(),
        executors={"F-002": executor},
    ).run_once(scenario_id="F-002", seed=7, configuration={})

    assert result.run.status == ExperimentRunStatus.FAILED
    assert executor.cleaned is True
    assert "execution failed: RuntimeError: injected failure" in persistence.error_summary


@pytest.mark.parametrize(
    ("environment_name", "database_url"),
    [
        ("production", "postgresql+psycopg://user:password@localhost:55433/rag_lab_test"),
        ("test", "postgresql+psycopg://user:password@localhost:55433/rag_lab"),
    ],
)
def test_environment_rejects_unsafe_execution(environment_name, database_url) -> None:
    with pytest.raises(ExperimentEnvironmentError):
        ExperimentEnvironment(
            settings=Settings(
                _env_file=None,
                environment=environment_name,
                database_url=database_url,
            ),
            normal_database_url="postgresql+psycopg://user:password@localhost:55433/rag_lab",
            resource_prefix="experiment",
        )
