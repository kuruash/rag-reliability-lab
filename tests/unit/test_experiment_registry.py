from dataclasses import FrozenInstanceError

import pytest

from rag_lab.experiments import (
    DEFAULT_SCENARIO_REGISTRY,
    DeterminismMetadata,
    ExpectedOutcome,
    InvariantMapping,
    ScenarioRegistry,
    ScenarioSpec,
    get_scenario,
    list_scenarios,
)
from rag_lab.experiments.registry import ScenarioRegistryError, UnknownScenarioError


def make_scenario(scenario_id: str = "F-999") -> ScenarioSpec:
    return ScenarioSpec(
        scenario_id=scenario_id,
        version=1,
        description="Synthetic scenario.",
        objective="Validate registry behavior.",
        invariant_mappings=(InvariantMapping("INV-01", "The assertion holds."),),
        expected_outcomes=(ExpectedOutcome("passes", "The assertion passes."),),
        required_infrastructure=("postgresql",),
        determinism=DeterminismMetadata(True, True, "Run one fixed schedule."),
    )


def test_default_registry_lists_all_scenarios_in_stable_order() -> None:
    scenarios = list_scenarios()

    assert scenarios is DEFAULT_SCENARIO_REGISTRY.scenarios
    assert [scenario.scenario_id for scenario in scenarios] == [
        "F-001",
        "F-002",
        "F-003",
        "F-004",
        "F-005",
        "F-006",
    ]
    assert scenarios == DEFAULT_SCENARIO_REGISTRY.list()


def test_lookup_returns_registered_scenario() -> None:
    scenario = get_scenario("F-003")

    assert scenario.scenario_id == "F-003"
    assert scenario.version == 1
    assert scenario.invariant_mappings[0].invariant_id == "INV-01"


def test_lookup_rejects_unknown_scenario() -> None:
    with pytest.raises(UnknownScenarioError):
        get_scenario("F-999")


def test_registry_rejects_invalid_invariant_references() -> None:
    scenario = ScenarioSpec(
        scenario_id="F-001",
        version=1,
        description="Synthetic scenario.",
        objective="Validate invariant references.",
        invariant_mappings=(InvariantMapping("INV-99", "An assertion."),),
        expected_outcomes=(ExpectedOutcome("passes", "The assertion passes."),),
        required_infrastructure=("postgresql",),
        determinism=DeterminismMetadata(True, True, "Run one fixed schedule."),
    )

    with pytest.raises(ScenarioRegistryError, match="invalid invariants"):
        ScenarioRegistry((scenario,))


def test_invariant_mapping_rejects_malformed_reference() -> None:
    with pytest.raises(ValueError, match="INV-NN"):
        InvariantMapping("not-an-invariant", "An assertion.")


def test_registry_rejects_duplicate_ids() -> None:
    with pytest.raises(ScenarioRegistryError, match="duplicate scenario IDs: F-999"):
        ScenarioRegistry((make_scenario(), make_scenario()))


@pytest.mark.parametrize(
    "factory",
    [
        lambda: ScenarioSpec(
            "bad",
            1,
            "Description",
            "Objective",
            (InvariantMapping("INV-01", "Assertion"),),
            (ExpectedOutcome("outcome", "Description"),),
            ("postgresql",),
            DeterminismMetadata(True, True, "Schedule"),
        ),
        lambda: ScenarioSpec(
            "F-000",
            1,
            "Description",
            "Objective",
            (InvariantMapping("INV-01", "Assertion"),),
            (ExpectedOutcome("outcome", "Description"),),
            ("postgresql",),
            DeterminismMetadata(True, True, "Schedule"),
        ),
        lambda: ScenarioSpec(
            "F-001",
            0,
            "Description",
            "Objective",
            (InvariantMapping("INV-01", "Assertion"),),
            (ExpectedOutcome("outcome", "Description"),),
            ("postgresql",),
            DeterminismMetadata(True, True, "Schedule"),
        ),
        lambda: ScenarioSpec(
            "F-001",
            1,
            "",
            "Objective",
            (InvariantMapping("INV-01", "Assertion"),),
            (ExpectedOutcome("outcome", "Description"),),
            ("postgresql",),
            DeterminismMetadata(True, True, "Schedule"),
        ),
    ],
)
def test_scenario_spec_rejects_malformed_metadata(factory) -> None:
    with pytest.raises(ValueError):
        factory()


def test_scenario_spec_rejects_duplicate_infrastructure() -> None:
    with pytest.raises(ValueError, match="must not contain duplicates"):
        ScenarioSpec(
            "F-001",
            1,
            "Description",
            "Objective",
            (InvariantMapping("INV-01", "Assertion"),),
            (ExpectedOutcome("outcome", "Description"),),
            ("postgresql", "postgresql"),
            DeterminismMetadata(True, True, "Schedule"),
        )


def test_registered_metadata_is_immutable() -> None:
    scenario = get_scenario("F-001")

    with pytest.raises(FrozenInstanceError):
        scenario.objective = "changed"
    with pytest.raises(FrozenInstanceError):
        scenario.invariant_mappings[0].assertion = "changed"

    with pytest.raises(AttributeError):
        scenario.expected_outcomes.append(ExpectedOutcome("new", "new"))


def test_registry_orders_input_without_exposing_mutable_storage() -> None:
    registry = ScenarioRegistry((make_scenario("F-002"), make_scenario("F-001")))

    assert [scenario.scenario_id for scenario in registry.scenarios] == ["F-001", "F-002"]
    assert isinstance(registry.scenarios, tuple)
