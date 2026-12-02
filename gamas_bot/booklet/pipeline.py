"""Canonical booklet-generation pipeline entry point.

This module is the single orchestration boundary for booklet generation. The
job layer (``bot_jobs``) and any other caller enter the pipeline through
:func:`generate`; they must not embed booklet-generation logic themselves.

:func:`generate` wires the already-tested building blocks in
``gamas_bot.notes`` and the ``gamas_bot.booklet_*`` modules into one explicit,
traceable pipeline::

    Input -> Intake/Extraction -> Canonical Source -> Normalization
           -> Global Outline -> Coverage Map -> Semantic Units
           -> Provider-aware Chunking -> Section Generation
           -> Deterministic Merge -> Coverage Verification
           -> Targeted Repair -> Final Verification -> DOCX/PDF/HTML

Responsibilities kept here (and *only* here):

* routing the caller's ``source`` to the right structure function,
* running the explicit **Final Coverage Verification** stage that fails
  explicitly when the canonical source is not fully covered,
* running the explicit **Final Coverage Verification** and the **Repair**
  stage (bounded by ``MAX_REPAIR_ROUNDS``),
* producing a :class:`PipelineTrace` so every run is auditable.
* finalizing already-generated booklets at the render boundary, so callers
  never re-implement structural normalization or final acceptance.

It does **not** re-implement section writing, synthesis or verification.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from .coverage import (
    CoverageSummary,
    assert_full_coverage as _assert_full_coverage,
    build_coverage,
    notes_ranges,
)
from .outline import plan_from_metadata
from .verification import VerificationAnswer, diagnose

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from aiohttp import ClientSession

    from gamas_bot.document_model import ContentPlan, NormalizedDocument
    from gamas_bot.notes import StructuredNotes
    from gamas_bot.config import Settings

    from .completeness import BookletCompleteness

__all__ = ["PipelineStage", "PipelineTrace", "finalize", "generate"]


class PipelineStage(str, Enum):
    """The formal, named stages of the booklet pipeline."""

    INPUT = "input"
    INTAKE = "intake"
    CANONICAL_SOURCE = "canonical_source"
    NORMALIZATION = "normalization"
    GLOBAL_OUTLINE = "global_outline"
    COVERAGE_MAP = "coverage_map"
    SEMANTIC_UNITS = "semantic_units"
    CHUNKING = "provider_aware_chunking"
    SECTION_GENERATION = "section_generation"
    MERGE = "deterministic_merge"
    COVERAGE_VERIFICATION = "coverage_verification"
    REPAIR = "targeted_repair"
    FINAL_VERIFICATION = "final_verification"
    RENDERING = "rendering"


@dataclass(slots=True)
class PipelineTrace:
    """Auditable record of one pipeline run.

    Populated by :func:`generate`. Every field is optional so a partial run
    (e.g. one that fails at the coverage stage) still yields a useful trace.
    """

    source_length: int = 0
    mode: str = "full"
    presentation: bool = False
    plan_topics: int = 0
    global_outline_generated: bool = False
    coverage_map_entries: int = 0
    outline_coverage_complete: bool | None = None
    semantic_units: int = 0
    coverage: CoverageSummary | None = None
    coverage_unverifiable: bool = False
    repaired: bool = False
    recovered: bool = False
    verification: VerificationAnswer | None = None
    #: Semantic and detail coverage for the delivered booklet. Kept beside the
    #: range summary so a complete range map is never read as a complete
    #: booklet.
    completeness: "BookletCompleteness | None" = None
    final_stage: str = PipelineStage.INPUT.value
    failure: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_length": self.source_length,
            "mode": self.mode,
            "presentation": self.presentation,
            "plan_topics": self.plan_topics,
            "global_outline_generated": self.global_outline_generated,
            "coverage_map_entries": self.coverage_map_entries,
            "outline_coverage_complete": self.outline_coverage_complete,
            "semantic_units": self.semantic_units,
            "coverage": (
                {
                    "source_length": self.coverage.source_length,
                    "covered_length": self.coverage.covered_length,
                    "missing_length": self.coverage.missing_length,
                    "complete": self.coverage.complete,
                    "gaps": [(g.start, g.end) for g in self.coverage.gaps],
                    "unverifiable": self.coverage_unverifiable,
                }
                if self.coverage is not None
                else None
            ),
            "repaired": self.repaired,
            "recovered": self.recovered,
            "verification": self.verification.as_dict() if self.verification is not None else None,
            "completeness": self.completeness.as_dict() if self.completeness is not None else None,
            "final_stage": self.final_stage,
            "failure": self.failure,
        }


async def generate(
    source: "str | NormalizedDocument",
    settings: "Settings",
    session: "ClientSession",
    *,
    mode: str = "full",
    presentation: bool = False,
    document: str | None = None,
    outline: str | None = None,
    on_stage: Any = None,
    on_merged: Any = None,
    on_incomplete: Any = None,
    section_checkpoint: Any = None,
    on_section_checkpoint: Any = None,
    max_repair_rounds: int | None = None,
    trace: PipelineTrace | None = None,
    structure_transcript_fn: Any = None,
    structure_presentation_fn: Any = None,
) -> "StructuredNotes":
    """Run the full booklet pipeline and return the structured booklet.

    This is the function the job layer calls. It never truncates the canonical
    source: large inputs are chunked internally and every chunk is processed;
    the Final Coverage Verification stage then fails *explicitly* (raising
    :class:`gamas_bot.booklet.coverage.SourceCoverageError`) if any source
    interval is missing, instead of silently delivering a partial booklet.

    Args:
        source: the transcript text or a pre-normalized document. For
            presentations this is the narration transcript.
        settings: resolved :class:`~gamas_bot.config.Settings`.
        session: an ``aiohttp.ClientSession`` for provider requests.
        presentation: route to the slide-outline + narration path.
        document: optional prebuilt presentation document.
        outline: slide outline text (presentations only).
        max_repair_rounds: override the configured repair-round budget.
        trace: optional :class:`PipelineTrace` to populate for auditing.
    """
    from gamas_bot.document_model import NormalizedDocument, plan_from_document
    from gamas_bot.notes import (
        build_presentation_document,
        structure_presentation,
        structure_transcript,
    )

    # The job layer injects its collaborator seams so the pipeline stays the
    # single orchestration boundary without breaking existing test seams.
    structure_transcript = structure_transcript_fn or structure_transcript
    structure_presentation = structure_presentation_fn or structure_presentation

    if trace is None:
        trace = PipelineTrace()
    trace.mode = mode
    trace.presentation = presentation
    trace.final_stage = PipelineStage.INPUT.value

    rounds = max_repair_rounds if max_repair_rounds is not None else getattr(
        settings, "note_max_repair_rounds", None
    )

    # Only forward options the caller actually supplied. The structuring
    # functions have long-standing signatures, and injecting a keyword they
    # were not written for would break collaborator seams that legitimately
    # implement the older contract.
    def _extra() -> dict[str, Any]:
        extra: dict[str, Any] = {}
        if rounds is not None and int(rounds) != 1:
            extra["max_repair_rounds"] = int(rounds)
        if section_checkpoint is not None:
            extra["section_checkpoint"] = section_checkpoint
            extra["on_section_checkpoint"] = on_section_checkpoint
        return extra

    if presentation:
        outline_text = outline if outline is not None else ""
        transcript_text = source if isinstance(source, str) else getattr(source, "text", "") or ""
        trace.final_stage = PipelineStage.INTAKE.value
        # Resolve the canonical source once so the coverage invariant is
        # measured against exactly the text the sections were generated from.
        source_text = document if isinstance(document, str) and document else build_presentation_document(
            outline_text, transcript_text
        )
        notes = await structure_presentation(
            outline_text,
            transcript_text,
            settings,
            session,
            mode=mode,
            document=source_text,
            on_merged=on_merged,
            on_stage=on_stage,
            on_incomplete=on_incomplete,
            **_extra(),
        )
        normalized: NormalizedDocument = NormalizedDocument.from_source_text(
            source_text, source_type="pptx"
        )
    else:
        trace.final_stage = PipelineStage.INTAKE.value
        if isinstance(source, NormalizedDocument):
            normalized = source
            source_text = normalized.text
        else:
            source_text = source
            normalized = NormalizedDocument.from_source_text(
                source_text, source_type="audio", kind="transcript"
            )
        notes = await structure_transcript(
            normalized,
            settings,
            session,
            mode=mode,
            on_merged=on_merged,
            on_stage=on_stage,
            on_incomplete=on_incomplete,
            **_extra(),
        )

    trace.source_length = len(source_text)
    trace.final_stage = PipelineStage.NORMALIZATION.value

    plan: ContentPlan = plan_from_document(normalized)
    trace.plan_topics = len(plan.topics)
    trace.global_outline_generated = "global_outline" in dict(plan.metadata)
    trace.final_stage = PipelineStage.COVERAGE_MAP.value

    # --- Explicit Coverage Map stage ----------------------------------------
    # When the Global Outline ran, the coverage map is derived from it and is
    # checked to organize the whole canonical source. Without an outline the
    # deterministic plan's own topics provide the map.
    coverage_map = plan_from_metadata(dict(plan.metadata), len(source_text))
    if coverage_map is not None:
        coverage_map.assert_complete(label="canonical source")
        trace.coverage_map_entries = len(coverage_map.entries)
        trace.outline_coverage_complete = coverage_map.complete
    else:
        trace.coverage_map_entries = len(plan.topics)
        trace.outline_coverage_complete = None

    # --- Explicit Final Coverage Verification --------------------------------
    # The pipeline must never deliver a booklet that dropped part of the source.
    # ``notes.input_ranges`` is the exact partition the generator recorded for
    # the canonical source; any measured gap is an explicit failure.
    #
    # A booklet with *no* provenance at all is a different condition: coverage
    # cannot be measured. The range-tracked generator always attaches
    # provenance (and ``notes.with_provenance`` already refuses to hand over a
    # non-partition), so this only occurs for booklets produced outside the
    # pipeline. It is recorded in the trace instead of raising.
    processed = notes_ranges(notes)
    if processed:
        try:
            _assert_full_coverage(processed, len(source_text), label="canonical source")
        except Exception as exc:  # noqa: BLE001 - re-raised as a clear pipeline failure
            trace.final_stage = PipelineStage.FINAL_VERIFICATION.value
            trace.failure = f"coverage:{type(exc).__name__}"
            raise
        coverage = build_coverage(processed, len(source_text))
        trace.coverage = coverage
        trace.coverage_unverifiable = False
    else:
        trace.coverage = build_coverage((), len(source_text))
        trace.coverage_unverifiable = True
    trace.final_stage = PipelineStage.FINAL_VERIFICATION.value

    existing_report = getattr(notes, "verification_report", None)
    answer = diagnose(
        notes,
        normalized,
        plan,
        source_text=source_text,
        report=existing_report,
    )
    trace.verification = answer
    # Content-level coverage is reported next to the range invariant, never
    # instead of it and never averaged with it: the delivery decision below is
    # unchanged, so this adds traceability without weakening a gate.
    trace.completeness = answer.completeness
    trace.repaired = answer.repaired_sections and answer.passed or getattr(notes, "quality_state", None) == "REPAIRED"
    trace.recovered = getattr(notes, "quality_state", None) == "RECOVERED"
    return notes



@dataclass(frozen=True, slots=True)
class FinalizedBooklet:
    """The render-ready result of the pipeline's final boundary.

    ``notes`` is ``None`` when the booklet must not be rendered.  Callers use
    ``failure`` to preserve their existing user-facing messages; the pipeline
    never decides how a job reports the outcome.
    """

    notes: "StructuredNotes | None"
    failure: str | None = None
    quality_state: str | None = None


def finalize(
    notes: "StructuredNotes",
    source: str,
    *,
    settings: "Settings | None" = None,
    mode: str = "full",
    stage: str = "render_boundary",
    allow_incomplete: bool = True,
    verify: bool = True,
) -> FinalizedBooklet:
    """Normalize and validate an already-generated booklet for delivery.

    This is the canonical finalization boundary.  It owns the mandatory
    structural normalization, the optional source evidence gate and the final
    acceptance check that the job layer used to run inline before rendering.
    It accepts the existing notes and the canonical source text; it never
    re-generates, re-plans, merges, or calls a provider.

    ``verify=False`` performs only the deterministic structural normalization
    used immediately after generation.  The render boundary calls the default
    ``verify=True`` so the evidence gate and mandatory render structure are
    enforced exactly once, in the pipeline, before any artifact is produced.

    A missing/blank source is a distinct condition: structural normalization
    still runs, but the evidence gate cannot be evaluated.  That condition is
    reported through the returned result instead of being silently treated as
    a failure, matching the job layer's historical degradation behavior.

    The function raises nothing for an invalid booklet: the result's
    ``failure`` is ``"structure"`` and ``notes`` is ``None`` so the caller can
    map it to its existing failure metadata and notices.
    """
    from gamas_bot.notes import (
        NoteQualityError,
        StructuringError,
        enforce_final_acceptance,
        ensure_structured_booklet,
        gate_notes,
        structurally_valid_booklet,
    )

    try:
        finalized = ensure_structured_booklet(notes, source)
        if verify:
            if (
                finalized.verification_report is None
                and settings is not None
                and bool(getattr(settings, "note_strict_grounding", False))
            ):
                if source.strip():
                    finalized, report = gate_notes(
                        finalized, source, strict=True, mode=mode
                    )
                    finalized = enforce_final_acceptance(
                        finalized,
                        report,
                        mode=mode,
                        stage=stage,
                        allow_incomplete=allow_incomplete,
                    )
                # A blank source cannot be evidence-gated.  The caller owns
                # the degraded-quality marker for that condition.
            if not structurally_valid_booklet(finalized):
                raise StructuringError("booklet structure is invalid")
    except (NoteQualityError, StructuringError):
        return FinalizedBooklet(notes=None, failure="structure")

    return FinalizedBooklet(
        notes=finalized,
        quality_state=getattr(finalized, "quality_state", "VERIFIED"),
    )
