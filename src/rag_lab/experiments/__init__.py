"""Phase 5 reliability experiment contracts and scenario registry."""

from rag_lab.experiments.persistence import (
    ExperimentNotFoundError,
    ExperimentPersistence,
    ExperimentPersistenceError,
    ExperimentScenarioError,
    InvalidExperimentTransitionError,
    configuration_hash,
    normalize_json,
)
from rag_lab.experiments.registry import (
    DEFAULT_SCENARIO_REGISTRY,
    ScenarioRegistry,
    ScenarioRegistryError,
    UnknownScenarioError,
    get_scenario,
    list_scenarios,
)
from rag_lab.experiments.runner import (
    ExperimentContext,
    ExperimentEnvironment,
    ExperimentEnvironmentError,
    ExperimentRunner,
    ExperimentRunResult,
    ObservationDraft,
    ScenarioExecutor,
    ScenarioResult,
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
    "ExperimentNotFoundError",
    "ExperimentContext",
    "ExperimentEnvironment",
    "ExperimentEnvironmentError",
    "ExperimentPersistence",
    "ExperimentPersistenceError",
    "ExperimentScenarioError",
    "ExperimentRunResult",
    "ExperimentRunner",
    "ExpectedOutcome",
    "InvariantMapping",
    "InvalidExperimentTransitionError",
    "ScenarioRegistry",
    "ScenarioRegistryError",
    "ScenarioSpec",
    "UnknownScenarioError",
    "get_scenario",
    "list_scenarios",
    "configuration_hash",
    "normalize_json",
    "ObservationDraft",
    "ScenarioExecutor",
    "ScenarioResult",
]
