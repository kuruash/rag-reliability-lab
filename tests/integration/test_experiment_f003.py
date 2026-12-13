import os
import uuid

import pytest
from sqlalchemy.orm import sessionmaker

from rag_lab.config import Settings
from rag_lab.experiments.f003 import F003OutOfOrderCompletionExecutor
from rag_lab.experiments.metrics import ExperimentMetrics
from rag_lab.experiments.persistence import ExperimentPersistence
from rag_lab.experiments.runner import ExperimentEnvironment, ExperimentRunner

pytestmark = pytest.mark.integration


def test_f003_repeated_out_of_order_completion_preserves_newer_version(database_engine) -> None:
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
        resource_prefix=f"f003-{uuid.uuid4().hex[:8]}",
    )
    factory = sessionmaker(bind=database_engine, expire_on_commit=False)
    persistence = ExperimentPersistence(factory)
    executor = F003OutOfOrderCompletionExecutor(
        environment_settings=config,
        session_factory=factory,
    )
    result = ExperimentRunner(
        persistence=persistence,
        environment=environment,
        executors={"F-003": executor},
    ).run_repeated(
        scenario_id="F-003",
        base_seed=42,
        configuration={"document_text": "out of order completion experiment"},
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
        assert observations["out_of_order_completion"].metric_value == [2, 1]
        assert observations["version_1_publication_rejected"].metric_value is True
        assert observations["active_version_while_version_1_paused"].metric_value == 2
        assert observations["active_version_final"].metric_value == 2
        assert observations["retrieved_evidence_versions"].metric_value == [2]
        assert observations["invariant_passed"].metric_value is True

    aggregate = ExperimentMetrics(persistence).aggregate([trial.run.id for trial in result.results])
    assert aggregate.run_count == 2
    assert aggregate.scenario_completion_rate == 1.0
    assert aggregate.experiment_execution_failure_rate == 0.0
    assert aggregate.invariant_metrics["INV-01"].pass_rate == 1.0
