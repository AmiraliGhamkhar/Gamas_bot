"""Compatibility helpers for canonical booklet verification and repair.

The verification module owns the single per-booklet repair budget and loop.
This module retains the legacy iterative entry point and source-range assertion.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .coverage import CoverageSummary, build_coverage
from .verification import REPAIRABLE_ISSUE_CODES, actionable_gaps

if TYPE_CHECKING:
    from gamas_bot.document_model import ContentPlan, NormalizedDocument
    from gamas_bot.notes import FailedSection, SectionWriter, StructuredNotes

__all__ = [
    "REPAIRABLE_ISSUE_CODES",
    "actionable_gaps",
    "iterative_repair",
    "require_full_coverage",
    "iterrepair_report",
]


async def iterative_repair(
    notes: "StructuredNotes",
    document: "NormalizedDocument",
    plan: "ContentPlan",
    router: "SectionWriter",
    *,
    allow_repair: bool = True,
    before_verify: Any = None,
    source_text: str | None = None,
) -> "StructuredNotes":
    """Compatibility entry point using the authoritative one-pass repair flow."""
    from .verification import verify_and_repair

    report = getattr(notes, "verification_report", None)
    if report is None or not report.passed:
        notes = await verify_and_repair(
            notes,
            document,
            plan,
            router,
            allow_repair=allow_repair,
            before_verify=before_verify,
        )
    if source_text is not None:
        require_full_coverage(notes, source_text)
    return notes


def require_full_coverage(
    notes: "StructuredNotes",
    source_text: str,
    *,
    label: str = "canonical source",
) -> CoverageSummary:
    """Assert the generated booklet covers every character of ``source_text``."""
    summary = build_coverage(getattr(notes, "input_ranges", ()), len(source_text), label=label)
    summary.assert_complete(label=label)
    return summary


def iterrepair_report(
    notes: "StructuredNotes",
    source_text: str,
    *,
    label: str = "canonical source",
) -> dict[str, Any]:
    """Human/telemetry-friendly summary of the post-repair booklet state."""
    summary = build_coverage(getattr(notes, "input_ranges", ()), len(source_text), label=label)
    failures: tuple["FailedSection", ...] = tuple(getattr(notes, "failed_sections", ()) or ())
    report = getattr(notes, "verification_report", None)
    return {
        "source_length": summary.source_length,
        "covered_length": summary.covered_length,
        "missing_length": summary.missing_length,
        "complete": summary.complete,
        "gaps": [(gap.start, gap.end) for gap in summary.gaps],
        "overlaps": summary.overlaps,
        "duplicates": summary.duplicates,
        "quality_state": getattr(notes, "quality_state", None),
        "repaired": getattr(notes, "quality_state", None) == "REPAIRED",
        "recovered": getattr(notes, "quality_state", None) == "RECOVERED",
        "failed_sections": [
            {
                "topic_id": getattr(failure, "topic_id", None),
                "source_range": (
                    getattr(failure.source_range, "start_offset", None),
                    getattr(failure.source_range, "end_offset", None),
                ),
                "error_type": getattr(failure, "error_type", None),
                "recovered": getattr(failure, "recovered", None),
            }
            for failure in failures
        ],
        "verification_passed": getattr(report, "passed", None),
    }
