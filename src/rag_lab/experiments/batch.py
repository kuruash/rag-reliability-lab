"""Reproducible control-versus-fault experiment batches and research reports."""

from __future__ import annotations

import json
import platform
import uuid
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from rag_lab.config import Settings
from rag_lab.experiments.f004 import F004PartialIndexingExecutor
from rag_lab.experiments.f006 import F006OutboxRecoveryExecutor
from rag_lab.experiments.persistence import ExperimentPersistence
from rag_lab.experiments.reporting import ExperimentReporter
from rag_lab.experiments.runner import ExperimentEnvironment, ExperimentRunner, collect_git_metadata

SUPPORTED_BATCH_SCENARIOS = ("F-004", "F-006")
DEFAULT_REPETITIONS = 2
BATCH_SCHEMA_VERSION = 1


class BatchError(ValueError):
    """Raised when a batch cannot be configured or reported safely."""


class BatchOutputError(BatchError):
    """Raised when batch artifacts would overwrite existing output."""


def _workload(scenario_id: str) -> dict[str, Any]:
    if scenario_id == "F-004":
        return {"fault_type": "controlled_python_exception"}
    if scenario_id == "F-006":
        return {"faults": ["before_redis_xadd", "after_redis_xadd_before_outbox_ack"]}
    raise BatchError(f"unsupported batch scenario: {scenario_id}")


def _endpoint_metadata(value: str) -> dict[str, Any]:
    parsed = urlsplit(value)
    return {
        "scheme": parsed.scheme,
        "host": parsed.hostname,
        "port": parsed.port,
        "database": parsed.path.lstrip("/") or None,
    }


def _database_metadata(value: str) -> dict[str, Any]:
    parsed = make_url(value)
    return {
        "driver": parsed.drivername,
        "host": parsed.host,
        "port": parsed.port,
        "database": parsed.database,
    }


def _environment_metadata(settings: Settings) -> dict[str, Any]:
    commit, dirty = collect_git_metadata()
    return {
        "python": platform.python_version(),
        "application_environment": settings.environment,
        "database": _database_metadata(settings.database_url),
        "qdrant": _endpoint_metadata(settings.qdrant_url),
        "redis": _endpoint_metadata(settings.redis_url),
        "minio": _endpoint_metadata(settings.minio_endpoint),
        "git": {"commit": commit, "dirty": dirty},
    }


def build_research_report(
    *,
    batch_id: str,
    created_at: str,
    repetitions: int,
    scenarios: Mapping[str, Mapping[str, Any]],
    environment: Mapping[str, Any],
    reproduction_command: str,
) -> dict[str, Any]:
    """Build a combined report from already-persisted comparison reports."""

    return {
        "research_report_schema_version": BATCH_SCHEMA_VERSION,
        "batch": {
            "batch_id": batch_id,
            "created_at": created_at,
            "repetitions_per_mode": repetitions,
            "scenarios": sorted(scenarios),
        },
        "research_question": (
            "Do the supported RAG reliability workflows preserve their documented invariants "
            "when the named controlled fault is injected?"
        ),
        "hypotheses": [
            "Control and fault modes use equivalent workloads and infrastructure settings.",
            "F-004 and F-006 preserve their documented lifecycle and recovery invariants under "
            "the controlled faults.",
            "Fault recovery may add retries and measurable recovery duration compared with "
            "control.",
        ],
        "experimental_setup": {
            "supported_scenarios": list(SUPPORTED_BATCH_SCENARIOS),
            "modes": ["control", "fault"],
            "environment": dict(environment),
            "raw_observations": "Persisted in experiment_runs and experiment_observations.",
        },
        "scenarios": dict(scenarios),
        "limitations": [
            "Results are descriptive observations from the selected persisted trials; they do "
            "not establish statistical significance.",
            "Missing measurements are unavailable and are not replaced with zero.",
            "F-004 uses a controlled Python exception after a real Qdrant write, not arbitrary "
            "process termination.",
            "F-006 uses controlled dispatcher exceptions and does not cover every possible "
            "process-crash boundary.",
            "Recovery duration includes the experiment's deterministic orchestration and is "
            "not a production SLA.",
        ],
        "reproduction": {"command": reproduction_command},
    }


def research_markdown(report: Mapping[str, Any]) -> str:
    """Render a human-readable report from a machine-readable report."""

    lines = [
        "# RAG Reliability Lab: Phase 5 research findings",
        "",
        f"Batch ID: `{report['batch']['batch_id']}`  ",
        f"Created: `{report['batch']['created_at']}`  ",
        "",
        "## Research question",
        "",
        report["research_question"],
        "",
        "## Hypotheses",
        "",
    ]
    lines.extend(f"- {item}" for item in report["hypotheses"])
    lines.extend(["", "## Experimental setup", ""])
    lines.append(
        f"Scenarios: {', '.join(report['batch']['scenarios'])}; "
        f"{report['batch']['repetitions_per_mode']} repetitions per mode."
    )
    lines.append("Raw observations remain available in the persisted experiment tables.")
    for scenario_id in report["batch"]["scenarios"]:
        scenario = report["scenarios"][scenario_id]
        lines.extend(["", f"## {scenario_id} results", ""])
        lines.extend(
            [
                "| Mode | Trials | Completed | Failures | Fault confirmed |",
                "| --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for mode in ("control", "fault"):
            summary = scenario["modes"][mode]
            lines.append(
                f"| `{mode}` | {summary['sample_size']} | {summary['completed_count']} | "
                f"{summary['failure_count']} | {summary['fault_confirmed_count']} |"
            )
        lines.extend(["", "| Metric | Control | Fault |", "| --- | --- | --- |"])
        names = sorted(
            {name for summary in scenario["modes"].values() for name in summary["metrics"]}
        )
        for name in names:
            cells = []
            for mode in ("control", "fault"):
                metric = scenario["modes"][mode]["metrics"].get(name)
                if metric is None:
                    cells.append("Unavailable")
                else:
                    cells.append(
                        f"n={metric['sample_count']}, mean={metric['mean']:.6g}, "
                        f"median={metric['median']:.6g}, range=[{metric['minimum']:.6g}, "
                        f"{metric['maximum']:.6g}]"
                    )
            lines.append(f"| `{name}` | {cells[0]} | {cells[1]} |")
        lines.extend(["", "Invariant outcomes:"])
        for mode in ("control", "fault"):
            for invariant_id, outcome in scenario["modes"][mode]["invariants"].items():
                lines.append(
                    f"- `{mode}` `{invariant_id}`: pass={outcome['pass_count']}, "
                    f"fail={outcome['fail_count']}, unevaluated={outcome['unevaluated_count']}"
                )
        lines.extend(["", "Raw run IDs:"])
        for run_id in scenario["raw_run_ids"]:
            lines.append(f"- `{run_id}`")
    lines.extend(["", "## Threats to validity and limitations", ""])
    lines.extend(f"- {item}" for item in report["limitations"])
    lines.extend(
        ["", "## Reproduction", "", "```bash", report["reproduction"]["command"], "```", ""]
    )
    return "\n".join(lines)


def write_research_artifacts(
    report: Mapping[str, Any], output_dir: Path, *, overwrite: bool = False
) -> tuple[Path, Path]:
    """Write JSON and Markdown artifacts, refusing collisions by default."""

    destination = Path(output_dir).expanduser().resolve()
    try:
        destination.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BatchOutputError(f"could not create output directory: {destination}") from exc
    paths = (destination / "research-results.json", destination / "research-report.md")
    if not overwrite and any(path.exists() for path in paths):
        raise BatchOutputError(
            f"batch output already exists in {destination}; choose a new directory or pass "
            "overwrite"
        )
    try:
        for path, content in (
            (paths[0], json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"),
            (paths[1], research_markdown(report)),
        ):
            mode = "w" if overwrite else "x"
            with path.open(mode, encoding="utf-8") as handle:
                handle.write(content)
    except OSError as exc:
        raise BatchOutputError(f"could not write research artifact: {exc}") from exc
    return paths


def run_batch(
    *,
    settings: Settings,
    session_factory: Callable[[], Session],
    normal_database_url: str,
    scenarios: Iterable[str] = SUPPORTED_BATCH_SCENARIOS,
    repetitions: int = DEFAULT_REPETITIONS,
    base_seed: int = 42,
    output_dir: Path,
    overwrite: bool = False,
) -> tuple[dict[str, Any], tuple[Path, Path]]:
    """Execute and persist a complete supported control/fault batch."""

    selected = tuple(dict.fromkeys(scenarios))
    if not selected or any(item not in SUPPORTED_BATCH_SCENARIOS for item in selected):
        raise BatchError(f"scenarios must be selected from {SUPPORTED_BATCH_SCENARIOS}")
    if isinstance(repetitions, bool) or not isinstance(repetitions, int) or repetitions < 1:
        raise BatchError("repetitions must be a positive integer")
    if not isinstance(base_seed, int) or base_seed < 0:
        raise BatchError("base_seed must be a nonnegative integer")
    if settings.environment != "test":
        raise BatchError("batch execution requires environment=test")
    if not overwrite:
        destination = Path(output_dir).expanduser().resolve()
        if (destination / "research-results.json").exists() or (
            destination / "research-report.md"
        ).exists():
            raise BatchOutputError(f"batch output already exists in {destination}")

    batch_id = uuid.uuid4().hex
    created_at = datetime.now(UTC).isoformat()
    environment = ExperimentEnvironment(
        settings=settings,
        normal_database_url=normal_database_url,
        # Runner resource names include a 32-character run UUID and MinIO
        # bucket names are limited to 63 characters. Keep this prefix short
        # enough for the generated bucket and collection names.
        resource_prefix=f"p5b-{batch_id[:8]}",
    )
    persistence = ExperimentPersistence(session_factory)
    reports: dict[str, Mapping[str, Any]] = {}
    for scenario_id in selected:
        executor = {
            "F-004": F004PartialIndexingExecutor(
                environment_settings=settings, session_factory=session_factory
            ),
            "F-006": F006OutboxRecoveryExecutor(
                environment_settings=settings, session_factory=session_factory
            ),
        }[scenario_id]
        runner = ExperimentRunner(
            persistence=persistence,
            environment=environment,
            executors={scenario_id: executor},
        )
        run_ids = []
        for mode in ("control", "fault"):
            result = runner.run_repeated(
                scenario_id=scenario_id,
                base_seed=base_seed,
                configuration=_workload(scenario_id),
                repetitions=repetitions,
                mode=mode,
                dataset_metadata={"batch_id": batch_id, "scenario": scenario_id},
                dependency_metadata={
                    "batch_id": batch_id,
                    "batch_runner": "phase5-reproducible-research-report-v1",
                },
            )
            if result.stopped_early:
                raise BatchError(f"{scenario_id} {mode} batch stopped early")
            run_ids.extend(item.run.id for item in result.results)
        reports[scenario_id] = ExperimentReporter(persistence).build_comparison_report(run_ids)

    reproduction = (
        "RAG_LAB_ENVIRONMENT=test "
        'RAG_LAB_NORMAL_DATABASE_URL="$RAG_LAB_NORMAL_DATABASE_URL" '
        "python -m rag_lab.cli batch "
        '--normal-database-url "$RAG_LAB_NORMAL_DATABASE_URL" '
        f"--scenario {' --scenario '.join(selected)} --repetitions {repetitions} "
        f"--base-seed {base_seed} --output-dir {Path(output_dir)}"
    )
    report = build_research_report(
        batch_id=batch_id,
        created_at=created_at,
        repetitions=repetitions,
        scenarios=reports,
        environment=environment_metadata(settings),
        reproduction_command=reproduction,
    )
    return report, write_research_artifacts(report, output_dir, overwrite=overwrite)


def environment_metadata(settings: Settings) -> dict[str, Any]:
    """Expose non-secret environment metadata for report setup sections."""

    return _environment_metadata(settings)
