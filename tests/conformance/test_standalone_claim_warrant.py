# FILE: tests/conformance/test_standalone_claim_warrant.py
"""Standalone-claim warrant rule (spec/WARRANT.md, "Standalone claims (no premises)").

A claim whose justification path holds nothing but itself is self-grounded only
if provenance.independent is true AND (truth category is conservation_law or
mathematical_identity, OR at least one evidence_id resolves in storage).
Otherwise the status is UNWARRANTED and conditional_assumptions explains the
refusal, naming the claim. Declaring independence is not evidence.

Claims with premises are unaffected: a conclusion that depends on a stated
assumption remains CONDITIONALLY_WARRANTED.
"""
import pytest

from cognitive_harness.model.ko import (
    KnowledgeObject, TruthCategory, Provenance, RelationType, WarrantStatus,
)
from cognitive_harness.storage.inmemory import InMemoryStorage
from cognitive_harness.analysis.warrant_analyzer import WarrantAnalyzer

ALL_CATEGORIES = list(TruthCategory)
SELF_GROUNDED_CATEGORIES = (TruthCategory.CONSERVATION_LAW,
                            TruthCategory.MATHEMATICAL_IDENTITY)
EVIDENCE_STATES = ("none", "dangling", "resolved")


def _standalone(storage, cat, independent, evidence_state):
    evidence_ids = []
    if evidence_state == "dangling":
        evidence_ids = ["ev-missing"]
    elif evidence_state == "resolved":
        evidence_ids = ["ev-ok"]
        storage.add_evidence("ev-ok", "solo", "pass", "measurement",
                             [{"value": 1.0}], source_ko_id="solo")
    storage.create_ko(KnowledgeObject(
        id="solo", title="Standalone claim", truth_category=cat,
        provenance=Provenance(source="src", author="test", independent=independent),
        evidence_ids=evidence_ids,
    ))


def _expected_status(cat, independent, evidence_state):
    resolved = evidence_state == "resolved"
    if independent and (cat in SELF_GROUNDED_CATEGORIES or resolved):
        return WarrantStatus.WARRANTED
    return WarrantStatus.UNWARRANTED


@pytest.mark.parametrize("cat", ALL_CATEGORIES)
@pytest.mark.parametrize("independent", [True, False])
@pytest.mark.parametrize("evidence_state", EVIDENCE_STATES)
def test_standalone_claim_status(cat, independent, evidence_state, storage):
    _standalone(storage, cat, independent, evidence_state)

    result = WarrantAnalyzer(storage).compute_warrant("solo")
    expected = _expected_status(cat, independent, evidence_state)

    assert result.warrant_status == expected, (
        f"cat={cat.value} independent={independent} evidence={evidence_state}: "
        f"got {result.warrant_status.value}, want {expected.value}")

    if expected == WarrantStatus.WARRANTED:
        assert result.dependent_kos == []
    else:
        # The refusal must be explained and must name the claim.
        assert result.conditional_assumptions, "unexplained UNWARRANTED verdict"
        assert any("solo" in c for c in result.conditional_assumptions), \
            f"explanation must name the claim: {result.conditional_assumptions}"
        assert "solo" in result.dependent_kos


@pytest.mark.parametrize("cat", ALL_CATEGORIES)
def test_declared_independence_is_not_evidence(cat, storage):
    """independent=True with a dangling evidence id must not self-ground,
    for every category except conservation_law/mathematical_identity."""
    _standalone(storage, cat, True, "dangling")

    result = WarrantAnalyzer(storage).compute_warrant("solo")

    if cat in SELF_GROUNDED_CATEGORIES:
        assert result.warrant_status == WarrantStatus.WARRANTED
    else:
        assert result.warrant_status == WarrantStatus.UNWARRANTED
        assert result.conditional_assumptions


def test_standalone_claim_without_provenance_is_unwarranted(storage):
    storage.create_ko(KnowledgeObject(
        id="solo", title="Standalone claim",
        truth_category=TruthCategory.MODEL_DERIVED,
    ))

    result = WarrantAnalyzer(storage).compute_warrant("solo")

    assert result.warrant_status == WarrantStatus.UNWARRANTED
    assert any("solo" in c for c in result.conditional_assumptions)


def test_premised_conclusion_on_stated_assumption_stays_conditional(storage):
    """The standalone rule must not touch claims with premises: a conclusion
    that depends on a stated assumption remains CONDITIONALLY_WARRANTED."""
    storage.create_ko(KnowledgeObject(
        id="premise", title="Stated assumption", truth_category=TruthCategory.ASSUMPTION,
        provenance=Provenance(source="src", author="test", independent=False),
    ))
    storage.create_ko(KnowledgeObject(
        id="claim", title="Conclusion", truth_category=TruthCategory.MODEL_DERIVED,
        provenance=Provenance(source="src", author="test", independent=True),
    ))
    storage.create_relation("premise", "claim", RelationType.SUPPORTS)

    result = WarrantAnalyzer(storage).compute_warrant("claim")

    assert result.warrant_status == WarrantStatus.CONDITIONALLY_WARRANTED
    assert any("premise" in c for c in result.conditional_assumptions)


def test_premised_conclusion_without_independent_grounding_stays_unwarranted(storage):
    """A premise that is neither an assumption nor grounded does not become
    conditionally warranted merely because the conclusion is independent."""
    storage.create_ko(KnowledgeObject(
        id="premise", title="Ungrounded observation",
        truth_category=TruthCategory.PHYSICAL_OBSERVATION,
        provenance=Provenance(source="src", author="test", independent=False),
        evidence_ids=["ev-missing"],
    ))
    storage.create_ko(KnowledgeObject(
        id="claim", title="Conclusion", truth_category=TruthCategory.MODEL_DERIVED,
        provenance=Provenance(source="src", author="test", independent=True),
    ))
    storage.create_relation("premise", "claim", RelationType.SUPPORTS)

    result = WarrantAnalyzer(storage).compute_warrant("claim")

    assert result.warrant_status == WarrantStatus.UNWARRANTED