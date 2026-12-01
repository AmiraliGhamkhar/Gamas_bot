"""Evidence verification for the booklet pipeline.

The verification system is split into five explicit responsibilities, each with
its own module and its own public entry point:

======================  ==========================================  ==============================
Responsibility          Module                                     Entry point
======================  ==========================================  ==============================
Source evidence         :mod:`.source_evidence`                    :func:`build_source_index`
Terminology             :mod:`.terminology`                        :func:`verify_terminology`
Numeric / factual       :mod:`.numeric`                            :func:`verify_numeric_facts`
Coverage                :mod:`.coverage`                           :func:`verify_coverage`
Semantic                :mod:`.semantic`                           :func:`verify_semantics`
======================  ==========================================  ==============================

:func:`verify_all` runs them together and returns one
:class:`EvidenceVerdict`, so the pipeline can ask every verification question
in a single call.

This package is the new home of the evidence implementation. The historic
module :mod:`gamas_bot.notes_evidence` remains as a **compatibility facade**
that re-exports the same public names, so every existing import keeps
working.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .coverage import CoverageReport, coverage_thresholds, sentence_coverage
from .numeric import SignalAudit, audit_notes
from .quality import (
    MAX_TIP_CHARS,
    MIN_TIP_BASIS_WORDS,
    NoteQualityReport,
    advice_sentences,
    validate_table,
    validate_tip,
)
from .semantic import (
    MIN_CLAIM_SUPPORT,
    MIN_CLAIM_WORDS,
    ClaimEvidence,
    classify_claim_risk,
    evidence_windows,
    prose_claim_evidence,
)
from .signals import (
    STANDARD_EQUIVALENTS,
    UNIT_ALIASES,
    Signal,
    SignalOccurrence,
    TableVerdict,
    content_words,
    extract_number_occurrences,
    extract_number_word_values,
    extract_signals,
    extract_term_occurrences,
    mask_structural,
    split_sentences,
    units_compatible,
)
from .source_evidence import SourceEvidenceIndex, build_source_index

__all__ = [
    # --- signal primitives -------------------------------------------------
    "UNIT_ALIASES",
    "STANDARD_EQUIVALENTS",
    "Signal",
    "SignalOccurrence",
    "TableVerdict",
    "units_compatible",
    "extract_signals",
    "extract_number_occurrences",
    "extract_number_word_values",
    "extract_term_occurrences",
    "mask_structural",
    "content_words",
    "split_sentences",
    # --- source evidence ----------------------------------------------------
    "SourceEvidenceIndex",
    "build_source_index",
    # --- terminology --------------------------------------------------------
    "verify_terminology",
    # --- numeric / factual --------------------------------------------------
    "SignalAudit",
    "audit_notes",
    "verify_numeric_facts",
    # --- coverage -----------------------------------------------------------
    "CoverageReport",
    "coverage_thresholds",
    "sentence_coverage",
    "verify_coverage",
    # --- semantic -----------------------------------------------------------
    "MIN_CLAIM_SUPPORT",
    "MIN_CLAIM_WORDS",
    "ClaimEvidence",
    "classify_claim_risk",
    "evidence_windows",
    "prose_claim_evidence",
    "verify_semantics",
    # --- quality ------------------------------------------------------------
    "MAX_TIP_CHARS",
    "MIN_TIP_BASIS_WORDS",
    "NoteQualityReport",
    "advice_sentences",
    "validate_table",
    "validate_tip",
    # --- combined -----------------------------------------------------------
    "EvidenceVerdict",
    "verify_all",
]


@dataclass(frozen=True, slots=True)
class EvidenceVerdict:
    """The combined result of the five evidence responsibilities."""

    coverage: CoverageReport
    numeric: SignalAudit
    terminology_missing: tuple[str, ...]
    terminology_fabricated: tuple[str, ...]
    unsupported_claims: tuple[str, ...]
    table_issues: tuple[str, ...] = ()
    tip_issues: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        """Whether every responsibility found no defect."""
        return not (
            self.numeric.missing
            or self.numeric.fabricated
            or self.terminology_missing
            or self.terminology_fabricated
            or self.unsupported_claims
            or self.table_issues
            or self.tip_issues
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "coverage": {
                "sentences": self.coverage.sentences,
                "matched": self.coverage.matched,
                "ratio": self.coverage.ratio,
            },
            "numeric": {
                "missing": len(self.numeric.missing),
                "fabricated": len(self.numeric.fabricated),
            },
            "terminology_missing": list(self.terminology_missing),
            "terminology_fabricated": list(self.terminology_fabricated),
            "unsupported_claims": list(self.unsupported_claims),
            "table_issues": list(self.table_issues),
            "tip_issues": list(self.tip_issues),
        }


def verify_terminology(
    source: str,
    notes: object,
    *,
    source_index: SourceEvidenceIndex | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Verify the note's terminology against the source.

    Returns ``(missing, fabricated)``: source terms the notes dropped, and
    note terms that the source never contained (excluding the bounded
    standard-equivalent allowance).
    """
    idx = source_index if source_index is not None else build_source_index(source)
    audit = audit_notes(source, notes, source_index=idx)
    missing = tuple(
        signal.value for signal in audit.missing if signal.kind == "term"
    )
    fabricated = tuple(
        signal.value for signal in audit.fabricated if signal.kind == "term"
    )
    return missing, fabricated


def verify_numeric_facts(
    source: str,
    notes: object,
    *,
    source_index: SourceEvidenceIndex | None = None,
) -> SignalAudit:
    """Verify that the numbers the notes assert match the source exactly."""
    return audit_notes(source, notes, source_index=source_index)


def verify_coverage(
    source: str,
    notes: object,
    *,
    source_index: SourceEvidenceIndex | None = None,
) -> CoverageReport:
    """Verify how much of the source's content reached the notes."""
    return sentence_coverage(source, notes, source_index=source_index)


def verify_semantics(
    source: str,
    notes: object,
    *,
    source_index: SourceEvidenceIndex | None = None,
) -> tuple[ClaimEvidence, ...]:
    """Verify every prose claim in the notes against the source sentences.

    Only *unsupported* claims are returned: an empty tuple means every checked
    sentence found source vocabulary.
    """
    return prose_claim_evidence(source, notes, source_index=source_index)


def verify_all(
    source: str,
    notes: object,
    *,
    source_index: SourceEvidenceIndex | None = None,
) -> EvidenceVerdict:
    """Run all five verification responsibilities and combine their verdicts."""
    idx = source_index if source_index is not None else build_source_index(source)
    audit = audit_notes(source, notes, source_index=idx)
    missing_terms, fabricated_terms = verify_terminology(
        source, notes, source_index=idx
    )
    claims = prose_claim_evidence(source, notes, source_index=idx)
    unsupported = tuple(claim.claim for claim in claims)
    return EvidenceVerdict(
        coverage=sentence_coverage(source, notes, source_index=idx),
        numeric=audit,
        terminology_missing=missing_terms,
        terminology_fabricated=fabricated_terms,
        unsupported_claims=unsupported,
    )
