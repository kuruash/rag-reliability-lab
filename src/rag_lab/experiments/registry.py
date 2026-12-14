"""Validated registry of the controlled reliability experiment scenarios."""

from collections.abc import Iterable

from rag_lab.experiments.types import (
    DeterminismMetadata,
    ExpectedOutcome,
    InvariantMapping,
    ScenarioSpec,
)

VALID_INVARIANT_IDS = frozenset({f"INV-{number:02d}" for number in range(1, 8)})


class ScenarioRegistryError(ValueError):
    """Raised when scenario metadata cannot form a valid registry."""


class UnknownScenarioError(KeyError):
    """Raised when a caller requests an unregistered scenario."""


class ScenarioRegistry:
    """Immutable, deterministically ordered collection of scenario specs."""

    def __init__(self, scenarios: Iterable[ScenarioSpec]) -> None:
        materialized = tuple(scenarios)
        if not all(isinstance(scenario, ScenarioSpec) for scenario in materialized):
            raise ScenarioRegistryError("all registry entries must be ScenarioSpec values")

        scenario_ids = [scenario.scenario_id for scenario in materialized]
        duplicates = sorted(
            scenario_id for scenario_id in set(scenario_ids) if scenario_ids.count(scenario_id) > 1
        )
        if duplicates:
            raise ScenarioRegistryError(f"duplicate scenario IDs: {', '.join(duplicates)}")

        for scenario in materialized:
            invalid_ids = sorted(
                mapping.invariant_id
                for mapping in scenario.invariant_mappings
                if mapping.invariant_id not in VALID_INVARIANT_IDS
            )
            if invalid_ids:
                raise ScenarioRegistryError(
                    f"{scenario.scenario_id} references invalid invariants: "
                    f"{', '.join(invalid_ids)}"
                )

        self._scenarios = tuple(sorted(materialized, key=lambda scenario: scenario.scenario_id))
        self._by_id = {scenario.scenario_id: scenario for scenario in self._scenarios}

    @property
    def scenarios(self) -> tuple[ScenarioSpec, ...]:
        """Return the registered specs in stable scenario-ID order."""

        return self._scenarios

    def list(self) -> tuple[ScenarioSpec, ...]:
        """Return all registered scenarios in stable scenario-ID order."""

        return self._scenarios

    def get(self, scenario_id: str) -> ScenarioSpec:
        """Return one scenario or raise if the ID is not registered."""

        try:
            return self._by_id[scenario_id]
        except KeyError as exc:
            raise UnknownScenarioError(scenario_id) from exc


DEFAULT_SCENARIO_REGISTRY = ScenarioRegistry(
    (
        ScenarioSpec(
            scenario_id="F-001",
            version=1,
            description="Skip obsolete-chunk cleanup after a replacement is published.",
            objective=(
                "Verify that stale physical vectors cannot become stale application evidence."
            ),
            invariant_mappings=(
                InvariantMapping(
                    "INV-02",
                    "Search returns the active replacement and excludes superseded chunks.",
                ),
            ),
            expected_outcomes=(
                ExpectedOutcome(
                    "visibility_preserved",
                    "Superseded vectors may remain physically present but are not returned "
                    "by retrieval.",
                ),
                ExpectedOutcome(
                    "cleanup_is_deferred",
                    "Obsolete-vector cleanup remains independently observable and retryable.",
                ),
            ),
            required_infrastructure=("postgresql", "qdrant"),
            determinism=DeterminismMetadata(
                deterministic=True,
                seed_required=True,
                schedule="Publish replacement, skip cleanup, then perform a validated search.",
            ),
        ),
        ScenarioSpec(
            scenario_id="F-002",
            version=1,
            description="Deliver the same indexing job more than once.",
            objective="Verify that repeated delivery produces one logical indexing outcome.",
            invariant_mappings=(
                InvariantMapping(
                    "INV-03",
                    "Repeated processing does not create duplicate logical chunks.",
                ),
            ),
            expected_outcomes=(
                ExpectedOutcome(
                    "single_logical_index",
                    "Only one logical point exists for each document, version, configuration, "
                    "and chunk.",
                ),
                ExpectedOutcome(
                    "authoritative_state_stable",
                    "Duplicate delivery does not corrupt the document or job lifecycle state.",
                ),
            ),
            required_infrastructure=("minio", "postgresql", "qdrant", "redis"),
            determinism=DeterminismMetadata(
                deterministic=True,
                seed_required=True,
                schedule=(
                    "Process one event, redeliver the same event, then inspect durable state "
                    "and points."
                ),
            ),
        ),
        ScenarioSpec(
            scenario_id="F-003",
            version=1,
            description="Finish an older indexing job after a newer job.",
            objective="Verify monotonic version publication under out-of-order completion.",
            invariant_mappings=(
                InvariantMapping(
                    "INV-01",
                    "An older version cannot replace a newer published active version.",
                ),
            ),
            expected_outcomes=(
                ExpectedOutcome(
                    "newer_version_remains_active",
                    "The newer desired version remains the active version.",
                ),
                ExpectedOutcome(
                    "older_completion_rejected",
                    "The older job cannot overwrite the active-version pointer and becomes "
                    "terminally unsuccessful.",
                ),
            ),
            required_infrastructure=("minio", "postgresql", "qdrant", "redis"),
            determinism=DeterminismMetadata(
                deterministic=True,
                seed_required=True,
                schedule=(
                    "Create two versions, process the newer event first, then process the "
                    "older event."
                ),
            ),
        ),
        ScenarioSpec(
            scenario_id="F-004",
            version=1,
            description="Crash the worker during partial indexing.",
            objective="Verify that incomplete indexing cannot be published and can recover safely.",
            invariant_mappings=(
                InvariantMapping(
                    "INV-04",
                    "An incomplete indexing attempt never becomes active.",
                ),
                InvariantMapping(
                    "INV-07",
                    "The failed job remains observable and retryable or explicitly terminal.",
                ),
            ),
            expected_outcomes=(
                ExpectedOutcome(
                    "no_partial_publication",
                    "The partial attempt remains non-active and does not replace a valid "
                    "active version.",
                ),
                ExpectedOutcome(
                    "recovery_is_safe",
                    "A retry reuses deterministic point identity and completes without "
                    "duplicate logical chunks.",
                ),
            ),
            required_infrastructure=("minio", "postgresql", "qdrant", "redis"),
            determinism=DeterminismMetadata(
                deterministic=True,
                seed_required=True,
                schedule=(
                    "Inject failure after a partial Qdrant write, advance retry eligibility, "
                    "then retry the job."
                ),
            ),
        ),
        ScenarioSpec(
            scenario_id="F-005",
            version=1,
            description="Delete a document during an in-flight retrieval operation.",
            objective="Verify that effective deletion prevents stale evidence from being returned.",
            invariant_mappings=(
                InvariantMapping(
                    "INV-05",
                    "After deletion commits, retrieval does not expose the deleted document.",
                ),
            ),
            expected_outcomes=(
                ExpectedOutcome(
                    "deleted_evidence_rejected",
                    "Final PostgreSQL validation returns no evidence for the deleted document.",
                ),
                ExpectedOutcome(
                    "physical_cleanup_deferred",
                    "Vectors may remain temporarily because physical cleanup is asynchronous.",
                ),
            ),
            required_infrastructure=("postgresql", "qdrant"),
            determinism=DeterminismMetadata(
                deterministic=True,
                seed_required=True,
                schedule=(
                    "Block retrieval after candidate selection, commit deletion, release "
                    "retrieval, then validate."
                ),
            ),
        ),
        ScenarioSpec(
            scenario_id="F-006",
            version=1,
            description="Fail queue publication after the database transaction commits.",
            objective=(
                "Verify that the transactional outbox preserves dispatchability and recovery."
            ),
            invariant_mappings=(
                InvariantMapping(
                    "INV-03",
                    "Duplicate outbox delivery does not create duplicate logical chunks.",
                ),
                InvariantMapping(
                    "INV-07",
                    "A post-commit delivery failure remains observable and recoverable "
                    "through the outbox.",
                ),
            ),
            expected_outcomes=(
                ExpectedOutcome(
                    "outbox_preserved",
                    "The committed outbox event remains unpublished and discoverable after "
                    "the injected failure.",
                ),
                ExpectedOutcome(
                    "later_dispatch_succeeds",
                    "A later dispatch publishes the event and preserves stable event and "
                    "job identity.",
                ),
            ),
            required_infrastructure=("minio", "postgresql", "qdrant", "redis"),
            determinism=DeterminismMetadata(
                deterministic=True,
                seed_required=True,
                schedule=(
                    "Commit upload, fail before or after Redis publication, then run bounded "
                    "dispatch recovery."
                ),
            ),
        ),
    )
)


def list_scenarios() -> tuple[ScenarioSpec, ...]:
    """List the built-in scenarios in deterministic order."""

    return DEFAULT_SCENARIO_REGISTRY.list()


def get_scenario(scenario_id: str) -> ScenarioSpec:
    """Look up one built-in scenario by stable ID."""

    return DEFAULT_SCENARIO_REGISTRY.get(scenario_id)
