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
    SEED_DERIVATION_VERSION,
    ExperimentContext,
    ExperimentEnvironment,
    ExperimentEnvironmentError,
    ExperimentRunner,
    ExperimentRunResult,
    ObservationDraft,
    RepeatedExperimentResult,
    ScenarioExecutor,
    ScenarioResult,
    derive_trial_seed,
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
    "RepeatedExperimentResult",
    "SEED_DERIVATION_VERSION",
    "ScenarioExecutor",
    "ScenarioResult",
    "derive_trial_seed",
]
