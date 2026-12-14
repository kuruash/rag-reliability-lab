from uuid import uuid4

import pytest

from rag_lab.config import Settings
from rag_lab.experiments.runner import (
    ExperimentEnvironment,
    ExperimentPersistenceError,
    ExperimentRunner,
    ObservationDraft,
    ScenarioResult,
    derive_trial_seed,
)
from rag_lab.models import ExperimentRunStatus


class RepetitionPersistence:
    def __init__(self) -> None:
        self.runs = []

    def create_run(self, **kwargs):
        run = type("Run", (), {"id": uuid4(), "status": ExperimentRunStatus.PLANNED, **kwargs})()
        self.runs.append(run)
        return run

    def start_run(self, run_id):
        next(run for run in self.runs if run.id == run_id).status = ExperimentRunStatus.RUNNING

    def record_observation(self, run_id, **kwargs):
        return None

    def complete_run(self, run_id):
        next(run for run in self.runs if run.id == run_id).status = "completed"

    def fail_run(self, run_id, error_summary):
        run = next(run for run in self.runs if run.id == run_id)
        run.status = "failed"
        run.error_summary = error_summary

    def get_run(self, run_id):
        return next(run for run in self.runs if run.id == run_id)


class RepetitionExecutor:
    def __init__(self, outcomes=()) -> None:
        self.outcomes = iter(outcomes)
        self.seeds = []

    def execute(self, context):
        self.seeds.append(context.seed)
        outcome = next(self.outcomes, True)
        return ScenarioResult(
            passed=outcome,
            observations=(ObservationDraft("seed", context.seed, "setup"),),
            error_summary=None if outcome else "controlled failure",
        )

    def cleanup(self, context):
        return ()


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


def test_trial_seed_derivation_is_stable_and_not_builtin_hash() -> None:
    assert derive_trial_seed("F-002", 1, 42, 0) == 1548320604915422574
    assert derive_trial_seed("F-002", 1, 42, 1) == 6720981423781638006
    assert derive_trial_seed("F-002", 1, 42, 0) == derive_trial_seed("F-002", 1, 42, 0)
    assert derive_trial_seed("F-002", 1, 42, 0) != derive_trial_seed("F-002", 1, 42, 1)
    assert derive_trial_seed("F-002", 1, 42, 0) != derive_trial_seed("F-003", 1, 42, 0)
    assert derive_trial_seed("F-002", 1, 42, 0) != derive_trial_seed("F-002", 2, 42, 0)


def test_repeated_runs_persist_independent_trials_and_normalized_config() -> None:
    persistence = RepetitionPersistence()
    executor = RepetitionExecutor()
    result = ExperimentRunner(
        persistence=persistence,
        environment=environment(),
        executors={"F-002": executor},
    ).run_repeated(
        scenario_id="F-002",
        base_seed=42,
        configuration={"z": 2, "a": {"b": False}},
        repetitions=3,
        dependency_metadata={"provider": "local"},
    )

    assert result.stopped_early is False
    assert len(result.results) == 3
    assert len({trial.run.id for trial in result.results}) == 3
    assert [run.seed for run in persistence.runs] == executor.seeds
    assert all(run.base_seed == 42 for run in persistence.runs)
    assert [run.repetition_index for run in persistence.runs] == [0, 1, 2]
    assert all(run.configuration == {"a": {"b": False}, "z": 2} for run in persistence.runs)
    assert all(
        run.dependency_metadata["experiment_runner"]["base_seed"] == 42 for run in persistence.runs
    )
    assert all(
        run.dependency_metadata["experiment_runner"]["scenario_id"] == "F-002"
        for run in persistence.runs
    )


def test_explicit_comparison_mode_is_persisted() -> None:
    persistence = RepetitionPersistence()
    result = ExperimentRunner(
        persistence=persistence,
        environment=environment(),
        executors={"F-002": RepetitionExecutor()},
    ).run_repeated(
        scenario_id="F-002",
        base_seed=9,
        configuration={"document_text": "same workload"},
        repetitions=1,
        mode="control",
    )

    assert result.results[0].run.configuration == {
        "document_text": "same workload",
        "execution_mode": "control",
    }
    assert result.results[0].run.dependency_metadata["experiment_runner"]["mode"] == "control"


@pytest.mark.parametrize("fail_fast", [True, False])
def test_repeated_fail_fast_policy_is_explicit(fail_fast: bool) -> None:
    persistence = RepetitionPersistence()
    executor = RepetitionExecutor([False, True, True])
    result = ExperimentRunner(
        persistence=persistence,
        environment=environment(),
        executors={"F-002": executor},
    ).run_repeated(
        scenario_id="F-002",
        base_seed=7,
        configuration={},
        repetitions=3,
        fail_fast=fail_fast,
    )

    assert len(result.results) == (1 if fail_fast else 3)
    assert result.stopped_early is fail_fast
    assert persistence.runs[0].status == "failed"


def test_repeated_runs_validate_bounds_and_configuration() -> None:
    runner = ExperimentRunner(
        persistence=RepetitionPersistence(),
        environment=environment(),
        executors={"F-002": RepetitionExecutor()},
    )

    with pytest.raises(ExperimentPersistenceError, match="between 1 and"):
        runner.run_repeated(scenario_id="F-002", base_seed=1, configuration={}, repetitions=0)
    with pytest.raises(ExperimentPersistenceError, match="between 1 and"):
        runner.run_repeated(scenario_id="F-002", base_seed=1, configuration={}, repetitions=1001)
    with pytest.raises(ExperimentPersistenceError, match="JSON-compatible"):
        runner.run_repeated(
            scenario_id="F-002",
            base_seed=1,
            configuration={"unsupported": object()},
            repetitions=1,
        )
