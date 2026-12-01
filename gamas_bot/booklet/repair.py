"""Bounded iterative repair for the booklet pipeline.

The single-pass repair inside :func:`gamas_bot.booklet_verification.verify_and_repair`
already visits every identified node once. This module adds the *loop* the
pipeline requires (requirement: do not stop after a fixed number of gaps if
additional gaps remain)::

    generate  ->  verify  ->  find gaps  ->  repair gaps
             ->  verify   ->  find gaps  ->  repair gaps  ->  ...

The loop is bounded by :data:`MAX_REPAIR_ROUNDS` (a hard safety limit that
prevents infinite loops) and by the configured :data:`DEFAULT_REPAIR_ROUNDS`.
Each round repairs *all* currently actionable gaps (the underlying repair pass
is all-targets), not merely the first few.

If, after the rounds are exhausted, the canonical source is still not fully
covered, :func:`require_full_coverage` fails *explicitly* rather than silently
delivering an apparently complete booklet.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .coverage import (
    CoverageSummary,
    build_coverage,
)

if TYPE_CHECKING:
    from gamas_bot.booklet_verification import VerificationReport
    from gamas_bot.notes import FailedSection, StructuredNotes
    from gamas_bot.notes import SectionWriter as _SectionWriter
    from gamas_bot.document_model import ContentPlan, NormalizedDocument

__all__ = [
    "DEFAULT_REPAIR_ROUNDS",
    "REPAIRABLE_ISSUE_CODES",
    "actionable_gaps",
    "iterative_repair",
    "require_full_coverage",
    "iterrepair_report",
]

#: Default number of repair rounds when a caller does not specify one. Kept
#: well below :data:`MAX_REPAIR_ROUNDS` so normal booklets converge quickly.
DEFAULT_REPAIR_ROUNDS = 4

#: Issue codes that represent actionable, repairable gaps (coverage or factual).
#: Mirrors ``_REPAIRABLE`` in ``booklet_verification`` plus the coverage codes
#: that the repair pass can restore from quoted source items.
REPAIRABLE_ISSUE_CODES = frozenset(
    {
        "number_mismatch",
        "unit_mismatch",
        "date_mismatch",
        "unsupported_term",
        "unsupported_claim",
        "missing_number",
        "missing_date",
        "missing_term",
        "missing_topic",
        "missing_source_block",
        "missing_dimension",
    }
)


def actionable_gaps(report: "VerificationReport | None") -> bool:
    """Return whether ``report`` still contains repairable coverage/factual gaps."""
    if report is None or report.passed:
        return False
    return any(
        issue.code in REPAIRABLE_ISSUE_CODES or issue.code.startswith("missing_")
        for issue in report.issues
    )


def _clamp_rounds(max_repair_rounds: int | None) -> int:
    # ``MAX_REPAIR_ROUNDS`` lives on the verification module (single source of
    # truth). It is imported lazily so this package never imports
    # ``gamas_bot.notes`` at module level.
    from gamas_bot.booklet_verification import MAX_REPAIR_ROUNDS

    if max_repair_rounds is None:
        return DEFAULT_REPAIR_ROUNDS
    return max(1, min(int(max_repair_rounds), MAX_REPAIR_ROUNDS))


async def iterative_repair(
    notes: "StructuredNotes",
    document: "NormalizedDocument",
    plan: "ContentPlan",
    router: "_SectionWriter",
    *,
    max_repair_rounds: int | None = None,
    allow_repair: bool = True,
    before_verify: Any = None,
    source_text: str | None = None,
) -> "StructuredNotes":
    """Iteratively verify and repair until no actionable gaps remain or rounds end.

    Each round calls :func:`gamas_bot.booklet_verification.verify_and_repair`,
    which itself repairs *every* identified node in that round. The loop keeps
    going while the verification report still reports actionable gaps and the
    round budget (bounded by :data:`MAX_REPAIR_ROUNDS`) is not exhausted.

    When ``source_text`` is supplied, the function additionally enforces the
    source-coverage invariant and raises :class:`SourceCoverageError` if the
    canonical source is still not fully covered -- an explicit failure instead
    of a silently truncated booklet.
    """
    from gamas_bot.booklet_verification import verify_and_repair

    rounds = _clamp_rounds(max_repair_rounds)
    current = notes
    report = getattr(current, "verification_report", None)
    for index in range(rounds):
        if not actionable_gaps(report):
            break
        current = await verify_and_repair(
            current,
            document,
            plan,
            router,
            allow_repair=allow_repair,
            before_verify=before_verify if index == 0 else None,
        )
        report = getattr(current, "verification_report", None)
        if not actionable_gaps(report):
            break
    if source_text is not None:
        require_full_coverage(current, source_text)
    return current


def require_full_coverage(
    notes: "StructuredNotes",
    source_text: str,
    *,
    label: str = "canonical source",
) -> "CoverageSummary":
    """Assert the generated booklet covers every character of ``source_text``.

    Reads ``notes.input_ranges`` (the exact partition the pipeline recorded for
    each generated section) and fails explicitly if any interval is missing.
    Returns the :class:`CoverageSummary` for callers that want the breakdown.
    """

    ranges = getattr(notes, "input_ranges", ())
    summary: CoverageSummary = build_coverage(ranges, len(source_text), label=label)
    summary.assert_complete(label=label)
    return summary


def iterrepair_report(
    notes: "StructuredNotes",
    source_text: str,
    *,
    label: str = "canonical source",
) -> dict[str, Any]:
    """Human/telemetry-friendly summary of the post-repair booklet state."""

    ranges = getattr(notes, "input_ranges", ())
    summary: CoverageSummary = build_coverage(ranges, len(source_text), label=label)
    failures: tuple["FailedSection", ...] = tuple(getattr(notes, "failed_sections", ()) or ())
    return {
        "source_length": summary.source_length,
        "covered_length": summary.covered_length,
        "missing_length": summary.missing_length,
        "complete": summary.complete,
        "gaps": [(g.start, g.end) for g in summary.gaps],
        "overlaps": summary.overlaps,
        "duplicates": summary.duplicates,
        "quality_state": getattr(notes, "quality_state", None),
        "repaired": getattr(notes, "quality_state", None) == "REPAIRED",
        "recovered": getattr(notes, "quality_state", None) == "RECOVERED",
        "failed_sections": [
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
        ],
        "verification_passed": (
            getattr(notes.verification_report, "passed", None)
            if getattr(notes, "verification_report", None) is not None
            else None
        ),
    }
