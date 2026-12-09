import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from rag_lab.experiments.reporting import ExperimentReporter, ReportError


class MemoryPersistence:
    def __init__(self, runs):
        self.runs = {run.id: run for run, _ in runs}
        self.observations = {run.id: tuple(observations) for run, observations in runs}

    def get_run(self, run_id):
        return self.runs[run_id]

    def list_observations(self, run_id):
        return self.observations[run_id]


def make_run(*, repetition_index=0, seed=123, base_seed=42, status="completed"):
    return SimpleNamespace(
        id=uuid4(),
        scenario_id="F-002",
        scenario_version=1,
        status=status,
        base_seed=base_seed,
        seed=seed,
        repetition_index=repetition_index,
        configuration={"api_key": "do-not-export", "z": 2},
        configuration_hash="a" * 64,
        dataset_metadata={"database_url": "postgresql://user:password@example/db"},
        dependency_metadata={
            "pytest": "8.4.2",
            "secret_token": "hidden",
            "markdown_payload": "`untrusted`",
        },
        git_commit="b" * 40,
        git_dirty=False,
        created_at=datetime(2026, 12, 5, tzinfo=UTC),
        started_at=datetime(2026, 12, 5, 0, 1, tzinfo=UTC),
        completed_at=datetime(2026, 12, 5, 0, 2, tzinfo=UTC),
        error_summary=None,
    )


def observation(run, name, value, *, offset=0, invariant_id=None, detail=None):
    return SimpleNamespace(
        id=uuid4(),
        run_id=run.id,
        metric_name=name,
        metric_value=value,
        invariant_id=invariant_id,
        execution_phase="verification",
        observed_at=datetime(2026, 12, 5, tzinfo=UTC) + timedelta(seconds=offset),
        detail=detail or {},
    )


def reporter_for(*pairs):
    return ExperimentReporter(MemoryPersistence(pairs))


def test_json_is_versioned_deterministic_and_redacted() -> None:
    first = make_run(repetition_index=1, seed=456)
    second = make_run(repetition_index=0, seed=123)
    observations = [
        observation(
            first,
            "fault_injected",
            {"boundary": "duplicate_delivery", "password": "hidden"},
            detail={"injected": True},
        ),
        observation(first, "invariant_passed", True, invariant_id="INV-03"),
    ]
    reporter = reporter_for((first, observations), (second, observations))

    left = reporter.json_text([first.id, second.id])
    right = reporter.json_text([second.id, first.id])

    assert left == right
    report = json.loads(left)
    assert report["report_schema_version"] == 1
    assert report["run_ids"] == [str(second.id), str(first.id)]
    assert report["reproducibility"]["derived_seeds"] == [123, 456]
    assert report["runs"][0]["configuration"]["api_key"] == "[REDACTED]"
    assert report["runs"][0]["dependency_metadata"]["secret_token"] == "[REDACTED]"
    assert "password" not in json.dumps(report["runs"][0]["dataset_metadata"])
    assert report["aggregated_metrics"]["recovery"]["success_rate"] is None
    assert report["aggregated_metrics"]["recovery"]["latency"]["sample_count"] == 0


def test_markdown_contains_research_sections_and_unavailable_values() -> None:
    run = make_run()
    reporter = reporter_for(
        (
            run,
            [
                observation(run, "invariant_passed", True, invariant_id="INV-03"),
                observation(run, "system_state", "[untrusted](https://invalid.test)"),
            ],
        )
    )

    markdown = reporter.markdown_text([run.id])

    for heading in (
        "## Executive summary",
        "## Hypothesis and scenario",
        "## Fault injection",
        "## Environment and reproducibility",
        "## Results",
        "## Invariant results",
        "## Recovery metrics",
        "## Limitations and interpretation boundaries",
        "## Reproduction",
    ):
        assert heading in markdown
    assert "Unavailable" in markdown
    assert "statistical significance" in markdown
    assert "[untrusted]" not in markdown
    assert "\\`untrusted\\`" in markdown


def test_reports_write_only_below_explicit_output_directory(tmp_path) -> None:
    run = make_run()
    reporter = reporter_for((run, []))

    json_path, markdown_path = reporter.write_reports([run.id], tmp_path / "reports")

    assert json_path.parent == (tmp_path / "reports").resolve()
    assert markdown_path.exists()
    assert json.loads(json_path.read_text())["run_ids"] == [str(run.id)]


def test_empty_selection_is_rejected() -> None:
    with pytest.raises(ReportError, match="at least one"):
        reporter_for().json_text([])
