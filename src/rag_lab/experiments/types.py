"""Immutable contracts shared by Phase 5 experiment scenarios."""

from dataclasses import dataclass
from typing import Literal

InfrastructureName = Literal["minio", "postgresql", "qdrant", "redis"]


def _require_text(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")


@dataclass(frozen=True, slots=True)
class InvariantMapping:
    """Maps a scenario to one invariant assertion it must evaluate."""

    invariant_id: str
    assertion: str

    def __post_init__(self) -> None:
        _require_text(self.invariant_id, "invariant_id")
        _require_text(self.assertion, "assertion")
        if not self.invariant_id.startswith("INV-"):
            raise ValueError("invariant_id must use the INV-NN format")


@dataclass(frozen=True, slots=True)
class ExpectedOutcome:
    """One observable result expected from a scenario execution."""

    name: str
    description: str

    def __post_init__(self) -> None:
        _require_text(self.name, "name")
        _require_text(self.description, "description")


@dataclass(frozen=True, slots=True)
class DeterminismMetadata:
    """Declares the controls required for reproducible scenario execution."""

    deterministic: bool
    seed_required: bool
    schedule: str

    def __post_init__(self) -> None:
        if not isinstance(self.deterministic, bool):
            raise ValueError("deterministic must be a boolean")
        if not isinstance(self.seed_required, bool):
            raise ValueError("seed_required must be a boolean")
        _require_text(self.schedule, "schedule")


@dataclass(frozen=True, slots=True)
class ScenarioSpec:
    """Complete immutable metadata for one registered experiment scenario."""

    scenario_id: str
    version: int
    description: str
    objective: str
    invariant_mappings: tuple[InvariantMapping, ...]
    expected_outcomes: tuple[ExpectedOutcome, ...]
    required_infrastructure: tuple[InfrastructureName, ...]
    determinism: DeterminismMetadata

    def __post_init__(self) -> None:
        _require_text(self.scenario_id, "scenario_id")
        if len(self.scenario_id) != 5 or not (
            self.scenario_id.startswith("F-") and self.scenario_id[2:].isdigit()
        ):
            raise ValueError("scenario_id must use the F-NNN format")
        if int(self.scenario_id[2:]) < 1:
            raise ValueError("scenario_id number must be positive")
        if self.version < 1:
            raise ValueError("version must be positive")
        _require_text(self.description, "description")
        _require_text(self.objective, "objective")
        if not isinstance(self.invariant_mappings, tuple) or not self.invariant_mappings:
            raise ValueError("invariant_mappings must be a non-empty tuple")
        if not all(isinstance(item, InvariantMapping) for item in self.invariant_mappings):
            raise ValueError("invariant_mappings must contain InvariantMapping values")
        if not isinstance(self.expected_outcomes, tuple) or not self.expected_outcomes:
            raise ValueError("expected_outcomes must be a non-empty tuple")
        if not all(isinstance(item, ExpectedOutcome) for item in self.expected_outcomes):
            raise ValueError("expected_outcomes must contain ExpectedOutcome values")
        if not isinstance(self.required_infrastructure, tuple):
            raise ValueError("required_infrastructure must be a tuple")
        if len(set(self.required_infrastructure)) != len(self.required_infrastructure):
            raise ValueError("required_infrastructure must not contain duplicates")
        valid_infrastructure = {"minio", "postgresql", "qdrant", "redis"}
        if not set(self.required_infrastructure).issubset(valid_infrastructure):
            raise ValueError("required_infrastructure contains an unknown service")
        if not isinstance(self.determinism, DeterminismMetadata):
            raise ValueError("determinism must be DeterminismMetadata")
