"""Reproducible JSON and Markdown reports for persisted experiments."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from uuid import UUID

from rag_lab.experiments.comparison import build_comparison
from rag_lab.experiments.metrics import (
    AggregateMetrics,
    ExperimentMetrics,
    InvariantMetrics,
    LatencySummary,
    RunMetrics,
    classify_observation,
)
from rag_lab.experiments.persistence import ExperimentPersistence
from rag_lab.experiments.registry import DEFAULT_SCENARIO_REGISTRY, ScenarioRegistry

REPORT_SCHEMA_VERSION = 1
REPORT_TYPE = "rag_reliability_experiment"
_REDACTED = "[REDACTED]"
_UNAVAILABLE = "Unavailable"
_SENSITIVE_KEY = re.compile(
    r"(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|"
    r"credential|authorization|cookie|connection[_-]?string)",
    re.IGNORECASE,
)
_URI_CREDENTIALS = re.compile(r"(?P<prefix>://)(?P<credentials>[^/@\s]+)@")
_INLINE_SECRET = re.compile(
    r"(?P<key>\b(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|credential)\b\s*[:=]\s*)(?P<value>[^\s,;]+)",
    re.IGNORECASE,
)


class ReportError(ValueError):
    """Raised when persisted runs cannot produce a valid report."""


class ReportOutputError(ReportError):
    """Raised when a report cannot be safely written to its output directory."""


def _redact(value: Any, *, key: str | None = None) -> Any:
    """Return JSON-compatible metadata with credential-bearing values removed."""

    if key is not None and _SENSITIVE_KEY.search(key):
        return _REDACTED
    if isinstance(value, Mapping):
        return {
            str(item_key): _redact(item_value, key=str(item_key))
            for item_key, item_value in sorted(value.items(), key=lambda item: str(item[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        redacted = _URI_CREDENTIALS.sub(r"\g<prefix>" + _REDACTED + "@", value)
        return _INLINE_SECRET.sub(r"\g<key>" + _REDACTED, redacted)
    return value


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _latency(summary: LatencySummary) -> dict[str, Any]:
    return {
        "sample_count": summary.sample_count,
        "minimum_ms": summary.minimum_ms,
        "median_ms": summary.median_ms,
        "p95_ms": summary.p95_ms,
        "maximum_ms": summary.maximum_ms,
    }


def _invariant(summary: InvariantMetrics) -> dict[str, Any]:
    return {
        "invariant_id": summary.invariant_id,
        "pass_count": summary.pass_count,
        "fail_count": summary.fail_count,
        "unevaluated_count": summary.unevaluated_count,
        "evaluated_count": summary.evaluated_count,
        "pass_rate": summary.pass_rate,
    }


def _run_metric(summary: RunMetrics) -> dict[str, Any]:
    return {
        "status": summary.status,
        "invariants": {
            invariant_id: _invariant(summary.invariant_metrics[invariant_id])
            for invariant_id in sorted(summary.invariant_metrics)
        },
        "recovery": {
            "success_count": summary.recovery_success_count,
            "failure_count": summary.recovery_failure_count,
            "unevaluated_count": summary.recovery_unevaluated_count,
            "success_rate": summary.recovery_success_rate,
            "latency": _latency(summary.recovery_latency),
        },
        "classification": {
            "injected_fault_count": summary.injected_fault_count,
            "system_outcome_count": summary.system_outcome_count,
            "environment_setup_failure": summary.environment_setup_failure,
            "product_execution_failure": summary.execution_failed,
        },
    }


def _aggregate_metric(summary: AggregateMetrics) -> dict[str, Any]:
    return {
        "run_count": summary.run_count,
        "completed_count": summary.completed_count,
        "execution_failure_count": summary.execution_failure_count,
        "infrastructure_setup_failure_count": summary.infrastructure_setup_failure_count,
        "scenario_completion_rate": summary.scenario_completion_rate,
        "experiment_execution_failure_rate": summary.experiment_execution_failure_rate,
        "invariants": {
            invariant_id: _invariant(summary.invariant_metrics[invariant_id])
            for invariant_id in sorted(summary.invariant_metrics)
        },
        "recovery": {
            "success_count": summary.recovery_success_count,
            "failure_count": summary.recovery_failure_count,
            "unevaluated_count": summary.recovery_unevaluated_count,
            "success_rate": summary.recovery_success_rate,
            "latency": _latency(summary.recovery_latency),
        },
    }


def _limitations() -> list[str]:
    return [
        "Reports summarize persisted observations and do not rerun scenarios.",
        "Injected faults are observations of the experiment setup; they are not product failures.",
        "Product failure rates exclude runs classified as environment/setup failures.",
        (
            "Unavailable metrics are represented as null in JSON and Unavailable in Markdown, "
            "not zero."
        ),
        "Recovery rates use only explicit boolean recovery observations.",
        (
            "Latency summaries use only explicitly monotonic, valid measurements and include "
            "sample counts."
        ),
        (
            "The report describes observed outcomes; it does not establish causality or "
            "statistical significance."
        ),
        (
            "A report does not prove behavior outside the selected persisted runs and their "
            "recorded environment."
        ),
        (
            "Secrets are redacted from report metadata; redaction is not a substitute for "
            "secret rotation."
        ),
    ]


class ExperimentReporter:
    """Build and write deterministic reports from persisted experiment records."""

    def __init__(
        self,
        persistence: ExperimentPersistence,
        *,
        registry: ScenarioRegistry = DEFAULT_SCENARIO_REGISTRY,
    ) -> None:
        self._persistence = persistence
        self._registry = registry
        self._metrics = ExperimentMetrics(persistence, registry=registry)

    def build_report(self, run_ids: Iterable[UUID]) -> dict[str, Any]:
        """Build a JSON-compatible report without executing any scenario code."""

        selected_ids = tuple(sorted(set(run_ids), key=str))
        if not selected_ids:
            raise ReportError("at least one persisted run ID is required")

        runs = tuple(self._persistence.get_run(run_id) for run_id in selected_ids)
        aggregate = self._metrics.aggregate(selected_ids)
        scenario = self._registry.get(aggregate.scenario_id or "")
        ordered_runs = tuple(sorted(runs, key=lambda run: (run.repetition_index, str(run.id))))
        run_metrics = {
            metric.run_id: metric
            for metric in (self._metrics.extract_run(run.id) for run in ordered_runs)
        }
        run_payloads = [self._run_payload(run, run_metrics[run.id]) for run in ordered_runs]
        base_seeds = sorted(
            {run.base_seed for run in ordered_runs},
            key=lambda value: (value is None, value if value is not None else 0),
        )
        configurations = {_stable_json(_redact(run.configuration)) for run in ordered_runs}

        return {
            "report_schema_version": REPORT_SCHEMA_VERSION,
            "report_type": REPORT_TYPE,
            "source": "persisted_experiment_runs_and_observations",
            "scenario": {
                "id": scenario.scenario_id,
                "version": scenario.version,
                "description": scenario.description,
                "hypothesis": scenario.objective,
                "fault_injection": {
                    "expected_schedule": scenario.determinism.schedule,
                    "expected_outcomes": [
                        {"name": item.name, "description": item.description}
                        for item in scenario.expected_outcomes
                    ],
                },
                "invariants": [
                    {"id": item.invariant_id, "assertion": item.assertion}
                    for item in scenario.invariant_mappings
                ],
                "required_infrastructure": list(scenario.required_infrastructure),
                "determinism": {
                    "deterministic": scenario.determinism.deterministic,
                    "seed_required": scenario.determinism.seed_required,
                },
            },
            "run_ids": [str(run.id) for run in ordered_runs],
            "reproducibility": {
                "base_seeds": base_seeds,
                "derived_seeds": [run.seed for run in ordered_runs],
                "repetition_indices": [run.repetition_index for run in ordered_runs],
                "configuration_count": len(configurations),
                "configuration_hash": aggregate.configuration_hash,
            },
            "runs": run_payloads,
            "aggregated_metrics": _aggregate_metric(aggregate),
            "known_limitations": _limitations(),
        }

    def json_text(self, run_ids: Iterable[UUID]) -> str:
        """Return stable, human-readable JSON with deterministic key ordering."""

        return (
            json.dumps(
                self.build_report(run_ids),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )

    def comparison_json_text(self, run_ids: Iterable[UUID]) -> str:
        """Return a control-versus-fault report with raw runs included."""

        return (
            json.dumps(
                self.build_comparison_report(run_ids), ensure_ascii=False, indent=2, sort_keys=True
            )
            + "\n"
        )

    def build_comparison_report(self, run_ids: Iterable[UUID]) -> dict[str, Any]:
        selected_ids = tuple(sorted(set(run_ids), key=str))
        comparison = build_comparison(self._persistence, selected_ids)
        runs = tuple(self._persistence.get_run(run_id) for run_id in selected_ids)
        scenario = self._registry.get(runs[0].scenario_id)
        metrics = {run.id: self._metrics.extract_run(run.id) for run in runs}
        return {
            **comparison,
            "scenario": {
                "id": scenario.scenario_id,
                "version": scenario.version,
                "description": scenario.description,
                "invariants": [
                    {"id": item.invariant_id, "assertion": item.assertion}
                    for item in scenario.invariant_mappings
                ],
            },
            "runs": [self._run_payload(run, metrics[run.id]) for run in runs],
        }

    def comparison_markdown_text(self, run_ids: Iterable[UUID]) -> str:
        """Return a Markdown control-versus-fault report."""

        report = self.build_comparison_report(run_ids)
        lines = [
            f"# Control versus fault comparison: {report['scenario_id']}",
            "",
            "Descriptive comparison of persisted runs; no scenario was rerun.",
            "",
            "| Mode | Samples | Completed | Failures | Fault confirmed |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
        for mode, summary in sorted(report["modes"].items()):
            lines.append(
                f"| `{mode}` | {summary['sample_size']} | {summary['completed_count']} | "
                f"{summary['failure_count']} | {summary['fault_confirmed_count']} |"
            )
        lines.extend(["", "## Metrics", "", "| Metric | Control | Fault |", "| --- | --- | --- |"])
        names = sorted(
            {name for summary in report["modes"].values() for name in summary["metrics"]}
        )
        for name in names:
            values = []
            for mode in ("control", "fault"):
                item = report["modes"].get(mode, {}).get("metrics", {}).get(name)
                values.append(
                    "Unavailable"
                    if item is None
                    else (
                        f"n={item['sample_count']}, mean={item['mean']:.6g}, "
                        f"median={item['median']:.6g}, min={item['minimum']:.6g}, "
                        f"max={item['maximum']:.6g}"
                    )
                )
            lines.append(f"| `{name}` | {values[0]} | {values[1]} |")
        lines.extend(["", "## Limitations", ""])
        lines.extend(f"- {item}" for item in report["limitations"])
        lines.extend(["", "## Raw run IDs", ""])
        lines.extend(f"- `{run_id}`" for run_id in report["raw_run_ids"])
        return "\n".join(lines) + "\n"

    def markdown_text(self, run_ids: Iterable[UUID]) -> str:
        """Return a publication-oriented Markdown report for selected runs."""

        return self._markdown_document(self.build_report(run_ids))

    def write_comparison_reports(
        self, run_ids: Iterable[UUID], output_dir: Path
    ) -> tuple[Path, Path]:
        """Atomically write a control-versus-fault JSON and Markdown pair."""

        destination = Path(output_dir).expanduser().resolve()
        try:
            destination.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ReportOutputError(
                f"could not create report output directory: {destination}"
            ) from exc
        report = self.build_comparison_report(run_ids)
        stem = f"comparison-{report['scenario_id'].lower()}-v{report['scenario']['version']}"
        json_path = destination / f"{stem}.json"
        markdown_path = destination / f"{stem}.md"
        _atomic_write(json_path, self.comparison_json_text(run_ids))
        _atomic_write(markdown_path, self.comparison_markdown_text(run_ids))
        return json_path, markdown_path

    @staticmethod
    def _markdown_document(report: Mapping[str, Any]) -> str:
        """Render an already-built report without reading persistence again."""

        scenario = report["scenario"]
        aggregate = report["aggregated_metrics"]
        lines = [
            f"# Reliability experiment report: {scenario['id']} v{scenario['version']}",
            "",
            f"Report schema version: `{report['report_schema_version']}`  ",
            "Source: persisted runs and observations; no scenario was rerun.",
            "",
            "## Executive summary",
            "",
            (
                f"This report covers {aggregate['run_count']} persisted run(s). "
                f"The observed completion rate is "
                f"{_display(aggregate['scenario_completion_rate'])}; "
                "these are observations of the selected runs, not claims of statistical "
                "significance."
            ),
            "",
            "## Hypothesis and scenario",
            "",
            f"**Hypothesis/objective:** {scenario['hypothesis']}",
            "",
            scenario["description"],
            "",
            "## Fault injection",
            "",
            f"**Expected schedule:** {scenario['fault_injection']['expected_schedule']}",
            "",
            "Injected faults are reported separately from unexpected product failures.",
            "",
            "| Run | Injected fault observations | Product failure | Environment/setup failure |",
            "| --- | ---: | --- | --- |",
        ]
        for run in report["runs"]:
            classification = run["metrics"]["classification"]
            lines.append(
                f"| `{run['run_id']}` | {classification['injected_fault_count']} | "
                f"{_display(classification['product_execution_failure'])} | "
                f"{_display(classification['environment_setup_failure'])} |"
            )
        lines.extend(
            [
                "",
                "## Environment and reproducibility",
                "",
                "| Run | Base seed | Derived seed | Repetition | Configuration hash | "
                "Git | Dirty |",
                "| --- | ---: | ---: | ---: | --- | --- | --- |",
            ]
        )
        for run in report["runs"]:
            git = run["git"]
            lines.append(
                f"| `{run['run_id']}` | {run['base_seed']} | {run['seed']} | "
                f"{run['repetition_index']} | `{run['configuration_hash']}` | "
                f"{_display(git['commit'])} | {_display(git['dirty'])} |"
            )
        lines.extend(["", "**Dependency metadata (redacted):**", ""])
        for run in report["runs"]:
            dependencies = json.dumps(
                run["dependency_metadata"], ensure_ascii=False, sort_keys=True
            )
            lines.append(f"- `{run['run_id']}`: `{_markdown_code(dependencies)}`")
        lines.extend(["", "**Expected outcomes:**", ""])
        lines.extend(
            f"- **{outcome['name']}**: {outcome['description']}"
            for outcome in scenario["fault_injection"]["expected_outcomes"]
        )
        lines.extend(
            [
                "",
                "## Results",
                "",
                "| Metric | Value | Sample/count context |",
                "| --- | --- | --- |",
                f"| Runs | {aggregate['run_count']} | selected persisted runs |",
                f"| Completed | {aggregate['completed_count']} | "
                f"of {aggregate['run_count']} runs |",
                f"| Product execution failures | {aggregate['execution_failure_count']} | "
                "infrastructure failures excluded |",
                f"| Infrastructure/setup failures | "
                f"{aggregate['infrastructure_setup_failure_count']} | "
                f"of {aggregate['run_count']} runs |",
                f"| Completion rate | {_display(aggregate['scenario_completion_rate'])} | "
                "denominator: all selected runs |",
                f"| Product failure rate | "
                f"{_display(aggregate['experiment_execution_failure_rate'])} | "
                "denominator: all selected runs |",
                "",
                "## Invariant results",
                "",
                "| Invariant | Pass | Fail | Unevaluated | Evaluated | Pass rate |",
                "| --- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for invariant_id, item in aggregate["invariants"].items():
            lines.append(
                f"| `{invariant_id}` | {item['pass_count']} | {item['fail_count']} | "
                f"{item['unevaluated_count']} | {item['evaluated_count']} | "
                f"{_display(item['pass_rate'])} |"
            )
        recovery = aggregate["recovery"]
        latency = recovery["latency"]
        lines.extend(
            [
                "",
                "## Recovery metrics",
                "",
                f"- Recovery successes: {recovery['success_count']}",
                f"- Recovery failures: {recovery['failure_count']}",
                f"- Recovery unevaluated: {recovery['unevaluated_count']}",
                f"- Recovery success rate: {_display(recovery['success_rate'])}",
                f"- Recovery latency: {_latency_markdown(latency)}",
                "",
                "## Limitations and interpretation boundaries",
                "",
            ]
        )
        lines.extend(f"- {limitation}" for limitation in report["known_limitations"])
        lines.extend(
            [
                "",
                "## Reproduction",
                "",
                "This report is reproducible from the persisted run IDs below; report "
                "generation is read-only:",
                "",
                "```bash",
                "python -m rag_lab.cli report \\",
                f"  {' '.join(f'--run-id {run_id}' for run_id in report['run_ids'])} \\",
                "  --output-dir ./reports",
                "```",
                "",
                "Run IDs:",
            ]
        )
        lines.extend(f"- `{run_id}`" for run_id in report["run_ids"])
        return "\n".join(lines) + "\n"

    def write_reports(self, run_ids: Iterable[UUID], output_dir: Path) -> tuple[Path, Path]:
        """Atomically write JSON and Markdown files below an explicit directory."""

        if output_dir is None:
            raise ReportOutputError("output_dir is required")
        destination = Path(output_dir).expanduser().resolve()
        try:
            destination.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ReportOutputError(
                f"could not create report output directory: {destination}"
            ) from exc
        if not destination.is_dir():
            raise ReportOutputError(f"report output is not a directory: {destination}")
        report = self.build_report(run_ids)
        scenario = report["scenario"]
        stem = f"experiment-{scenario['id'].lower()}-v{scenario['version']}"
        json_path = destination / f"{stem}.json"
        markdown_path = destination / f"{stem}.md"
        _atomic_write(
            json_path,
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )
        _atomic_write(markdown_path, self._markdown_document(report))
        return json_path, markdown_path

    def _run_payload(self, run: Any, metrics: RunMetrics) -> dict[str, Any]:
        observations = self._persistence.list_observations(run.id)
        return {
            "run_id": str(run.id),
            "scenario_id": run.scenario_id,
            "scenario_version": run.scenario_version,
            "status": str(run.status),
            "base_seed": run.base_seed,
            "seed": run.seed,
            "repetition_index": run.repetition_index,
            "configuration": _redact(run.configuration),
            "configuration_hash": run.configuration_hash,
            "dataset_metadata": _redact(run.dataset_metadata),
            "dependency_metadata": _redact(run.dependency_metadata),
            "git": {"commit": run.git_commit, "dirty": run.git_dirty},
            "lifecycle": {
                "created_at": _iso(run.created_at),
                "started_at": _iso(run.started_at),
                "completed_at": _iso(run.completed_at),
                "error_summary": _redact(run.error_summary, key="error_summary"),
            },
            "observations": [
                {
                    "observation_id": str(item.id),
                    "metric_name": item.metric_name,
                    "metric_value": _redact(item.metric_value),
                    "category": classify_observation(item).value,
                    "invariant_id": item.invariant_id,
                    "execution_phase": item.execution_phase,
                    "observed_at": _iso(item.observed_at),
                    "detail": _redact(item.detail),
                }
                for item in sorted(
                    observations,
                    key=lambda item: (item.observed_at, str(item.id)),
                )
            ],
            "metrics": _run_metric(metrics),
        }


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _display(value: Any) -> str:
    if value is None:
        return _UNAVAILABLE
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def _markdown_code(value: str) -> str:
    """Escape untrusted text embedded in a Markdown inline-code span."""

    return value.replace("\\", "\\\\").replace("`", "\\`").replace("\n", " ")


def _latency_markdown(latency: Mapping[str, Any]) -> str:
    if latency["sample_count"] == 0:
        return _UNAVAILABLE
    return (
        f"n={latency['sample_count']}, min={_display(latency['minimum_ms'])} ms, "
        f"median={_display(latency['median_ms'])} ms, "
        f"p95={_display(latency['p95_ms'])} ms, max={_display(latency['maximum_ms'])} ms"
    )


def _atomic_write(path: Path, content: str) -> None:
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary_path = Path(temporary.name)
        os.replace(temporary_path, path)
    except OSError as exc:
        if "temporary_path" in locals():
            temporary_path.unlink(missing_ok=True)
        raise ReportOutputError(f"could not write report {path}: {exc}") from exc
