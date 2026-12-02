"""Canonical booklet-generation pipeline for Gamas Bot.

This package is the single orchestration boundary for booklet generation. The
job layer (``bot_jobs``) and any other caller must enter the pipeline through
:func:`gamas_bot.booklet.pipeline.generate`; they must not embed booklet
generation logic themselves.

The pipeline is deliberately a thin, explicit coordinator over the already
tested building blocks that live in ``gamas_bot.notes`` and the
``gamas_bot.booklet_*`` modules. It does not re-implement section writing,
verification or synthesis; it wires those stages together, makes the coverage
invariant first-class, and guarantees that the full canonical source is
processed before a booklet is delivered.

Stages (see ``docs/BOOKLET_PIPELINE.md`` for the authoritative description)::

    Input -> Intake/Extraction -> Canonical Source -> Normalization
           -> Global Outline -> Coverage Map -> Semantic Units
           -> Provider-aware Chunking -> Section Generation
           -> Deterministic Merge -> Coverage Verification
           -> Targeted Repair -> Final Verification -> DOCX/PDF/HTML

Public surface:

* :func:`generate` -- one call site for the whole pipeline.
* :class:`SourceCoverageError`, :func:`build_coverage`, :func:`assert_full_coverage`
  -- the source-coverage invariant.
* :func:`iterative_repair`, :data:`MAX_REPAIR_ROUNDS` -- bounded iterative repair.
* :func:`diagnose` -- the verification contract (the seven questions).

The heavier modules (:mod:`gamas_bot.booklet.pipeline`,
:mod:`gamas_bot.booklet.repair`, :mod:`gamas_bot.booklet.verification`) are
resolved **lazily** so importing :mod:`gamas_bot.booklet` never pulls in
``gamas_bot.notes``. That keeps the import graph acyclic: ``notes_evidence``
depends on :mod:`gamas_bot.booklet.evidence`, which must not depend back on
``notes``.
"""

from __future__ import annotations

from typing import Any

from .completeness import (
    BookletCompleteness,
    DetailCoverage,
    RangeCoverage,
    SectionCompleteness,
    SemanticCoverage,
    assess_booklet_completeness,
    section_completeness,
)
from .coverage import (
    CoverageSummary,
    SourceCoverageError,
    SourceRange,
    assert_full_coverage,
    build_coverage,
    find_gaps,
    notes_ranges,
    ranges_from_sections,
)
from .limits import (
    LIMIT_CLASSES,
    Limit,
    all_limits,
    classify_limit,
    limit_class,
)
from .outline import (
    CoverageMap,
    OutlineEntry,
    OutlinePlan,
    build_coverage_map,
    build_outline_plan,
    plan_from_metadata,
)

__all__ = [
    "BookletCompleteness",
    "CoverageMap",
    "CoverageSummary",
    "DEFAULT_REPAIR_ROUNDS",
    "DetailCoverage",
    "LIMIT_CLASSES",
    "Limit",
    "MAX_REPAIR_ROUNDS",
    "OutlineEntry",
    "OutlinePlan",
    "PipelineStage",
    "PipelineTrace",
    "RangeCoverage",
    "SectionCompleteness",
    "SemanticCoverage",
    "SourceCoverageError",
    "SourceRange",
    "VerificationAnswer",
    "all_limits",
    "assess_booklet_completeness",
    "assert_full_coverage",
    "build_coverage",
    "build_coverage_map",
    "build_outline_plan",
    "classify_limit",
    "diagnose",
    "find_gaps",
    "generate",
    "iterative_repair",
    "iterrepair_report",
    "limit_class",
    "notes_ranges",
    "plan_from_metadata",
    "ranges_from_sections",
    "require_full_coverage",
    "section_completeness",
]


#: Lazily resolved names: module -> attribute.
_LAZY: dict[str, tuple[str, str]] = {
    "DEFAULT_REPAIR_ROUNDS": ("gamas_bot.booklet.repair", "DEFAULT_REPAIR_ROUNDS"),
    "MAX_REPAIR_ROUNDS": ("gamas_bot.booklet_verification", "MAX_REPAIR_ROUNDS"),
    "PipelineStage": ("gamas_bot.booklet.pipeline", "PipelineStage"),
    "PipelineTrace": ("gamas_bot.booklet.pipeline", "PipelineTrace"),
    "VerificationAnswer": ("gamas_bot.booklet.verification", "VerificationAnswer"),
    "diagnose": ("gamas_bot.booklet.verification", "diagnose"),
    "generate": ("gamas_bot.booklet.pipeline", "generate"),
    "iterative_repair": ("gamas_bot.booklet.repair", "iterative_repair"),
    "iterrepair_report": ("gamas_bot.booklet.repair", "iterrepair_report"),
    "require_full_coverage": ("gamas_bot.booklet.repair", "require_full_coverage"),
}


def __getattr__(name: str) -> Any:
    """Resolve the pipeline entry points on first use (PEP 562)."""
    target = _LAZY.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(target[0]), target[1])
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(__all__) | set(globals()))
