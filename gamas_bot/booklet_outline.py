"""Compatibility shim for :mod:`gamas_bot.booklet.outline`.

The Global Outline generator, its strict validator and the planning/coverage
artifacts now live together in the booklet package. This module aliases that
module object, so historical imports and monkeypatch seams such as
``patch("gamas_bot.booklet_outline.complete_json")`` keep working unchanged.
"""
from __future__ import annotations

import sys as _sys

from .booklet import outline as _canonical

_sys.modules[__name__] = _canonical
