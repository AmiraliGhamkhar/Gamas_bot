"""Planning stage: Global Outline, Content Plan and semantic units.

The canonical implementations live in :mod:`gamas_bot.note_planning`,
:mod:`gamas_bot.document_model` and :mod:`gamas_bot.semantic_segments`. This
module is the booklet-package view of them: it re-exports the planning surface
so the pipeline can depend on :mod:`gamas_bot.booklet.planning` instead of
three separate production modules, without duplicating or redefining anything.

The **Global Outline** itself is produced by
:func:`gamas_bot.booklet_outline.generate_global_outline` and turned into an
explicit planning artifact plus coverage map by
:mod:`gamas_bot.booklet.outline`.
"""

from __future__ import annotations

from gamas_bot.document_model import (
    ContentPlan,
    NormalizedDocument,
    PlanTopic,
    ProvenanceRecord,
    SourceBlock,
    SourceRange,
    SourceUnit,
    StructuredSection,
    build_provenance_trace,
    detect_language,
    normalize_source_text,
    notes_from_sections,
    plan_from_document,
)
from gamas_bot.note_planning import (
    LLM_PLANNER_MAX_TOPICS,
    LLM_PLANNER_MIN_CHARS,
    LLM_PLANNER_WINDOW_CHARS,
    SOFT_TOPIC_CHARS,
    build_deterministic_plan,
)
from gamas_bot.semantic_segments import (
    SemanticRecovery,
    SemanticSource,
    SemanticUnit,
    build_semantic_topics,
    pack_semantic_units,
)

__all__ = [
    "LLM_PLANNER_MAX_TOPICS",
    "LLM_PLANNER_MIN_CHARS",
    "LLM_PLANNER_WINDOW_CHARS",
    "SOFT_TOPIC_CHARS",
    "ContentPlan",
    "NormalizedDocument",
    "PlanTopic",
    "ProvenanceRecord",
    "SemanticRecovery",
    "SemanticSource",
    "SemanticUnit",
    "SourceBlock",
    "SourceRange",
    "SourceUnit",
    "StructuredSection",
    "build_deterministic_plan",
    "build_provenance_trace",
    "build_semantic_topics",
    "detect_language",
    "normalize_source_text",
    "notes_from_sections",
    "pack_semantic_units",
    "plan_from_document",
]
