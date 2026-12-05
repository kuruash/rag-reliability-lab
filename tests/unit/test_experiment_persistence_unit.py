from datetime import UTC, datetime
from math import inf, nan

import pytest

from rag_lab.experiments.persistence import (
    RUN_TRANSITIONS,
    ExperimentPersistenceError,
    configuration_hash,
    normalize_json,
)
from rag_lab.models import ExperimentRunStatus


def test_normalize_json_sorts_nested_mapping_keys_and_converts_tuples() -> None:
    value = {"z": ({"b": 2, "a": 1},), "a": [3, 2, 1]}

    assert normalize_json(value) == {"a": [3, 2, 1], "z": [{"a": 1, "b": 2}]}


def test_configuration_hash_is_independent_of_mapping_insertion_order() -> None:
    first = {"b": {"z": 2, "a": 1}, "a": ["one", "two"]}
    second = {"a": ["one", "two"], "b": {"a": 1, "z": 2}}

    assert configuration_hash(first) == configuration_hash(second)


def test_normalize_json_rejects_non_string_keys_and_unsupported_values() -> None:
    with pytest.raises(ExperimentPersistenceError, match="keys must be strings"):
        normalize_json({1: "not a JSON object key"})
    with pytest.raises(ExperimentPersistenceError, match="not JSON-compatible"):
        normalize_json({"value": datetime.now(UTC)})
    with pytest.raises(ExperimentPersistenceError, match="non-finite floats"):
        normalize_json({"value": inf})
    with pytest.raises(ExperimentPersistenceError, match="non-finite floats"):
        normalize_json({"value": nan})


def test_normalize_json_preserves_json_scalar_values() -> None:
    assert normalize_json({"zero": 0, "false": False, "null": None}) == {
        "false": False,
        "null": None,
        "zero": 0,
    }


def test_status_transition_contract_is_explicit_and_terminal_states_are_final() -> None:
    assert RUN_TRANSITIONS[ExperimentRunStatus.PLANNED] == frozenset(
        {
            ExperimentRunStatus.RUNNING,
            ExperimentRunStatus.FAILED,
            ExperimentRunStatus.ABORTED,
        }
    )
    assert RUN_TRANSITIONS[ExperimentRunStatus.RUNNING] == frozenset(
        {
            ExperimentRunStatus.COMPLETED,
            ExperimentRunStatus.FAILED,
            ExperimentRunStatus.ABORTED,
        }
    )
    assert all(
        not RUN_TRANSITIONS[status]
        for status in (
            ExperimentRunStatus.COMPLETED,
            ExperimentRunStatus.FAILED,
            ExperimentRunStatus.ABORTED,
        )
    )
