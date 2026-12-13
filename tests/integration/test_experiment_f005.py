import os
import uuid

import pytest
from sqlalchemy.orm import sessionmaker

from rag_lab.config import Settings
from rag_lab.experiments.f005 import F005DeletionRaceExecutor
from rag_lab.experiments.metrics import ExperimentMetrics
from rag_lab.experiments.persistence import ExperimentPersistence
from rag_lab.experiments.runner import ExperimentEnvironment, ExperimentRunner

pytestmark = pytest.mark.integration


def test_f005_repeated_deletion_race_preserves_visibility_boundary(database_engine) -> None:
    test_database_url = str(database_engine.url)
    config = Settings(
        _env_file=None,
        environment="test",
        database_url=test_database_url,
        minio_endpoint=os.getenv("RAG_LAB_MINIO_ENDPOINT", "http://localhost:9000"),
        minio_root_user=os.getenv("RAG_LAB_MINIO_ROOT_USER", "rag_lab_minio"),
        minio_root_password=os.getenv("RAG_LAB_MINIO_ROOT_PASSWORD", "rag_lab_minio_dev"),
        qdrant_url=os.getenv("RAG_LAB_QDRANT_URL", "http://localhost:6333"),
    )
    normal_database_url = os.getenv(
        "RAG_LAB_DATABASE_URL",
        "postgresql+psycopg://rag_lab:rag_lab_dev@localhost:55433/rag_lab",
    )
    environment = ExperimentEnvironment(
        settings=config,
        normal_database_url=normal_database_url,
        resource_prefix=f"f005-{uuid.uuid4().hex[:8]}",
    )
    factory = sessionmaker(bind=database_engine, expire_on_commit=False)
    persistence = ExperimentPersistence(factory)
    executor = F005DeletionRaceExecutor(
        environment_settings=config,
        session_factory=factory,
    )
    result = ExperimentRunner(
        persistence=persistence,
        environment=environment,
        executors={"F-005": executor},
    ).run_repeated(
        scenario_id="F-005",
        base_seed=42,
        configuration={"deletion_boundary": "postgres_commit"},
        repetitions=2,
        dependency_metadata={"embedding_provider": "phase5-local-deterministic"},
    )

    assert result.stopped_early is False, (
        result.results[0].run.error_summary,
        [(item.metric_name, item.metric_value) for item in result.results[0].scenario.observations],
    )
    assert len(result.results) == 2
    for trial in result.results:
        assert trial.run.status == "completed"
        assert trial.scenario.passed is True
        observations = {
            item.metric_name: item for item in persistence.list_observations(trial.run.id)
        }
        assert observations["initial_search_evidence_count"].metric_value > 0
        assert observations["case_a_deleted"].metric_value is True
        assert observations["case_a_post_delete_evidence_count"].metric_value == 0
        assert observations["case_a_chat_status"].metric_value == "insufficient_evidence"
        assert observations["case_a_chat_status"].detail["provider_calls"] == 0
        assert observations["tenant_isolation_evidence_count"].metric_value == 0
        assert observations["inflight_retrieval_candidate_count"].metric_value > 0
        assert observations["inflight_retrieval_delete_committed"].metric_value is True
        assert observations["inflight_retrieval_final_evidence_count"].metric_value == 0
        assert observations["inflight_chat_generation_started"].metric_value is True
        assert observations["inflight_chat_delete_committed"].metric_value is True
        assert observations["inflight_chat_status"].metric_value == "abstained"
        assert observations["inflight_chat_status"].detail["citation_count"] == 0
        assert observations["post_delete_chat_status"].metric_value == "insufficient_evidence"
        assert observations["post_delete_chat_status"].detail["provider_calls"] == 0
        assert observations["invariant_passed"].metric_value is True

    aggregate = ExperimentMetrics(persistence).aggregate([trial.run.id for trial in result.results])
    assert aggregate.run_count == 2
    assert aggregate.scenario_completion_rate == 1.0
    assert aggregate.experiment_execution_failure_rate == 0.0
    assert aggregate.invariant_metrics["INV-05"].pass_rate == 1.0
