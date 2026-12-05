"""Phase 5 reliability experiment contracts and scenario registry."""

from rag_lab.experiments.registry import (
    DEFAULT_SCENARIO_REGISTRY,
    ScenarioRegistry,
    ScenarioRegistryError,
    UnknownScenarioError,
    get_scenario,
    list_scenarios,
)
from rag_lab.experiments.types import (
    DeterminismMetadata,
    ExpectedOutcome,
    InvariantMapping,
    ScenarioSpec,
)

__all__ = [
    "DEFAULT_SCENARIO_REGISTRY",
    "DeterminismMetadata",
    "ExpectedOutcome",
    "InvariantMapping",
    "ScenarioRegistry",
    "ScenarioRegistryError",
    "ScenarioSpec",
    "UnknownScenarioError",
    "get_scenario",
    "list_scenarios",
]
