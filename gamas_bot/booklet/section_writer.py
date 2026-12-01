"""Section generation (the "map" step of the map-reduce booklet pipeline).

The canonical implementation lives in :mod:`gamas_bot.notes`
(:class:`~gamas_bot.notes.SectionWriter`). This module is the booklet-package
view of it: it re-exports the writer so the pipeline can depend on
:mod:`gamas_bot.booklet.section_writer` instead of the whole
:mod:`gamas_bot.notes` module, without duplicating or redefining anything.

The section contract (requirement: a section is valid only after coverage and
quality verification) is documented in ``docs/BOOKLET_PIPELINE.md``.
"""

from __future__ import annotations

from gamas_bot.notes import SectionGenerationError, SectionWriter

__all__ = ["SectionGenerationError", "SectionWriter"]
