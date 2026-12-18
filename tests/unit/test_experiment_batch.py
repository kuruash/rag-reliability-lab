from pathlib import Path

import pytest

from rag_lab.experiments.batch import (
    BatchError,
    BatchOutputError,
    build_research_report,
    research_markdown,
    run_batch,
    write_research_artifacts,
)


def comparison_report() -> dict:
    return {
        "scenario_id": "F-004",
        "raw_run_ids": ["run-control", "run-fault"],
        "modes": {
            "control": {
                "sample_size": 1,
                "completed_count": 1,
                "failure_count": 0,
                "fault_confirmed_count": 0,
                "metrics": {},
                "invariants": {
                    "INV-04": {"pass_count": 0, "fail_count": 0, "unevaluated_count": 1}
                },
            },
            "fault": {
                "sample_size": 1,
                "completed_count": 1,
                "failure_count": 0,
                "fault_confirmed_count": 1,
                "metrics": {
                    "retry_count": {
                        "sample_count": 1,
                        "mean": 1.0,
                        "median": 1.0,
                        "minimum": 1.0,
                        "maximum": 1.0,
                    }
                },
                "invariants": {
                    "INV-04": {"pass_count": 1, "fail_count": 0, "unevaluated_count": 0}
                },
            },
        },
        "limitations": [],
    }


def test_research_report_preserves_missing_metrics_and_raw_ids() -> None:
    report = build_research_report(
        batch_id="batch-1",
        created_at="2026-12-18T00:00:00+00:00",
        repetitions=1,
        scenarios={"F-004": comparison_report()},
        environment={"application_environment": "test"},
        reproduction_command="python -m rag_lab.cli batch --output-dir reports/run-1",
    )

    markdown = research_markdown(report)
    assert report["scenarios"]["F-004"]["raw_run_ids"] == ["run-control", "run-fault"]
    assert "Unavailable" in markdown
    assert "statistical significance" in markdown
    assert "run-control" in markdown


def test_research_artifact_writer_refuses_collision(tmp_path: Path) -> None:
    report = build_research_report(
        batch_id="batch-1",
        created_at="2026-12-18T00:00:00+00:00",
        repetitions=1,
        scenarios={"F-004": comparison_report()},
        environment={},
        reproduction_command="reproduce",
    )
    paths = write_research_artifacts(report, tmp_path)
    assert all(path.exists() for path in paths)
    with pytest.raises(BatchOutputError):
        write_research_artifacts(report, tmp_path)


def test_batch_rejects_unsupported_scenario_before_execution(tmp_path: Path) -> None:
    with pytest.raises(BatchError, match="selected from"):
        run_batch(
            settings=object(),
            session_factory=lambda: None,
            normal_database_url="postgresql+psycopg://user@localhost:55433/rag_lab",
            scenarios=("F-005",),
            output_dir=tmp_path,
        )


def test_batch_rejects_invalid_repetition_count(tmp_path: Path) -> None:
    with pytest.raises(BatchError, match="positive integer"):
        run_batch(
            settings=object(),
            session_factory=lambda: None,
            normal_database_url="postgresql+psycopg://user@localhost:55433/rag_lab",
            scenarios=("F-004",),
            repetitions=0,
            output_dir=tmp_path,
        )
