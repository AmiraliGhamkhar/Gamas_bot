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
  stage (bounded by the configured per-booklet repair budget),
* producing a :class:`PipelineTrace` so every run is auditable.
* finalizing already-generated booklets at the render boundary, so callers
  never re-implement structural normalization or final acceptance.

It does **not** re-implement section writing, synthesis or verification.
"""

from __future__ import annotations

import hashlib
import inspect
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
from .verification import VerificationAnswer, diagnose
from .telemetry import record_lineage_event

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from aiohttp import ClientSession

    from gamas_bot.document_model import NormalizedDocument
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
    #: True when the canonical outline artifact was produced, including fallback.
    global_outline_generated: bool = False
    canonical_plan_id: str = ""
    canonical_plan: dict[str, Any] | None = None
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
    lineage_events: list[dict[str, Any]] | None = None
    final_coverage_report: dict[str, Any] | None = None
    final_stage: str = PipelineStage.INPUT.value
    failure: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_length": self.source_length,
            "mode": self.mode,
            "presentation": self.presentation,
            "plan_topics": self.plan_topics,
            "global_outline_generated": self.global_outline_generated,
            "canonical_plan_id": self.canonical_plan_id,
            "canonical_plan": self.canonical_plan,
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
            "lineage_events": list(self.lineage_events or ()),
            "final_coverage_report": self.final_coverage_report,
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
        trace: optional :class:`PipelineTrace` to populate for auditing.
    """
    from gamas_bot.document_model import NormalizedDocument
    from gamas_bot.booklet.planning import build_content_plan
    from gamas_bot.notes import (
        SectionCheckpoint,
        build_presentation_document,
        normalize_presentation_document,
        structure_presentation,
        structure_transcript,
    )

    # The job layer injects its collaborator seams so the pipeline stays the
    # single orchestration boundary without breaking existing test seams.
    structure_transcript = structure_transcript_fn or structure_transcript
    structure_presentation = structure_presentation_fn or structure_presentation

    if trace is None:
        trace = PipelineTrace()
    active_checkpoint = section_checkpoint if section_checkpoint is not None else SectionCheckpoint()
    trace.mode = mode
    trace.presentation = presentation
    trace.final_stage = PipelineStage.INPUT.value

    # Preserve optional legacy keywords, but require the checkpoint handoff:
    # a structuring collaborator that cannot accept the canonical plan must not
    # run beside a separately planned reporting/verification stage.
    def _extra(target: Any) -> dict[str, Any]:
        extra: dict[str, Any] = {}
        try:
            parameters = inspect.signature(target).parameters.values()
            accepts_kwargs = any(item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters)
            names = {item.name for item in parameters}
        except (TypeError, ValueError):
            # Dynamic callables (notably AsyncMock collaborators) expose no
            # inspectable signature; pass the required handoff and let Python
            # report incompatibility rather than silently re-plan.
            accepts_kwargs, names = True, set()
        if not (accepts_kwargs or "section_checkpoint" in names):
            raise TypeError("structuring collaborator must accept the canonical plan checkpoint")
        extra["section_checkpoint"] = active_checkpoint
        if on_section_checkpoint is not None and (accepts_kwargs or "on_section_checkpoint" in names):
            extra["on_section_checkpoint"] = on_section_checkpoint
        return extra

    if presentation:
        outline_text = outline if outline is not None else ""
        transcript_text = source if isinstance(source, str) else getattr(source, "text", "") or ""
        trace.final_stage = PipelineStage.INTAKE.value
        source_text = document if isinstance(document, str) and document else build_presentation_document(
            outline_text, transcript_text
        )
        normalized: NormalizedDocument = normalize_presentation_document(source_text)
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

    trace.source_length = len(source_text)
    trace.final_stage = PipelineStage.NORMALIZATION.value
    trace.lineage_events = active_checkpoint.lineage_events
    source_digest = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
    record_lineage_event(
        active_checkpoint.lineage_events, stage="source", event="canonical_source",
        status="accepted", unit_id=f"sha256:{source_digest}",
        source_range=(0, len(source_text)),
    )
    for unit in normalized.units:
        start = unit.start_offset
        end = unit.end_offset
        if start is not None and end is not None and start < end:
            record_lineage_event(
                active_checkpoint.lineage_events, stage="normalized_source", event="source_unit",
                status="normalized", unit_id=unit.unit_id, source_range=(start, end),
                source_block_ids=(unit.unit_id,),
            )

    # Plan once, before the first section-generation request. A resumed plan
    # is validated and reused verbatim; a new run shares this exact object via
    # the checkpoint with structuring and every later stage.
    if active_checkpoint.plan is None:
        trace.final_stage = PipelineStage.GLOBAL_OUTLINE.value
        active_checkpoint.plan = await build_content_plan(
            normalized, settings, session, lineage_events=active_checkpoint.lineage_events,
            use_global_outline=settings.note_global_outline,
        )
    else:
        active_checkpoint.plan.validate(normalized)
    canonical_plan = active_checkpoint.plan

    if presentation:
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
            **_extra(structure_presentation),
        )
    else:
        notes = await structure_transcript(
            normalized,
            settings,
            session,
            mode=mode,
            on_merged=on_merged,
            on_stage=on_stage,
            on_incomplete=on_incomplete,
            **_extra(structure_transcript),
        )

    trace.final_stage = PipelineStage.NORMALIZATION.value

    # Every downstream audit consumes the exact object shared with generation.
    # A collaborator that replaces the checkpoint plan has violated the plan
    # contract; fail rather than report a second, potentially conflicting one.
    if active_checkpoint.plan is not canonical_plan:
        raise RuntimeError("generation stage replaced the canonical ContentPlan")
    plan = canonical_plan
    if plan is None:
        raise RuntimeError("generation stage did not provide its canonical ContentPlan")
    plan.validate(normalized)
    trace.plan_topics = len(plan.topics)
    from gamas_bot.semantic_segments import build_semantic_topics

    semantic_units = build_semantic_topics(normalized, plan)
    trace.semantic_units = len(semantic_units)
    for topic in plan.topics:
        for source_range in topic.source_ranges:
            record_lineage_event(
                active_checkpoint.lineage_events, stage="content_plan", event="plan_topic",
                status="planned", unit_id=topic.id, topic_ids=(topic.id,),
                source_range=(source_range.start_offset, source_range.end_offset),
                source_block_ids=source_range.block_ids,
            )
    for semantic_unit in semantic_units:
        record_lineage_event(
            active_checkpoint.lineage_events, stage="semantic_units", event="semantic_unit",
            status="ready", unit_id=semantic_unit.unit_id, topic_ids=semantic_unit.covered_topic_ids,
            source_range=(semantic_unit.source_range.start_offset, semantic_unit.source_range.end_offset),
            source_block_ids=semantic_unit.source_range.block_ids,
        )
    # This flag denotes the canonical outline artifact, including deterministic
    # fallback plans; its origin is not part of the downstream workflow.
    trace.global_outline_generated = True
    trace.canonical_plan_id = hashlib.sha256(plan.to_json().encode("utf-8")).hexdigest()
    trace.canonical_plan = plan.to_payload()
    trace.final_stage = PipelineStage.COVERAGE_MAP.value

    # Coverage is a direct projection of canonical plan ranges.
    planned_ranges = tuple(item for topic in plan.topics for item in topic.source_ranges)
    planned_coverage = build_coverage(planned_ranges, len(source_text))
    planned_coverage.assert_complete(label="canonical source")
    trace.coverage_map_entries = len(plan.topics)
    trace.outline_coverage_complete = planned_coverage.complete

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
    section_lineage: list[dict[str, Any]] = []
    represented_topics: set[str] = set()
    plan_topic_ids = {topic.id for topic in plan.topics}
    outline_entries_by_plan_topic: dict[str, tuple[str, ...]] = {
        topic.id: (topic.id,) for topic in plan.topics
    }
    for event in active_checkpoint.lineage_events:
        if event.get("stage") == "content_plan" and event.get("event") == "outline_topic_mapping":
            mapped_topic_id = str(event.get("unit_id") or "")
            entry_ids = tuple(str(value) for value in event.get("topic_ids", ()))
            if mapped_topic_id in plan_topic_ids and entry_ids:
                outline_entries_by_plan_topic[mapped_topic_id] = entry_ids
    block_ranges = {
        block.id: (block.start_offset, block.end_offset)
        for block in normalized.source_blocks
    }
    for section in notes.sections:
        section_id = str(getattr(section, "section_id", "") or "")
        raw_topic_id = str(getattr(section, "topic_id", "") or "")
        block_ids = tuple(getattr(section, "source_block_ids", ()) or ())
        related_topic_ids = [
            topic.id for topic in plan.topics if set(block_ids).intersection(topic.unit_ids)
        ]
        # A section's explicit topic ID is the generated satisfaction link. If
        # an older/repair section lacks one, infer only when its source refs map
        # unambiguously to a single planned topic.
        satisfied_topic_id = (
            raw_topic_id if raw_topic_id in plan_topic_ids
            else related_topic_ids[0] if len(related_topic_ids) == 1 else ""
        )
        if satisfied_topic_id:
            represented_topics.add(satisfied_topic_id)
        section_source_range: tuple[int, int] | None = None
        identity_parts = section_id.rsplit(":", 3)
        if len(identity_parts) == 4 and identity_parts[1].isdigit() and identity_parts[2].isdigit():
            section_source_range = (int(identity_parts[1]), int(identity_parts[2]))
        source_ranges: list[tuple[int, int]] = (
            [section_source_range] if section_source_range is not None else [
                block_ranges[block_id] for block_id in block_ids if block_id in block_ranges
            ]
        )
        row = {
            "section_id": section_id,
            "topic_id": satisfied_topic_id or raw_topic_id,
            # In this schema the validated outline topic ID is preserved as the
            # canonical ContentPlan topic ID; keep both names for trace readers.
            "outline_entry_ids": list(outline_entries_by_plan_topic.get(satisfied_topic_id, ()))
            if satisfied_topic_id else [],
            "plan_topic_ids": [satisfied_topic_id] if satisfied_topic_id else [],
            "source_related_plan_topic_ids": related_topic_ids,
            "source_ranges": [list(span) for span in dict.fromkeys(source_ranges)],
            "source_block_ids": list(block_ids),
        }
        section_lineage.append(row)
        record_lineage_event(
            active_checkpoint.lineage_events, stage="merged_booklet", event="final_section",
            status="merged", unit_id=section_id,
            topic_ids=(satisfied_topic_id,) if satisfied_topic_id else (),
            source_range=section_source_range, source_block_ids=block_ids,
            section_ids=(section_id,) if section_id else (),
        )
    omitted_topics = [topic.id for topic in plan.topics if topic.id not in represented_topics]
    for topic_id in omitted_topics:
        record_lineage_event(
            active_checkpoint.lineage_events, stage="merged_booklet", event="topic_coverage",
            status="omitted", unit_id=topic_id, topic_ids=(topic_id,), reason="no_final_section",
        )
    final_sections_by_id = {
        str(getattr(section, "section_id", "")): section for section in notes.sections
        if getattr(section, "section_id", "")
    }
    topics_by_id = {topic.id: topic for topic in plan.topics}
    for attempt in getattr(answer.report, "repair_attempts", ()) or ():
        target_id = str(attempt.target_id)
        section = final_sections_by_id.get(target_id)
        topic_id = (
            section.topic_id if section is not None
            else target_id if attempt.target_kind == "topic" and target_id in topics_by_id
            else ""
        )
        block_ids = tuple(section.source_block_ids) if section is not None else (
            topics_by_id[target_id].unit_ids if target_id in topics_by_id else ()
        )
        repair_source_range: tuple[int, int] | None = None
        identity_parts = target_id.rsplit(":", 3)
        if (section is not None and len(identity_parts) == 4
                and identity_parts[1].isdigit() and identity_parts[2].isdigit()):
            repair_source_range = (int(identity_parts[1]), int(identity_parts[2]))
        if repair_source_range is None:
            spans = [block_ranges[block_id] for block_id in block_ids if block_id in block_ranges]
            if spans:
                repair_source_range = (min(start for start, _end in spans), max(end for _start, end in spans))
        record_lineage_event(
            active_checkpoint.lineage_events, stage="verification", event="repair_attempt",
            status=attempt.status, unit_id=target_id,
            topic_ids=(topic_id,) if topic_id else (), source_range=repair_source_range,
            source_block_ids=block_ids,
            section_ids=(target_id,) if attempt.target_kind == "section" else (),
            reason=attempt.reason,
        )
    record_lineage_event(
        active_checkpoint.lineage_events, stage="verification", event="final_verification",
        status="passed" if answer.passed else "needs_attention",
        topic_ids=tuple(topic.id for topic in plan.topics),
        reason="repaired" if trace.repaired else "",
    )
    trace.final_coverage_report = {
        "source_range_complete": bool(trace.coverage and trace.coverage.complete),
        "source_length": len(source_text),
        "covered_length": trace.coverage.covered_length if trace.coverage else 0,
        "plan_topic_count": len(plan.topics),
        "represented_topic_count": len(represented_topics),
        "omitted_topic_ids": omitted_topics,
        "section_lineage": section_lineage,
        "completeness": answer.completeness.as_dict() if answer.completeness is not None else None,
        "verification_issues": [
            {
                "code": issue.code,
                "severity": issue.severity,
                "topic_id": issue.topic_id,
                "section_id": issue.section_id,
                "source_references": list(issue.source_references),
            }
            for issue in (answer.report.issues if answer.report is not None else ())
        ],
        "repair_attempts": [
            {
                "target_kind": attempt.target_kind,
                "target_id": attempt.target_id,
                "issue_codes": list(attempt.issue_codes),
                "status": attempt.status,
                "reason": attempt.reason,
            }
            for attempt in (answer.report.repair_attempts if answer.report is not None else ())
        ],
        "verified": answer.passed,
    }
    record_lineage_event(
        active_checkpoint.lineage_events, stage="final_output", event="booklet_ready",
        status="ready", section_ids=tuple(row["section_id"] for row in section_lineage if row["section_id"]),
        topic_ids=tuple(sorted(represented_topics)),
    )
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
