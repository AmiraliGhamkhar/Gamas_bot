"""Shared classification for failures raised at booklet provider boundaries.

A provider outage is recoverable only when its outcome is represented by the
LLM adapter or a transport timeout/connection exception. Shape and domain
validation errors are handled explicitly by each stage because their safe
fallbacks differ. Programming errors, cancellation, and unknown exceptions are
fatal and must not be disguised as successful fallback output.
"""

from __future__ import annotations

from ..llm import LLMError


RECOVERABLE_PROVIDER_ERRORS = (LLMError, TimeoutError, ConnectionError)


def is_recoverable_provider_failure(error: BaseException) -> bool:
    """Return whether a stage may apply its documented safe fallback."""
    return isinstance(error, RECOVERABLE_PROVIDER_ERRORS)


__all__ = ["RECOVERABLE_PROVIDER_ERRORS", "is_recoverable_provider_failure"]
