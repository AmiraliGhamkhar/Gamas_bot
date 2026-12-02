"""Compatibility shim for :mod:`gamas_bot.booklet.telemetry`.

The canonical telemetry implementation now lives in the booklet package. This
module is kept as an alias of that module object, so historical imports **and**
monkeypatches (``patch("gamas_bot.booklet_telemetry.estimate_tokens")``) keep
affecting the same module state as the canonical implementation.
"""
from __future__ import annotations

import sys as _sys

from .booklet import telemetry as _canonical

_sys.modules[__name__] = _canonical
