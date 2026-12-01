"""Booklet data models.

The canonical definitions live in :mod:`gamas_bot.notes` so that
``from gamas_bot.notes import StructuredNotes`` keeps working. This module is
the booklet-package view of the same models: it re-exports them under the
package that owns the pipeline, so new code can depend on
:mod:`gamas_bot.booklet.models` without depending on the whole
:mod:`gamas_bot.notes` module.

Nothing is duplicated or redefined here -- only re-exported.
"""

from __future__ import annotations

from gamas_bot.notes import (
    QUALITY_DEGRADED,
    QUALITY_RECOVERED,
    QUALITY_REPAIRED,
    QUALITY_VERIFIED,
    FailedSection,
    NoteSection,
    SectionCheckpoint,
    SourceRange,
    StructuredNotes,
)

__all__ = [
    "QUALITY_DEGRADED",
    "QUALITY_RECOVERED",
    "QUALITY_REPAIRED",
    "QUALITY_VERIFIED",
    "FailedSection",
    "NoteSection",
    "SectionCheckpoint",
    "SourceRange",
    "StructuredNotes",
]
