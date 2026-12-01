"""Synthesis stage: the optional editorial merge pass.

The canonical implementation lives in :mod:`gamas_bot.booklet_synthesis`. This
module is the booklet-package view of it: it re-exports the synthesis surface
so the pipeline can depend on :mod:`gamas_bot.booklet.synthesis` instead of
the production module directly, without duplicating or redefining anything.

Synthesis is *optional*: when the merged booklet is already good (or the
provider cannot accept it), the deterministic merge is delivered instead. The
editorial pass never replaces the source-grounded merge; it may only reorder
and trim within it.
"""

from __future__ import annotations

from gamas_bot.booklet_synthesis import synthesis_schema

__all__ = ["synthesis_schema"]
