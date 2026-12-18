import os
import uuid

import pytest
from sqlalchemy.orm import sessionmaker

from rag_lab.config import Settings
from rag_lab.experiments.f004 import F004PartialIndexingExecutor
from rag_lab.experiments.metrics import ExperimentMetrics
from rag_lab.experiments.persistence import ExperimentPersistence
from rag_lab.experiments.reporting import ExperimentReporter
from rag_lab.experiments.runner import ExperimentEnvironment, ExperimentRunner

pytestmark = pytest.mark.integration


def test_f004_repeated_partial_indexing_recovers_safely(database_engine) -> None:
    test_database_url = str(database_engine.url)
    config = Settings(
        _env_file=None,
        environment="test",
        database_url=test_database_url,
        minio_endpoint=os.getenv("RAG_LAB_MINIO_ENDPOINT", "http://localhost:9000"),
        minio_root_user=os.getenv("RAG_LAB_MINIO_ROOT_USER", "rag_lab_minio"),
        minio_root_password=os.getenv("RAG_LAB_MINIO_ROOT_PASSWORD", "rag_lab_minio_dev"),
        redis_url=os.getenv("RAG_LAB_REDIS_URL", "redis://localhost:6379/0"),
        qdrant_url=os.getenv("RAG_LAB_QDRANT_URL", "http://localhost:6333"),
    )
    normal_database_url = os.getenv(
        "RAG_LAB_DATABASE_URL",
        "postgresql+psycopg://rag_lab:rag_lab_dev@localhost:55433/rag_lab",
    )
    environment = ExperimentEnvironment(
        settings=config,
        normal_database_url=normal_database_url,
        resource_prefix=f"f004-{uuid.uuid4().hex[:8]}",
    )
    factory = sessionmaker(bind=database_engine, expire_on_commit=False)
    persistence = ExperimentPersistence(factory)
    executor = F004PartialIndexingExecutor(
        environment_settings=config,
        session_factory=factory,
    )
    result = ExperimentRunner(
        persistence=persistence,
        environment=environment,
        executors={"F-004": executor},
    ).run_repeated(
        scenario_id="F-004",
        base_seed=42,
        configuration={"fault_type": "controlled_python_exception"},
        repetitions=2,
        dependency_metadata={"embedding_provider": "phase5-local-deterministic"},
    )

    assert result.stopped_early is False
    assert len(result.results) == 2
    assert len({trial.run.id for trial in result.results}) == 2
    assert len({trial.run.seed for trial in result.results}) == 2
    for trial in result.results:
        assert trial.run.status == "completed"
        assert trial.scenario.passed is True
        observations = {
            item.metric_name: item for item in persistence.list_observations(trial.run.id)
        }
        assert observations["partial_qdrant_point_count"].metric_value > 0
        assert (
            observations["partial_qdrant_point_count"].metric_value
            < observations["expected_chunk_count"].metric_value
        )
        assert observations["active_version_before_recovery"].metric_value is None
        assert observations["pre_recovery_evidence_count"].metric_value == 0
        assert observations["pre_recovery_chat_status"].metric_value == "insufficient_evidence"
        assert observations["pre_recovery_chat_status"].detail["provider_calls"] == 0
        assert observations["failed_job_status"].metric_value == "retry_pending"
        assert observations["recovery_attempts"].metric_value == 2
        assert observations["active_version_after_recovery"].metric_value == 1
        assert (
            observations["recovered_qdrant_point_count"].metric_value
            == observations["expected_chunk_count"].metric_value
        )
        assert observations["duplicate_logical_point_count"].metric_value == 0
        assert observations["post_recovery_chat_status"].metric_value == "grounded"
        assert observations["post_recovery_chat_status"].detail["citation_count"] > 0
        assert observations["invariant_passed"].metric_value is True

    aggregate = ExperimentMetrics(persistence).aggregate([trial.run.id for trial in result.results])
    assert aggregate.run_count == 2
    assert aggregate.scenario_completion_rate == 1.0
    assert aggregate.experiment_execution_failure_rate == 0.0
    assert aggregate.invariant_metrics["INV-04"].pass_rate == 1.0
    assert aggregate.invariant_metrics["INV-07"].pass_rate == 1.0


def test_f004_control_and_fault_comparison_uses_equivalent_workloads(database_engine) -> None:
    test_database_url = str(database_engine.url)
    config = Settings(
        _env_file=None,
        environment="test",
        database_url=test_database_url,
        minio_endpoint=os.getenv("RAG_LAB_MINIO_ENDPOINT", "http://localhost:9000"),
        minio_root_user=os.getenv("RAG_LAB_MINIO_ROOT_USER", "rag_lab_minio"),
        minio_root_password=os.getenv("RAG_LAB_MINIO_ROOT_PASSWORD", "rag_lab_minio_dev"),
        redis_url=os.getenv("RAG_LAB_REDIS_URL", "redis://localhost:6379/0"),
        qdrant_url=os.getenv("RAG_LAB_QDRANT_URL", "http://localhost:6333"),
    )
    normal_database_url = os.getenv(
        "RAG_LAB_DATABASE_URL",
        "postgresql+psycopg://rag_lab:rag_lab_dev@localhost:55433/rag_lab",
    )
    environment = ExperimentEnvironment(
        settings=config,
        normal_database_url=normal_database_url,
        resource_prefix=f"f004-compare-{uuid.uuid4().hex[:8]}",
    )
    factory = sessionmaker(bind=database_engine, expire_on_commit=False)
    persistence = ExperimentPersistence(factory)
    workload = {"fault_type": "controlled_python_exception"}

    control = ExperimentRunner(
        persistence=persistence,
        environment=environment,
        executors={
            "F-004": F004PartialIndexingExecutor(
                environment_settings=config, session_factory=factory
            )
        },
    ).run_repeated(
        scenario_id="F-004",
        base_seed=104,
        configuration=workload,
        repetitions=2,
        mode="control",
        dependency_metadata={"embedding_provider": "phase5-local-deterministic"},
    )
    fault = ExperimentRunner(
        persistence=persistence,
        environment=environment,
        executors={
            "F-004": F004PartialIndexingExecutor(
                environment_settings=config, session_factory=factory
            )
        },
    ).run_repeated(
        scenario_id="F-004",
        base_seed=104,
        configuration=workload,
        repetitions=2,
        mode="fault",
        dependency_metadata={"embedding_provider": "phase5-local-deterministic"},
    )

    run_ids = [trial.run.id for trial in (*control.results, *fault.results)]
    report = ExperimentReporter(persistence).build_comparison_report(run_ids)
    assert control.stopped_early is False
    assert fault.stopped_early is False
    assert report["modes"]["control"]["sample_size"] == 2
    assert report["modes"]["fault"]["sample_size"] == 2
    assert report["modes"]["control"]["fault_confirmed_count"] == 0
    assert report["modes"]["fault"]["fault_confirmed_count"] == 2
    assert "recovery_duration_ms" not in report["modes"]["control"]["metrics"]
    assert report["modes"]["fault"]["metrics"]["recovery_duration_ms"]["sample_count"] == 2
    assert len(report["raw_run_ids"]) == 4
