import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from rag_lab.experiments.persistence import (
    ExperimentNotFoundError,
    ExperimentPersistence,
    ExperimentScenarioError,
    InvalidExperimentTransitionError,
    configuration_hash,
)
from rag_lab.models import ExperimentRun, ExperimentRunStatus

pytestmark = pytest.mark.integration


def make_repository(database_engine) -> ExperimentPersistence:
    factory = sessionmaker(bind=database_engine, autoflush=False, expire_on_commit=False)
    return ExperimentPersistence(factory)


def create_run(repository: ExperimentPersistence):
    return repository.create_run(
        scenario_id="F-002",
        scenario_version=1,
        seed=42,
        repetition_index=0,
        configuration={"z": 2, "a": {"b": False, "a": True}},
        dataset_metadata={"name": "synthetic"},
        dependency_metadata={"pytest": "8.4.2"},
        git_commit="a" * 40,
        git_dirty=False,
    )


def test_create_run_persists_normalized_metadata_and_configuration_hash(database_engine) -> None:
    repository = make_repository(database_engine)

    run = create_run(repository)

    assert run.id is not None
    assert run.status == ExperimentRunStatus.PLANNED
    assert run.configuration == {"a": {"a": True, "b": False}, "z": 2}
    assert run.configuration_hash == configuration_hash(run.configuration)
    assert run.dataset_metadata == {"name": "synthetic"}
    assert run.dependency_metadata == {"pytest": "8.4.2"}
    assert run.git_commit == "a" * 40
    assert run.git_dirty is False


def test_repository_validates_scenario_id_and_version(database_engine) -> None:
    repository = make_repository(database_engine)

    with pytest.raises(ExperimentScenarioError, match="unknown scenario ID"):
        repository.create_run(
            scenario_id="F-999",
            scenario_version=1,
            seed=1,
            repetition_index=0,
            configuration={},
        )
    with pytest.raises(ExperimentScenarioError, match="requires version 1"):
        repository.create_run(
            scenario_id="F-002",
            scenario_version=2,
            seed=1,
            repetition_index=0,
            configuration={},
        )


def test_lifecycle_records_failure_and_preserves_observations(database_engine) -> None:
    repository = make_repository(database_engine)
    run = create_run(repository)
    with pytest.raises(InvalidExperimentTransitionError, match="from planned to completed"):
        repository.complete_run(run.id)

    started = repository.start_run(run.id)
    assert started.status == ExperimentRunStatus.RUNNING
    observed_at = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    repository.record_observation(
        run.id,
        metric_name="fault_injected",
        metric_value={"boundary": "duplicate_delivery"},
        execution_phase="fault_injection",
        invariant_id="INV-03",
        detail={"injected": True},
        observed_at=observed_at,
    )
    failed = repository.fail_run(run.id, "injected scenario failure")

    assert failed.status == ExperimentRunStatus.FAILED
    assert failed.completed_at is not None
    assert failed.error_summary == "injected scenario failure"
    observations = repository.list_observations(run.id)
    assert len(observations) == 1
    assert observations[0].metric_name == "fault_injected"
    assert observations[0].metric_value == {"boundary": "duplicate_delivery"}


def test_observations_are_returned_by_timestamp_then_uuid(database_engine) -> None:
    repository = make_repository(database_engine)
    run = create_run(repository)
    repository.start_run(run.id)
    later = datetime(2026, 12, 4, 12, 1, tzinfo=UTC)
    earlier = later - timedelta(minutes=1)

    repository.record_observation(
        run.id,
        metric_name="later",
        metric_value=2,
        execution_phase="verification",
        observed_at=later,
    )
    repository.record_observation(
        run.id,
        metric_name="earlier",
        metric_value=1,
        execution_phase="verification",
        observed_at=earlier,
    )

    observations = repository.list_observations(run.id)
    assert [observation.metric_name for observation in observations] == ["earlier", "later"]


def test_observation_json_scalars_are_persisted_as_json_values(database_engine) -> None:
    repository = make_repository(database_engine)
    run = create_run(repository)
    repository.start_run(run.id)

    for metric_name, metric_value in (
        ("zero", 0),
        ("false", False),
        ("null", None),
    ):
        repository.record_observation(
            run.id,
            metric_name=metric_name,
            metric_value=metric_value,
            execution_phase="verification",
        )

    values = {
        observation.metric_name: observation.metric_value
        for observation in repository.list_observations(run.id)
    }
    assert values == {"zero": 0, "false": False, "null": None}


def test_database_trigger_rejects_invalid_status_transition(database_engine) -> None:
    repository = make_repository(database_engine)
    run = create_run(repository)

    with Session(database_engine) as session:
        with pytest.raises(IntegrityError, match="invalid experiment run status transition"):
            session.execute(
                update(ExperimentRun)
                .where(ExperimentRun.id == run.id)
                .values(status=ExperimentRunStatus.COMPLETED)
            )


def test_database_constraints_reject_invalid_run_and_observation_references(
    database_engine,
) -> None:
    with Session(database_engine) as session:
        session.add(
            ExperimentRun(
                scenario_id="BAD",
                scenario_version=1,
                seed=1,
                repetition_index=0,
                status=ExperimentRunStatus.PLANNED,
                configuration={},
                configuration_hash="a" * 64,
                dataset_metadata={},
                dependency_metadata={},
                git_dirty=False,
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()

    repository = make_repository(database_engine)
    with pytest.raises(ExperimentNotFoundError):
        repository.list_observations(uuid.uuid4())
