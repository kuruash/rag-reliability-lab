import os
import uuid

import pytest
from sqlalchemy.orm import sessionmaker

from rag_lab.config import Settings
from rag_lab.experiments.f002 import F002DuplicateDeliveryExecutor
from rag_lab.experiments.persistence import ExperimentPersistence
from rag_lab.experiments.runner import ExperimentEnvironment, ExperimentRunner

pytestmark = pytest.mark.integration


def test_f002_duplicate_delivery_verifies_inv03(database_engine) -> None:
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
        resource_prefix=f"f002-{uuid.uuid4().hex[:8]}",
    )
    factory = sessionmaker(bind=database_engine, expire_on_commit=False)
    persistence = ExperimentPersistence(factory)
    executor = F002DuplicateDeliveryExecutor(
        environment_settings=config,
        session_factory=factory,
    )
    result = ExperimentRunner(
        persistence=persistence,
        environment=environment,
        executors={"F-002": executor},
    ).run_once(
        scenario_id="F-002",
        seed=42,
        configuration={"document_text": "duplicate delivery experiment"},
        dependency_metadata={"embedding_provider": "phase5-local-deterministic"},
    )

    assert result.run.status == "completed"
    assert result.scenario.passed is True
    observations = persistence.list_observations(result.run.id)
    assert len(observations) == 3
    duplicate = observations[0]
    assert duplicate.metric_name == "duplicate_delivery"
    assert duplicate.detail["delivery_count"] == 2
    assert duplicate.detail["same_event"] is True
    invariant = observations[2]
    assert invariant.metric_value is True
    assert invariant.detail["job_status"] == "completed"
    assert invariant.detail["job_attempts"] == 1
