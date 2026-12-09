import os
import uuid

import pytest
from sqlalchemy.orm import sessionmaker

from rag_lab.config import Settings
from rag_lab.experiments.f001 import F001StaleVectorExecutor
from rag_lab.experiments.metrics import ExperimentMetrics
from rag_lab.experiments.persistence import ExperimentPersistence
from rag_lab.experiments.runner import ExperimentEnvironment, ExperimentRunner

pytestmark = pytest.mark.integration


def test_f001_repeated_stale_vector_visibility_is_reproducible(database_engine) -> None:
    test_database_url = str(database_engine.url)
    config = Settings(
        _env_file=None,
        environment="test",
        database_url=test_database_url,
        qdrant_url=os.getenv("RAG_LAB_QDRANT_URL", "http://localhost:6333"),
    )
    normal_database_url = os.getenv(
        "RAG_LAB_DATABASE_URL",
        "postgresql+psycopg://rag_lab:rag_lab_dev@localhost:55433/rag_lab",
    )
    environment = ExperimentEnvironment(
        settings=config,
        normal_database_url=normal_database_url,
        resource_prefix=f"f001-{uuid.uuid4().hex[:8]}",
    )
    factory = sessionmaker(bind=database_engine, expire_on_commit=False)
    persistence = ExperimentPersistence(factory)
    executor = F001StaleVectorExecutor(
        environment_settings=config,
        session_factory=factory,
    )
    result = ExperimentRunner(
        persistence=persistence,
        environment=environment,
        executors={"F-001": executor},
    ).run_repeated(
        scenario_id="F-001",
        base_seed=42,
        configuration={"query": "active document version"},
        repetitions=2,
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
        assert observations["stale_vector_retained"].metric_value is True
        assert observations["physical_stale_point_count"].metric_value == 1
        assert observations["rejected_superseded_evidence_count"].metric_value == 1
        assert observations["invariant_passed"].metric_value is True
        assert observations["reconciliation_recovered"].metric_value is True
        assert observations["reconciliation_idempotent"].metric_value is True

    aggregate = ExperimentMetrics(persistence).aggregate([trial.run.id for trial in result.results])
    assert aggregate.run_count == 2
    assert aggregate.invariant_metrics["INV-02"].pass_rate == 1.0
    assert aggregate.invariant_metrics["INV-02"].evaluated_count == 2
