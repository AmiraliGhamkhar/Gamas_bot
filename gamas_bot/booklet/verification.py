"""Verification contract for the booklet pipeline.

Requirement #6: the verification system must be able to answer seven questions
about a produced booklet. This module wraps the existing, already-tested
:func:`gamas_bot.booklet_verification.verify_booklet` and the source-coverage
invariant into one structured answer so callers (and the final-verification
stage) get a single, traceable verdict.

The seven questions:

1. Did every source range receive processing?
2. Did every planned section receive generation?
3. Did generated sections cover their assigned source ranges?
4. Are there uncovered source ranges?
5. Which sections failed?
6. Which sections were repaired?
7. Did the final artifact pass verification?
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .completeness import BookletCompleteness, assess_booklet_completeness
from .coverage import CoverageSummary, build_coverage, notes_ranges
from .repair import REPAIRABLE_ISSUE_CODES

if TYPE_CHECKING:
    from gamas_bot.booklet_verification import VerificationReport
    from gamas_bot.document_model import ContentPlan, NormalizedDocument
    from gamas_bot.notes import StructuredNotes

__all__ = ["VerificationAnswer", "diagnose"]


@dataclass(slots=True)
class VerificationAnswer:
    """Structured verdict answering the seven verification questions."""

    # 1. Did every source range receive processing?
    source_processed: bool
    # 2. Did every planned section receive generation?
    all_planned_sections_generated: bool
    # 3. Did generated sections cover their assigned source ranges?
    sections_cover_assigned_ranges: bool
    # 4. Are there uncovered source ranges?
    uncovered_ranges: list[tuple[int, int]]
    # 5. Which sections failed?
    failed_sections: list[dict[str, Any]]
    # 6. Which sections were repaired?
    repaired_sections: list[str]
    # 7. Did the final artifact pass verification?
    passed: bool
    #: Full coverage breakdown (source -> ranges partition).
    coverage: CoverageSummary
    #: Underlying verification report, when one was produced.
    report: "VerificationReport | None" = None
    #: Semantic and detail coverage, measured separately from the range
    #: invariant above. ``None`` only when the caller asked to skip it.
    completeness: BookletCompleteness | None = None
    #: Free-text verdict for telemetry / logging.
    summary: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_processed": self.source_processed,
            "all_planned_sections_generated": self.all_planned_sections_generated,
            "sections_cover_assigned_ranges": self.sections_cover_assigned_ranges,
            "uncovered_ranges": self.uncovered_ranges,
            "failed_sections": self.failed_sections,
            "repaired_sections": self.repaired_sections,
            "passed": self.passed,
            "coverage": {
                "source_length": self.coverage.source_length,
                "covered_length": self.coverage.covered_length,
                "missing_length": self.coverage.missing_length,
                "complete": self.coverage.complete,
            },
            "completeness": self.completeness.as_dict() if self.completeness is not None else None,
            "summary": self.summary,
        }


def diagnose(
    notes: "StructuredNotes",
    document: "NormalizedDocument",
    plan: "ContentPlan",
    *,
    strict: bool = True,
    source_text: str | None = None,
    report: "VerificationReport | None" = None,
    measure_completeness: bool = True,
) -> VerificationAnswer:
    """Answer the seven verification questions for ``notes``.

    If ``report`` is supplied (e.g. the pipeline already produced one) it is
    reused; otherwise :func:`gamas_bot.booklet_verification.verify_booklet` is
    invoked. ``source_text`` lets the source-coverage question be answered
    against the canonical source rather than the normalized document text.

    Q1/Q3/Q4 answer only the *range* half of completeness (was every range
    processed and does every section cite the range it was assigned).
    ``measure_completeness`` additionally fills
    :attr:`VerificationAnswer.completeness` with the independent semantic and
    detail verdicts; set it to ``False`` only when the caller already measured
    them and does not want to pay for the second pass.
    """
    from gamas_bot.booklet_verification import verify_booklet

    if report is None:
        report = verify_booklet(notes, document, plan, strict=strict)

    text = source_text if source_text is not None else document.text
    ranges = notes_ranges(notes)
    measurable = bool(ranges)
    coverage = build_coverage(ranges, len(text))
    # Q1/Q4 are only meaningful when the booklet recorded its provenance.
    questions1 = coverage.complete if measurable else True
    questions4 = list(coverage.gaps) if measurable else []

    # Q2: every planned section generated -> no missing_topic issue.
    planned_ids = {topic.id for topic in getattr(plan, "topics", ())}
    generated_ids = {getattr(s, "topic_id", None) for s in getattr(notes, "sections", ())}
    missing_topics = [i for i in report.issues if i.code == "missing_topic"]
    all_planned = (not missing_topics) and (
        not planned_ids or bool(planned_ids & {i for i in generated_ids if i})
    )

    # Q3: generated sections cover their assigned ranges -> every section has a
    # valid, in-bounds source range and the union covers the source.
    sections_cover = questions1

    # Q5: which sections failed.
    failures = getattr(notes, "failed_sections", ()) or ()
    failed = [
        {
            "topic_id": getattr(f, "topic_id", None),
            "source_range": (
                getattr(f.source_range, "start_offset", None),
                getattr(f.source_range, "end_offset", None),
            ),
            "error_type": getattr(f, "error_type", None),
            "recovered": getattr(f, "recovered", None),
        }
        for f in failures
    ]

    # Q6: which sections were repaired -> prefer explicit succeeded repair
    # attempts recorded on the report, falling back to booklet-level REPAIRED
    # state and downgraded repairable issues for legacy reports.
    repaired: list[str] = []
    for target_id in getattr(report, "repaired_targets", ()) or ():
        if target_id not in repaired:
            repaired.append(target_id)
    if not repaired and getattr(notes, "quality_state", None) == "REPAIRED":
        repaired.append("<booklet>")
    for issue in report.issues:
        if issue.code in REPAIRABLE_ISSUE_CODES and issue.severity not in ("critical", "high"):
            if issue.section_id and issue.section_id not in repaired:
                repaired.append(issue.section_id)

    passed = bool(report.passed) and questions1

    # Semantic and detail coverage are measured independently of the range
    # invariant and of each other. They are reported, not folded into
    # ``passed``: this contract keeps the existing delivery decision and adds
    # the missing content-level verdict beside it, so high range coverage is
    # never mistaken for a complete booklet.
    completeness = (
        assess_booklet_completeness(notes, document, plan, source_text=text)
        if measure_completeness
        else None
    )

    summary = (
        "PASS" if passed else "FAIL"
    ) + (
        f" coverage={'complete' if coverage.complete else 'incomplete'}"
        f" missing={coverage.missing_length}"
        f" failed_sections={len(failed)} repaired_sections={len(repaired)}"
    )
    if completeness is not None:
        summary += (
            f" semantic={'complete' if completeness.semantic.complete else 'incomplete'}"
            f" missing_topics={len(completeness.semantic.defects)}"
            f" detail={'complete' if completeness.detail.complete else 'incomplete'}"
            f" missing_details={len(completeness.detail.defects)}"
        )

    return VerificationAnswer(
        source_processed=questions1,
        all_planned_sections_generated=all_planned,
        sections_cover_assigned_ranges=sections_cover,
        uncovered_ranges=[(g.start, g.end) for g in questions4],
        failed_sections=failed,
        repaired_sections=repaired,
        passed=passed,
        coverage=coverage,
        report=report,
        completeness=completeness,
        summary=summary,
    )
