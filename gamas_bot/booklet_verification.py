"""Compatibility shim for :mod:`gamas_bot.booklet.verification`.

The deterministic verifier and its bounded node-repair pass now live in the
booklet package. This module aliases that module object, so historical imports
keep working and ``patch("gamas_bot.booklet_verification.complete_json")``
still patches the same namespace the verifier uses.
"""
from __future__ import annotations

import sys as _sys

from .booklet import verification as _canonical

_sys.modules[__name__] = _canonical
