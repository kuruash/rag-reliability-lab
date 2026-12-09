import json
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from rag_lab.experiments.persistence import ExperimentPersistence
from rag_lab.experiments.reporting import ExperimentReporter

pytestmark = pytest.mark.integration


def test_reporter_reads_isolated_persisted_runs_without_execution(
    database_engine, tmp_path
) -> None:
    factory = sessionmaker(bind=database_engine, autoflush=False, expire_on_commit=False)
    persistence = ExperimentPersistence(factory)
    runs = []
    for repetition_index in range(2):
        run = persistence.create_run(
            scenario_id="F-002",
            scenario_version=1,
            seed=100 + repetition_index,
            base_seed=99,
            repetition_index=repetition_index,
            configuration={"document_text": "persisted report fixture"},
            dependency_metadata={"report_test": "isolated"},
            git_commit="c" * 40,
            git_dirty=False,
        )
        persistence.start_run(run.id)
        persistence.record_observation(
            run.id,
            metric_name="invariant_passed",
            metric_value=True,
            execution_phase="verification",
            invariant_id="INV-03",
        )
        persistence.complete_run(run.id)
        runs.append(run.id)

    json_path, markdown_path = ExperimentReporter(persistence).write_reports(
        runs, Path(tmp_path) / "reports"
    )

    report = json.loads(json_path.read_text())
    assert report["run_ids"] == [str(run_id) for run_id in runs]
    assert report["aggregated_metrics"]["run_count"] == 2
    assert report["aggregated_metrics"]["invariants"]["INV-03"]["pass_rate"] == 1.0
    assert markdown_path.read_text().startswith("# Reliability experiment report: F-002 v1")
