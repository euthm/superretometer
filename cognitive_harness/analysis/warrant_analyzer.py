# FILE: cognitive-harness/analysis/warrant_analyzer.py
"""Warrant Analyzer v0.5 — Structural Epistemic Warrant.

Replaces keyword-based anti-pattern detection with graph-structural analysis.

Core principle: warrant depends on graph structure and provenance independence,
NOT on KO type, labels, names, confidence, or content text.

Every classification must be explainable by returning the relevant graph path
and violated structural condition.
"""
from __future__ import annotations
import logging
from dataclasses import dataclass, field
from cognitive_harness.model.ko import (
    KnowledgeObject, EpistemicStatus, TruthCategory, WarrantStatus,
    AntiPattern, RelationType, JUSTIFICATION_RELATIONS, Dataset,
    DerivationType, AntiPatternDiagnosis,
    JUSTIFICATION_INBOUND, JUSTIFICATION_OUTBOUND, CONTRADICTION_INBOUND,
)
from cognitive_harness.storage.interface import StorageInterface
from cognitive_harness.exceptions import IncompleteEnumerationError

log = logging.getLogger(__name__)


def _normalise_provenance_source(source: str) -> str:
    """Canonicalise a provenance source string for comparison.

    Lowercases, strips surrounding whitespace, and collapses internal
    whitespace runs to a single space. Two transcriptions of the same
    document that differ only in casing or spacing will match.
    """
    return " ".join(source.lower().split())


@dataclass
class IndependenceResult:
    """Result of independence analysis for a set of evidence KOs."""
    evidence_ids: list[str] = field(default_factory=list)
    evidence_count: int = 0
    independent_root_count: int = 0
    root_sets: dict[str, set[str]] = field(default_factory=dict)  # evidence_id -> {root_ko_ids}
    shared_ancestors: dict[str, set[str]] = field(default_factory=dict)  # root_id -> {evidence_ids sharing it}

    def as_response(self) -> dict:
        """Serialize the known evidence roots and their shared ancestors."""
        return {
            "evidence_count": self.evidence_count,
            "independent_root_count": self.independent_root_count,
            "root_sets": {key: sorted(roots) for key, roots in self.root_sets.items()},
            "shared_ancestors": {key: sorted(ids) for key, ids in self.shared_ancestors.items()},
        }


@dataclass
class WarrantResult:
    conclusion_ko_id: str
    warrant_status: WarrantStatus
    supporting_kos: list[str] = field(default_factory=list)
    independent_kos: list[str] = field(default_factory=list)
    dependent_kos: list[str] = field(default_factory=list)
    anti_pattern_diagnoses: list[AntiPatternDiagnosis] = field(default_factory=list)
    conditional_assumptions: list[str] = field(default_factory=list)
    justification_path: list[str] = field(default_factory=list)
    contradicting_kos: list[str] = field(default_factory=list)
    # Independence analysis
    independence: IndependenceResult | None = None
    # Cycles found
    cycles: list[list[str]] = field(default_factory=list)


class WarrantAnalyzer:
    """Computes warrant for conclusions by analyzing the justification graph structure."""

    def __init__(self, storage: StorageInterface):
        self.storage = storage

    # ── Public API ──────────────────────────────────────────────────────

    def compute_warrant(self, conclusion_ko_id: str) -> WarrantResult:
        result = WarrantResult(
            conclusion_ko_id=conclusion_ko_id,
            warrant_status=WarrantStatus.UNRESOLVED,
        )

        conclusion = self.storage.get_ko(conclusion_ko_id)
        if conclusion is None:
            return result

        # 1. Build justification graph (BFS backward)
        path, cycles = self._collect_justification_path(conclusion_ko_id)
        result.supporting_kos = path
        result.justification_path = path
        result.cycles = cycles

        # 2. Structural anti-pattern detection
        diagnoses = self._detect_structural_anti_patterns(conclusion_ko_id, path)
        result.anti_pattern_diagnoses = diagnoses

        # 2b. Check for incoming contradictions
        contradicting = self._find_contradictions(conclusion_ko_id)
        result.contradicting_kos = contradicting

        # 3. Independence analysis for supporting evidence
        indep = self._analyze_independence(path, exclude_ids={conclusion_ko_id})
        result.independence = indep

        # 4. Classify each carrying KO
        independent = []
        dependent = []

        missing_premises: list[str] = []
        for ko_id in path:
            if ko_id == conclusion_ko_id:
                continue
            ko = self.storage.get_ko(ko_id)
            if ko is None:
                dependent.append(ko_id)
                missing_premises.append(ko_id)
                continue

            if self._has_independent_grounding(ko, path):
                independent.append(ko_id)
            elif ko.truth_category == TruthCategory.ASSUMPTION:
                result.conditional_assumptions.append(f"{ko_id}: {ko.title}")
                dependent.append(ko_id)
            elif ko.truth_category == TruthCategory.DOCUMENTED_DECISION:
                # A decision is grounded AS a decision but does not prove physical
                # reality, so it conditions a conclusion rather than grounding it.
                # Counting it as independent let a claim rest on a meeting note.
                result.conditional_assumptions.append(
                    f"{ko_id}: {ko.title} (documented decision, not independent evidence)")
                dependent.append(ko_id)
            else:
                dependent.append(ko_id)

        result.independent_kos = independent
        result.dependent_kos = dependent

        # 4b. If conclusion has no supporting premises, check its own grounding
        has_premises = len(path) > 1
        self_grounding_failed = False
        if not has_premises:
            conc = self.storage.get_ko(conclusion_ko_id)
            if conc is not None:
                self_grounding_ok = (
                    conc.provenance is not None
                    and conc.provenance.independent is True
                )
                # Declaring independence is not evidence: a standalone claim is
                # self-grounded only as a conservation law or mathematical
                # identity, or with at least one evidence record that resolves
                # in storage (spec/WARRANT.md, standalone claims).
                if self_grounding_ok and conc.truth_category not in (
                    TruthCategory.CONSERVATION_LAW,
                    TruthCategory.MATHEMATICAL_IDENTITY,
                ):
                    self_grounding_ok = any(
                        self.storage.get_evidence(ev_id) is not None
                        for ev_id in conc.evidence_ids
                    )
                if not self_grounding_ok:
                    self_grounding_failed = True
                    dependent.append(conclusion_ko_id)
                    result.dependent_kos = dependent
                    result.conditional_assumptions.append(
                        f"{conclusion_ko_id}: {conc.title} has no premises; a standalone claim is "
                        f"self-grounded only with independent provenance and either a "
                        f"conservation_law/mathematical_identity truth category or at least one "
                        f"evidence record resolving in storage; declaring independence is not evidence")

        # 5. Check if all SUPPORTS premises share the same provenance root
        # SUPPORTS is INBOUND: evidence -> SUPPORTS -> conclusion
        # So we look for incoming SUPPORTS edges to the conclusion
        shared_root_weakness = False
        shared_roots: set[str] = set()
        supports_premises: list[str] = []
        if indep:
            incoming_supports = self.storage.get_incoming_relations(
                conclusion_ko_id, frozenset({RelationType.SUPPORTS})
            )
            supports_premises = [
                from_id for from_id, rel_type in incoming_supports
                if from_id in path and from_id != conclusion_ko_id
            ]
            if len(supports_premises) >= 2:
                # Premises that share ANY provenance root are not fully
                # independent of one another. Requiring their root sets to be
                # identical made partial overlap invisible: two premises with
                # roots {R1,R2} and {R1,R3} both rest on R1, yet compared
                # unequal and read as independent evidence. It also meant
                # adding one unrelated upstream node to a single premise could
                # clear a genuine shared-root finding.
                for i in range(len(supports_premises)):
                    roots_i = indep.root_sets.get(supports_premises[i], set())
                    if not roots_i:
                        continue
                    for j in range(i + 1, len(supports_premises)):
                        roots_j = indep.root_sets.get(supports_premises[j], set())
                        overlap = roots_i & roots_j
                        if overlap:
                            shared_root_weakness = True
                            shared_roots |= overlap

        # 6. Determine warrant status
        has_structural_defect = any(
            d.pattern in (AntiPattern.CALIBRATED_TO_CONCLUSION,
                          AntiPattern.TAUTOLOGICAL_VALIDATION,
                          AntiPattern.CIRCULAR_DEPENDENCY,
                          AntiPattern.PHYSICALLY_UNREALIZABLE,
                          AntiPattern.UNSUPPORTED_TRANSFER,
                          AntiPattern.MISSING_INDEPENDENT_VALIDATION)
            for d in diagnoses
        )

        has_cycles = len(cycles) > 0

        # Missing premises (KO referenced but not in storage) are structural defects
        has_missing_premises = len(missing_premises) > 0

        # Contradictions override all other warrant assessments
        has_contradictions = len(contradicting) > 0
        if has_contradictions:
            result.warrant_status = WarrantStatus.UNWARRANTED
            for cid in contradicting:
                cko = self.storage.get_ko(cid)
                label = f"{cid}: {cko.title}" if cko else cid
                result.anti_pattern_diagnoses.append(
                    AntiPatternDiagnosis(
                        pattern=(AntiPattern.PHYSICALLY_UNREALIZABLE
                                 if cko and cko.truth_category == TruthCategory.CONSERVATION_LAW
                                 else AntiPattern.CONTRADICTED),
                        offending_ko_ids=[cid],
                        violated_condition=f"Contradicted by {label}"
                    )
                )

        if has_structural_defect or has_cycles or has_missing_premises or has_contradictions:
            result.warrant_status = WarrantStatus.UNWARRANTED
            if has_missing_premises:
                for mid in missing_premises:
                    result.conditional_assumptions.append(
                        f"Missing premise: {mid} (not found in storage)")
        elif self_grounding_failed:
            # A standalone claim that fails self-grounding is unwarranted even
            # when its truth category would otherwise condition the verdict:
            # an assumption with no premises conditions nothing.
            result.warrant_status = WarrantStatus.UNWARRANTED
        elif dependent and not has_structural_defect:
            # Categories that condition a conclusion rather than ground it:
            # accepting them yields the conclusion, so warrant is conditional.
            conditioning = (TruthCategory.ASSUMPTION, TruthCategory.DOCUMENTED_DECISION)
            all_assumptions = all(
                (self.storage.get_ko(kid) or KnowledgeObject()).truth_category in conditioning
                for kid in dependent
                if self.storage.get_ko(kid)
            )
            # If all dependent KOs are missing from storage, can't classify as assumption
            if not all_assumptions or not any(self.storage.get_ko(kid) for kid in dependent):
                result.warrant_status = WarrantStatus.UNWARRANTED
            elif all_assumptions:
                result.warrant_status = WarrantStatus.CONDITIONALLY_WARRANTED
            else:
                result.warrant_status = WarrantStatus.UNWARRANTED
        elif shared_root_weakness:
            result.warrant_status = WarrantStatus.CONDITIONALLY_WARRANTED
            for r in sorted(shared_roots):
                result.conditional_assumptions.append(
                    f"SUPPORTS premises share provenance root: {r}")
        elif not dependent:
            result.warrant_status = WarrantStatus.WARRANTED
        else:
            result.warrant_status = WarrantStatus.UNWARRANTED

        # Every classification must be explainable. An UNWARRANTED verdict with
        # neither a diagnosis nor a named ungrounded premise is an unexplained
        # refusal, and downstream gates render it as "defects: []".
        if (result.warrant_status == WarrantStatus.UNWARRANTED
                and not result.anti_pattern_diagnoses
                and not result.conditional_assumptions):
            for kid in dependent:
                dko = self.storage.get_ko(kid)
                label = f"{kid}: {dko.title}" if dko else kid
                result.conditional_assumptions.append(
                    f"No independent grounding established for {label}")

        return result

    def detect_all_anti_patterns(self) -> list[AntiPatternDiagnosis]:
        """FULL_REQUIRED: must see every KO. Fails closed if enumeration incomplete."""
        if not self.storage.enumeration_complete:
            raise IncompleteEnumerationError(
                "detect_all_anti_patterns requires complete enumeration. "
                "This storage backend cannot guarantee list_all_kos() returns every KO."
            )
        all_ko_ids = [ko.id for ko in self._iter_all_kos()]
        all_diagnoses: list[AntiPatternDiagnosis] = []

        # Build a constraint index: all KOs that are conservation laws
        constraint_ids = {
            ko.id for ko in self._iter_all_kos()
            if ko.truth_category == TruthCategory.CONSERVATION_LAW
        }

        for ko in self._iter_all_kos():
            # Check TRANSFERRED derivation
            if ko.derivation and ko.derivation.derivation_type == DerivationType.TRANSFERRED:
                d = self._check_unsupported_transfer(ko)
                if d:
                    all_diagnoses.append(d)

            # Check FITTED derivation (calibrated_to_conclusion)
            if ko.derivation and ko.derivation.derivation_type == DerivationType.FITTED:
                d = self._check_calibrated_to_conclusion(ko, ko.id, [ko.id])
                if d:
                    all_diagnoses.append(d)

            # Check VALIDATED derivation (tautological)
            if ko.derivation and ko.derivation.derivation_type == DerivationType.VALIDATED:
                d = self._check_tautological_validation(ko, all_ko_ids)
                if d:
                    all_diagnoses.append(d)

            # Check physically unrealizable (constraint contradiction)
            d = self._check_physically_unrealizable_all(ko, constraint_ids)
            if d:
                all_diagnoses.append(d)

            # NOTE: _check_self_referential_evidence is NOT called here.
            # add_evidence writes claim_id == ko.id for every normally attached
            # piece of evidence, so the check would flag all KOs carrying
            # evidence as CIRCULAR_DEPENDENCY. See Issue #12 item 3.

        return all_diagnoses

    # ── Justification graph traversal with cycle detection (v0.6.4) ────────

    def _collect_justification_path(
        self, ko_id: str,
    ) -> tuple[list[str], list[list[str]]]:
        """Direction-aware BFS through justification relations.
        
        From a conclusion:
        - INBOUND relations (SUPPORTS, VALIDATES): traverse incoming edges
          to find evidence that supports/validates this KO
        - OUTBOUND relations (DEPENDS_ON, DERIVED_FROM, etc.): traverse outgoing
          edges to find prerequisites and sources
        
        Returns (path, cycles_found). Detects direct and indirect cycles.

        Reachability and cycle detection are separate passes. A breadth-first
        sweep cannot maintain a DFS recursion stack, so cycles are reported by
        `_find_cycles_in_path` over the collected node set.
        """
        visited: set[str] = set()
        path: list[str] = []
        queue = [ko_id]

        while queue:
            current = queue.pop(0)
            if current in visited:
                continue
            visited.add(current)
            path.append(current)

            ko = self.storage.get_ko(current)
            if ko is None:
                continue

            # OUTBOUND: follow dependencies and derivations (ko -> prereq/source)
            for rel in ko.relations:
                if rel.type in JUSTIFICATION_OUTBOUND and rel.to not in visited:
                    queue.append(rel.to)

            # INBOUND: follow supporting evidence (evidence -> ko)
            incoming = self.storage.get_incoming_relations(current, JUSTIFICATION_INBOUND)
            for from_id, rel_type in incoming:
                if from_id not in visited:
                    queue.append(from_id)

            # Follow derivation upstream (structured provenance)
            if ko.derivation:
                for up_id in ko.derivation.upstream_ko_ids:
                    if up_id not in visited:
                        queue.append(up_id)

        return path, self._find_cycles_in_path(path)

    def _find_contradictions(self, ko_id: str) -> list[str]:
        """Find KOs that CONTRADICT this KO via incoming CONTRADICTS edges."""
        incoming = self.storage.get_incoming_relations(ko_id, CONTRADICTION_INBOUND)
        return [from_id for from_id, rel_type in incoming]

    # ── Structural anti-pattern detection ───────────────────────────────

    def _detect_structural_anti_patterns(
        self, conclusion_ko_id: str, path: list[str],
    ) -> list[AntiPatternDiagnosis]:
        diagnoses: list[AntiPatternDiagnosis] = []

        for ko_id in path:
            ko = self.storage.get_ko(ko_id)
            if ko is None:
                continue

            # 1. CALIBRATED_TO_CONCLUSION: fitted parameter with no independent test dataset
            if ko.derivation and ko.derivation.derivation_type == DerivationType.FITTED:
                d = self._check_calibrated_to_conclusion(ko, conclusion_ko_id, path)
                if d:
                    diagnoses.append(d)

            # 2. TAUTOLOGICAL_VALIDATION: validator quantities share same derived source
            if ko.derivation and ko.derivation.derivation_type == DerivationType.VALIDATED:
                d = self._check_tautological_validation(ko, path)
                if d:
                    diagnoses.append(d)

            # 3. UNSUPPORTED_TRANSFER: transfer without domain mapping
            if ko.derivation and ko.derivation.derivation_type == DerivationType.TRANSFERRED:
                d = self._check_unsupported_transfer(ko)
                if d:
                    diagnoses.append(d)

        # 4. CIRCULAR_DEPENDENCY: any cycle in justification graph
        cycles = self._find_cycles_in_path(path)
        if cycles:
            for cycle in cycles:
                diagnoses.append(AntiPatternDiagnosis(
                    pattern=AntiPattern.CIRCULAR_DEPENDENCY,
                    offending_ko_ids=cycle,
                    justification_path=cycle,
                    violated_condition=(
                        f"Cycle in justification graph: {' -> '.join(cycle)}"
                    ),
                    resolution_hint="Break the cycle by providing at least one independently sourced premise.",
                ))

        # 5. PHYSICALLY_UNREALIZABLE: KO violates a constraint in the graph
        for ko_id in path:
            ko = self.storage.get_ko(ko_id)
            if ko is None:
                continue
            d = self._check_physically_unrealizable(ko, path)
            if d:
                diagnoses.append(d)

        return diagnoses

    # ── Individual structural checks ────────────────────────────────────

    def _check_calibrated_to_conclusion(
        self, ko: KnowledgeObject, conclusion_ko_id: str, path: list[str],
    ) -> AntiPatternDiagnosis | None:
        """Structural: fitted parameter is calibrated to the conclusion if
        its training or test data traces back to the conclusion itself,
        or if training and test datasets share provenance roots.

        Returns MISSING_INDEPENDENT_VALIDATION when the parameter lacks
        a hold-out split or has unregistered/untraceable datasets — these
        block warrant but are distinct from circularity.

        The circularity checks run first: a parameter trained on the
        conclusion (or with a test set derived from it) is fundamentally
        circular regardless of whether it has a hold-out split.
        """
        if not ko.derivation:
            return None

        training_id = ko.derivation.training_dataset_id
        test_id = ko.derivation.test_dataset_id

        # Resolve datasets early — needed for all checks below
        train_ds = self.storage.get_dataset(training_id)
        test_ds = self.storage.get_dataset(test_id) if test_id else None
        train_errors: list[str] = []
        test_errors: list[str] = []
        train_ko_ids, train_roots = self._trace_upstream(
            start_dataset=train_ds, lineage_errors=train_errors,
        )
        test_ko_ids, test_roots = self._trace_upstream(
            start_dataset=test_ds, lineage_errors=test_errors,
        )

        # --- 0. Circularity checks (CALIBRATED_TO_CONCLUSION) ---
        # Training dataset traces back to the conclusion.
        if train_ds:
            if conclusion_ko_id in train_ko_ids:
                return AntiPatternDiagnosis(
                    pattern=AntiPattern.CALIBRATED_TO_CONCLUSION,
                    offending_ko_ids=[ko.id, conclusion_ko_id],
                    justification_path=[ko.id, conclusion_ko_id],
                    violated_condition=(
                        f"Training dataset for {ko.id} traces back to conclusion "
                        f"{conclusion_ko_id}. Parameter was fitted on data derived "
                        f"from the claim it is supposed to support."
                    ),
                    resolution_hint="Fit the parameter on independent observations, not on the conclusion or data derived from it.",
                )

        # Test dataset traces back to the conclusion — equally circular.
        if test_ds:
            if conclusion_ko_id in test_ko_ids:
                return AntiPatternDiagnosis(
                    pattern=AntiPattern.CALIBRATED_TO_CONCLUSION,
                    offending_ko_ids=[ko.id, conclusion_ko_id],
                    justification_path=[ko.id, conclusion_ko_id],
                    violated_condition=(
                        f"Test dataset for {ko.id} traces back to conclusion "
                        f"{conclusion_ko_id}. Validation is circular: the test "
                        f"data is derived from the claim being tested."
                    ),
                    resolution_hint="Use a test dataset from independent observations, not derived from the conclusion.",
                )

        # --- 1. Missing independent validation (MISSING_INDEPENDENT_VALIDATION) ---
        # No test dataset at all
        if not test_id:
            return AntiPatternDiagnosis(
                pattern=AntiPattern.MISSING_INDEPENDENT_VALIDATION,
                offending_ko_ids=[ko.id],
                justification_path=[ko.id],
                violated_condition="Fitted parameter has no independent test dataset.",
                resolution_hint="Add a test dataset that is disjoint from the training dataset.",
            )

        # Test dataset referenced but not found
        if test_ds is None:
            return AntiPatternDiagnosis(
                pattern=AntiPattern.MISSING_INDEPENDENT_VALIDATION,
                offending_ko_ids=[ko.id],
                justification_path=[ko.id],
                violated_condition="Test dataset not found in storage.",
                resolution_hint="Register the test dataset.",
            )

        # Training dataset not found
        if train_ds is None:
            return AntiPatternDiagnosis(
                pattern=AntiPattern.MISSING_INDEPENDENT_VALIDATION,
                offending_ko_ids=[ko.id],
                justification_path=[ko.id],
                violated_condition="Training dataset not found in storage.",
                resolution_hint="Register the training dataset.",
            )

        # A known branch cannot establish independence for unresolved branches.
        if train_errors or test_errors or not train_roots or not test_roots:
            missing = [
                name for name, roots in (("training", train_roots), ("test", test_roots))
                if not roots
            ]
            failures = ([f"training: {error}" for error in train_errors]
                        + [f"test: {error}" for error in test_errors])
            failures.extend(f"{name}: no provenance roots" for name in missing)
            return AntiPatternDiagnosis(
                pattern=AntiPattern.MISSING_INDEPENDENT_VALIDATION,
                offending_ko_ids=[ko.id],
                violated_condition=(
                    f"Dataset lineage is incomplete: {'; '.join(failures)}. "
                    f"Independence of the train/test split cannot be established."
                ),
                resolution_hint=(
                    "Give each dataset a source_ko_id (or derived_from_dataset_ids) "
                    "so its provenance roots can be compared."
                ),
            )

        # --- 2. Train/test provenance root overlap (CALIBRATED_TO_CONCLUSION) ---
        shared = train_roots & test_roots
        if shared:
            return AntiPatternDiagnosis(
                pattern=AntiPattern.CALIBRATED_TO_CONCLUSION,
                offending_ko_ids=[ko.id],
                shared_roots=list(shared),
                violated_condition=(
                    f"Training and test datasets share provenance roots: {shared}. "
                    f"Parameter was fitted and tested on overlapping observations."
                ),
                resolution_hint="Use a test dataset with disjoint provenance roots from the training set.",
            )

        return None  # Genuinely independent training/test split

    def _check_tautological_validation(
        self, ko: KnowledgeObject, path: list[str],
    ) -> AntiPatternDiagnosis | None:
        """Structural: a validation is tautological if all quantities it compares
        ultimately derive from the same source KO.
        """
        if not ko.derivation:
            return None

        upstream_ids = ko.derivation.upstream_ko_ids
        if not upstream_ids:
            return None

        # Trace all upstream KOs to their provenance roots
        all_roots: set[str] = set()
        root_map: dict[str, set[str]] = {}
        for up_id in upstream_ids:
            roots = self._trace_provenance_roots(up_id)
            root_map[up_id] = roots
            all_roots |= roots

        # If all upstream quantities trace to the same single root, it's tautological
        if len(all_roots) == 1:
            single_root = list(all_roots)[0]
            return AntiPatternDiagnosis(
                pattern=AntiPattern.TAUTOLOGICAL_VALIDATION,
                offending_ko_ids=[ko.id] + upstream_ids,
                justification_path=upstream_ids,
                shared_roots=[single_root],
                violated_condition=(
                    f"All validated quantities trace to a single source: {single_root}. "
                    f"This is an identity check, not an independent measurement."
                ),
                resolution_hint="Include at least one quantity measured or derived from an independent source.",
            )

        # If any pair of upstream quantities share all their roots
        root_pairs = list(root_map.items())
        for i in range(len(root_pairs)):
            for j in range(i + 1, len(root_pairs)):
                id_a, roots_a = root_pairs[i]
                id_b, roots_b = root_pairs[j]
                if roots_a and roots_b and roots_a == roots_b:
                    return AntiPatternDiagnosis(
                        pattern=AntiPattern.TAUTOLOGICAL_VALIDATION,
                        offending_ko_ids=[ko.id, id_a, id_b],
                        justification_path=[id_a, id_b],
                        shared_roots=list(roots_a),
                        violated_condition=(
                            f"Quantities {id_a} and {id_b} share identical provenance roots: {roots_a}. "
                            f"Comparing them is a tautological check."
                        ),
                        resolution_hint="Compare quantities derived from different provenance roots.",
                    )

        return None

    def _check_unsupported_transfer(
        self, ko: KnowledgeObject,
    ) -> AntiPatternDiagnosis | None:
        """Structural: a cross-domain transfer requires an explicit DomainMapping KO
        in the graph that justifies the transfer.
        """
        if not ko.derivation:
            return None
        if ko.derivation.derivation_type != DerivationType.TRANSFERRED:
            return None

        mapping_id = ko.derivation.domain_mapping_ko_id

        if not mapping_id:
            # No domain mapping provided
            src_id = ko.derivation.domain_source_ko_id
            return AntiPatternDiagnosis(
                pattern=AntiPattern.UNSUPPORTED_TRANSFER,
                offending_ko_ids=[ko.id] + ([src_id] if src_id else []),
                violated_condition=(
                    f"KO {ko.id} was transferred from domain source {src_id or 'unknown'} "
                    f"but no domain mapping KO justifies the transfer."
                ),
                resolution_hint=(
                    "Create a DomainMapping KO with EQUIVALENT_TO relations "
                    "connecting source and target domains, including assumptions and invariants."
                ),
            )

        # Domain mapping exists — verify it is properly structured
        mapping_ko = self.storage.get_ko(mapping_id)
        if mapping_ko is None:
            return AntiPatternDiagnosis(
                pattern=AntiPattern.UNSUPPORTED_TRANSFER,
                offending_ko_ids=[ko.id],
                violated_condition=f"Domain mapping KO {mapping_id} not found in storage.",
                resolution_hint="Create the referenced DomainMapping KO.",
            )

        # Check that the mapping has upstream evidence (assumptions with provenance)
        if mapping_ko.derivation and mapping_ko.derivation.upstream_ko_ids:
            return None  # Mapping has structural support

        # Mapping exists but has no structural support — conditional
        return AntiPatternDiagnosis(
            pattern=AntiPattern.UNSUPPORTED_TRANSFER,
            offending_ko_ids=[ko.id, mapping_id],
            violated_condition=(
                f"Domain mapping KO {mapping_id} exists but has no upstream evidence."
            ),
            resolution_hint="Add assumptions or invariants to the domain mapping with independent provenance.",
        )

    def _check_physically_unrealizable(
        self, ko: KnowledgeObject, path: list[str],
    ) -> AntiPatternDiagnosis | None:
        """Structural: check if a KO is contradicted by a constraint KO in the graph.
        A constraint KO with type=CONSTRAINT and truth_category=CONSERVATION_LAW
        that CONTRADICTS this KO indicates physical unrealizability.
        """
        for rel in ko.relations:
            if rel.type == RelationType.CONTRADICTS:
                # This KO contradicts something — check if that something is a constraint
                other = self.storage.get_ko(rel.to)
                if other and other.truth_category == TruthCategory.CONSERVATION_LAW:
                    return AntiPatternDiagnosis(
                        pattern=AntiPattern.PHYSICALLY_UNREALIZABLE,
                        offending_ko_ids=[ko.id, other.id],
                        violated_condition=(
                            f"KO {ko.id} contradicts conservation law/constraint {other.id}: {other.title}"
                        ),
                        resolution_hint="Correct the model to satisfy the physical constraint.",
                    )

        # Also check: is this KO contradicted by a constraint?
        for pid in path:
            if pid == ko.id:
                continue
            other = self.storage.get_ko(pid)
            if other is None:
                continue
            for rel in other.relations:
                if rel.type == RelationType.CONTRADICTS and rel.to == ko.id:
                    if other.truth_category == TruthCategory.CONSERVATION_LAW:
                        return AntiPatternDiagnosis(
                            pattern=AntiPattern.PHYSICALLY_UNREALIZABLE,
                            offending_ko_ids=[other.id, ko.id],
                            violated_condition=(
                                f"Constraint {other.id} ({other.title}) contradicts {ko.id}."
                            ),
                            resolution_hint="Resolve the contradiction with the physical constraint.",
                        )

        return None

    def _check_physically_unrealizable_all(
        self, ko: KnowledgeObject, constraint_ids: set[str],
    ) -> AntiPatternDiagnosis | None:
        """Check if a KO contradicts a conservation law (all-KOs variant)."""
        for rel in ko.relations:
            if rel.type == RelationType.CONTRADICTS:
                other = self.storage.get_ko(rel.to)
                if other and other.truth_category == TruthCategory.CONSERVATION_LAW:
                    return AntiPatternDiagnosis(
                        pattern=AntiPattern.PHYSICALLY_UNREALIZABLE,
                        offending_ko_ids=[ko.id, other.id],
                        violated_condition=(
                            f"KO {ko.id} contradicts conservation law/constraint {other.id}: {other.title}"
                        ),
                        resolution_hint="Correct the model to satisfy the physical constraint.",
                    )

        # Check if this KO is contradicted by a constraint
        for cid in constraint_ids:
            if cid == ko.id:
                continue
            other = self.storage.get_ko(cid)
            if other is None:
                continue
            for rel in other.relations:
                if rel.type == RelationType.CONTRADICTS and rel.to == ko.id:
                    return AntiPatternDiagnosis(
                        pattern=AntiPattern.PHYSICALLY_UNREALIZABLE,
                        offending_ko_ids=[other.id, ko.id],
                        violated_condition=(
                            f"Constraint {other.id} ({other.title}) contradicts {ko.id}."
                        ),
                        resolution_hint="Resolve the contradiction with the physical constraint.",
                    )

        return None

    def _check_self_referential_evidence(
        self, ko: KnowledgeObject,
    ) -> AntiPatternDiagnosis | None:
        """Check if any evidence for this KO has claim_id == ko.id (self-referential).

        NOTE (unresolved, see CH-EVIDENCE-SEMANTICS): this condition and
        `StorageInterface.add_evidence` encode contradictory conventions.
        `add_evidence(ev_id, claim_id, ...)` appends ev_id to claim_id's
        `evidence_ids`, so every normally attached record satisfies
        `claim_id == ko.id` and is reported here as CIRCULAR_DEPENDENCY.
        The condition is left as-is because changing it would invert the
        documented behaviour in tests/adversarial/test_v05.py::test_circular;
        resolving it is a spec decision, not a local fix. This is also why the
        check must not be wired into `compute_warrant`.
        """
        for ev_id in ko.evidence_ids:
            ev = self.storage.get_evidence(ev_id)
            if ev and ev.get("claim_id") == ko.id:
                return AntiPatternDiagnosis(
                    pattern=AntiPattern.CIRCULAR_DEPENDENCY,
                    offending_ko_ids=[ko.id],
                    justification_path=[ko.id],
                    violated_condition=(
                        f"KO {ko.id} cites evidence {ev_id} with claim_id == {ko.id} "
                        f"(self-referential evidence)."
                    ),
                    resolution_hint="Evidence must reference an independent claim, not the KO itself.",
                )
        return None

    def _find_cycles_in_path(self, path: list[str]) -> list[list[str]]:
        """Detect cycles in the justification graph using DFS.
        
        Direction-aware: follows outbound justification edges from each node,
        and also follows inbound edges in reverse (if A SUPPORTS B and B SUPPORTS A,
        that's a cycle).
        """
        # Build adjacency: for each KO, which KOs does the justification chain follow?
        adj: dict[str, list[str]] = {}
        for ko_id in path:
            ko = self.storage.get_ko(ko_id)
            if ko is None:
                adj[ko_id] = []
                continue
            neighbors = []
            # Outbound: dependencies and derivations
            if ko is not None:
                for rel in ko.relations:
                    if rel.type in JUSTIFICATION_OUTBOUND and rel.to in path:
                        neighbors.append(rel.to)
            # Inbound: supporting evidence (these are incoming edges)
            incoming = self.storage.get_incoming_relations(ko_id, JUSTIFICATION_INBOUND)
            for from_id, rel_type in incoming:
                if from_id in path:
                    neighbors.append(from_id)
            # Derivation upstream
            if ko and ko.derivation:
                for up_id in ko.derivation.upstream_ko_ids:
                    if up_id in path:
                        neighbors.append(up_id)
            adj[ko_id] = neighbors

        # DFS cycle detection
        WHITE, GRAY, BLACK = 0, 1, 2
        color = {nid: WHITE for nid in path}
        cycles: list[list[str]] = []
        stack_path: list[str] = []

        # Iterative DFS. Graph depth is an input, so recursion depth must not
        # be: a deep-but-acyclic justification chain is a valid graph and must
        # not raise RecursionError instead of returning a warrant.
        for start in path:
            if color.get(start) != WHITE:
                continue
            # Each frame is (node, index of next neighbour to visit).
            stack: list[list] = [[start, 0]]
            color[start] = GRAY
            stack_path.append(start)

            while stack:
                node, idx = stack[-1]
                neighbours = adj.get(node, [])
                if idx >= len(neighbours):
                    stack.pop()
                    stack_path.pop()
                    color[node] = BLACK
                    continue
                stack[-1][1] += 1
                nb = neighbours[idx]
                if color.get(nb) == GRAY:
                    ci = stack_path.index(nb)
                    cycles.append(stack_path[ci:] + [nb])
                elif color.get(nb) == WHITE:
                    color[nb] = GRAY
                    stack_path.append(nb)
                    stack.append([nb, 0])

        return cycles

    # ── Independence analysis ───────────────────────────────────────────

    def _analyze_independence(
        self, path: list[str], exclude_ids: set[str] | None = None,
    ) -> IndependenceResult:
        """Compute independent provenance roots for every supporting evidence item.
        Evidence count is not source count.

        exclude_ids: KO IDs to exclude from root counting (typically the conclusion itself).
        """
        excl = exclude_ids or set()
        evidence_only = [kid for kid in path if kid not in excl]
        result = IndependenceResult(evidence_ids=evidence_only)

        # For each KO in the path, find its provenance roots
        root_sets: dict[str, set[str]] = {}
        for ko_id in path:
            roots = self._trace_provenance_roots(ko_id)
            root_sets[ko_id] = roots

        result.root_sets = root_sets

        # Count distinct individual provenance roots from evidence KOs only
        all_roots: set[str] = set()
        for ko_id in evidence_only:
            all_roots |= root_sets.get(ko_id, set())

        result.evidence_count = len(evidence_only)
        result.independent_root_count = len(all_roots)

        # Find shared ancestors
        shared: dict[str, set[str]] = {}
        for ko_id, roots in root_sets.items():
            for root in roots:
                if root not in shared:
                    shared[root] = set()
                shared[root].add(ko_id)

        # Only report roots shared by multiple KOs
        result.shared_ancestors = {
            r: kos for r, kos in shared.items() if len(kos) > 1
        }

        return result

    def _trace_upstream(
        self, *, start_ko_id: str | None = None, start_dataset: 'Dataset | None' = None,
        lineage_errors: list[str] | None = None,
    ) -> tuple[set[str], set[str]]:
        """Unified upstream traversal over KOs and datasets.

        Returns ``(visited_ko_ids, provenance_roots)``:
        - ``visited_ko_ids``: every KO ID encountered during traversal
        - ``provenance_roots``: canonicalised source strings of leaf KOs

        Follows the same edges as the old ``_trace_provenance_roots``:
        DERIVED_FROM / TRANSFERRED_FROM relations, ``derivation.upstream_ko_ids``,
        dataset ``source_ko_id``, ``derived_from_dataset_ids``, and the
        training/test dataset links on fitted parameters.

        Uses shared ``visited`` sets for KOs and datasets to prevent
        infinite loops on cyclic graphs.

        Optional ``lineage_errors`` records incomplete lineage: root comparison
        alone cannot distinguish a complete graph from a valid branch alongside
        an unresolved branch.
        """
        visited_ko: set[str] = set()
        visited_ds: set[str] = set()
        roots: set[str] = set()

        # Seed the queue with KOs and datasets
        ko_queue: list[str] = []
        ds_queue: list['Dataset'] = []

        if start_ko_id is not None:
            ko_queue.append(start_ko_id)
        if start_dataset is not None:
            ds_queue.append(start_dataset)

        while ko_queue or ds_queue:
            # ── Process KOs ────────────────────────────────────────
            while ko_queue:
                ko_id = ko_queue.pop(0)
                if ko_id in visited_ko:
                    continue
                visited_ko.add(ko_id)

                ko = self.storage.get_ko(ko_id)
                if ko is None:
                    if lineage_errors is not None:
                        lineage_errors.append(f"source KO {ko_id!r} not found")
                    # Missing KO is a leaf — add id as fallback root
                    roots.add(ko_id)
                    continue

                has_upstream = False

                # Follow derivation.upstream_ko_ids
                if ko.derivation:
                    for up_id in ko.derivation.upstream_ko_ids:
                        has_upstream = True
                        if up_id not in visited_ko:
                            ko_queue.append(up_id)

                    # Follow dataset links (training and test)
                    for ds_field in (ko.derivation.training_dataset_id,
                                     ko.derivation.test_dataset_id):
                        if ds_field:
                            ds = self.storage.get_dataset(ds_field)
                            if ds and (lineage_errors is not None or ds.source_ko_id or ds.derived_from_dataset_ids):
                                has_upstream = True
                                ds_queue.append(ds)
                            elif ds is None and lineage_errors is not None:
                                lineage_errors.append(f"dataset {ds_field!r} not found")

                # Follow DERIVED_FROM / TRANSFERRED_FROM relations
                for rel in ko.relations:
                    if rel.type in (RelationType.DERIVED_FROM,
                                    RelationType.TRANSFERRED_FROM):
                        has_upstream = True
                        if rel.to not in visited_ko:
                            ko_queue.append(rel.to)

                # Leaf KO: collect provenance root
                if not has_upstream:
                    if ko.provenance and ko.provenance.source:
                        source = _normalise_provenance_source(ko.provenance.source)
                        if not source and lineage_errors is not None:
                            lineage_errors.append(f"source KO {ko_id!r} has a blank source label")
                        roots.add(source)
                    else:
                        if lineage_errors is not None:
                            lineage_errors.append(f"source KO {ko_id!r} has no source label")
                        roots.add(ko_id)

            # ── Process datasets ───────────────────────────────────
            while ds_queue:
                ds = ds_queue.pop(0)
                if ds.id in visited_ds:
                    continue
                visited_ds.add(ds.id)

                if not ds.source_ko_id and not ds.derived_from_dataset_ids:
                    if lineage_errors is not None:
                        lineage_errors.append(f"dataset {ds.id!r} has no lineage")

                if ds.source_ko_id and ds.source_ko_id not in visited_ko:
                    ko_queue.append(ds.source_ko_id)

                for parent_id in ds.derived_from_dataset_ids:
                    if parent_id not in visited_ds:
                        parent_ds = self.storage.get_dataset(parent_id)
                        if parent_ds:
                            ds_queue.append(parent_ds)
                        elif lineage_errors is not None:
                            lineage_errors.append(f"parent dataset {parent_id!r} not found")

        return visited_ko, roots

    def _trace_provenance_roots(self, ko_id: str) -> set[str]:
        """Trace a KO back to its ultimate provenance roots.

        Roots are leaf KOs with no further upstream derivation. A leaf
        root is canonicalised to its declared ``provenance.source`` so
        that two premises transcribed from the same document collapse to
        a single root.  If a leaf has no provenance (or an empty source),
        its KO id is used as a fallback.
        """
        _, roots = self._trace_upstream(start_ko_id=ko_id)
        return roots

    def _trace_dataset_roots(self, dataset: 'Dataset') -> set[str]:
        """Trace a dataset back to its ultimate provenance roots."""
        _, roots = self._trace_upstream(start_dataset=dataset)
        return roots

    def _dataset_lineage_ko_ids(self, dataset: 'Dataset') -> set[str]:
        """Collect all KO IDs reachable from a dataset through its lineage.

        Walks source_ko_id and derived_from_dataset_ids, collecting every
        KO ID encountered (including intermediate KOs and the final source).
        Used to check whether a dataset traces back to the conclusion KO.
        """
        ko_ids, _ = self._trace_upstream(start_dataset=dataset)
        return ko_ids

    # ── Independent grounding check ─────────────────────────────────────

    def _has_independent_grounding(
        self, ko: KnowledgeObject, path: list[str],
    ) -> bool:
        """Check if a KO has independent structural grounding.
        Does NOT use truth category alone — uses graph structure.

        ``independent=None`` (unspecified) is treated as unresolved: the
        KO cannot ground a conclusion until independence is asserted.
        """
        if ko.provenance is None or ko.provenance.independent is not True:
            return False

        # Conservation laws and mathematical identities are always grounded
        if ko.truth_category in (TruthCategory.CONSERVATION_LAW, TruthCategory.MATHEMATICAL_IDENTITY):
            return True

        # Fitted parameters: must have independent test dataset
        if ko.derivation and ko.derivation.derivation_type == DerivationType.FITTED:
            # Classification and diagnosis must agree: an invalid fit must
            # not appear in independent_kos even if warrant is already blocked.
            conclusion_id = path[0] if path else ko.id
            return self._check_calibrated_to_conclusion(ko, conclusion_id, path) is None

        # Transferred: must have domain mapping
        if ko.derivation and ko.derivation.derivation_type == DerivationType.TRANSFERRED:
            return bool(ko.derivation.domain_mapping_ko_id)

        # Physical observations: must have evidence that actually exists
        if ko.truth_category == TruthCategory.PHYSICAL_OBSERVATION:
            if not ko.evidence_ids:
                return False
            return any(
                self.storage.get_evidence(ev_id) is not None
                for ev_id in ko.evidence_ids
            )

        # Sourced material data: must have non-system source
        if ko.truth_category == TruthCategory.SOURCED_MATERIAL_DATA:
            return ko.provenance.source != "system"

        # Validation results: check for tautology
        if ko.derivation and ko.derivation.derivation_type == DerivationType.VALIDATED:
            upstream = ko.derivation.upstream_ko_ids
            if len(upstream) < 2:
                return False
            # A validation is grounded only if at least one pair of the
            # compared quantities is genuinely independent, which means
            # disjoint provenance roots — the same criterion the FITTED branch
            # above applies to a train/test split. Inequality of the first two
            # root sets was weaker in two ways: it accepted sets that merely
            # differed while overlapping ({R} vs {R,S} compared unequal and
            # passed), and it ignored every upstream quantity after the second.
            root_sets = [self._trace_provenance_roots(up_id) for up_id in upstream]
            for i in range(len(root_sets)):
                if not root_sets[i]:
                    continue
                for j in range(i + 1, len(root_sets)):
                    if root_sets[j] and not (root_sets[i] & root_sets[j]):
                        return True
            return False

        # Model-derived: must have upstream derivation
        if ko.derivation and ko.derivation.derivation_type == DerivationType.MODELED:
            return len(ko.derivation.upstream_ko_ids) > 0

        # Default: has independent provenance
        return ko.provenance.independent

    # ── Helpers ─────────────────────────────────────────────────────────

    def _iter_all_kos(self):
        """Iterate all KOs via the public storage interface.

        Uses list_all_kos() (v0.6.3+).  Callers must not reach into
        internal storage details like _kos.
        """
        yield from self.storage.list_all_kos()
