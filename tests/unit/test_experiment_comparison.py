from types import SimpleNamespace
from uuid import uuid4

import pytest

from rag_lab.experiments.comparison import ComparisonError, build_comparison


class MinimalPersistence:
    def __init__(self, runs) -> None:
        self.runs = {run.id: run for run in runs}

    def get_run(self, run_id):
        return self.runs[run_id]


def run(scenario_id: str, mode: str | None):
    configuration = {"document_text": "same workload"}
    if mode is not None:
        configuration["execution_mode"] = mode
    return SimpleNamespace(id=uuid4(), scenario_id=scenario_id, configuration=configuration)


def test_comparison_rejects_scenarios_without_a_fair_control_executor() -> None:
    item = run("F-005", "fault")
    with pytest.raises(ComparisonError, match="no fair control"):
        build_comparison(MinimalPersistence([item]), [item.id])


def test_comparison_requires_both_explicit_modes() -> None:
    item = run("F-006", "fault")
    with pytest.raises(ComparisonError, match="both control and fault"):
        build_comparison(MinimalPersistence([item]), [item.id])
