"""Source-coverage invariant for the booklet pipeline.

The canonical source of length ``N`` MUST be processed as a contiguous,
non-overlapping partition::

    R1 = [0, a]
    R2 = [a, b]
    R3 = [b, c]
    ...
    Rn = [x, N]

with:

* no gaps,
* no accidental truncation,
* no unprocessed tail,
* no duplicated range (unless explicitly intentional).

This module is the single source of truth for that invariant. It is pure
(no provider, no I/O) so it can be unit-tested at any scale and invoked both
as an explicit ``Coverage Map`` stage and as the final ``Final Verification``
stage of the pipeline.

The pipeline must never truncate the canonical source to satisfy a downstream
model/provider limit. When a provider cannot accept the full source, the source
is *chunked* deterministically, every chunk is processed, and all outputs are
merged. The union of the processed source ranges must therefore always equal
``[0, N]``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence


@dataclass(frozen=True, slots=True)
class SourceRange:
    """A half-open ``[start, end)`` interval of the canonical source."""

    start: int
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start


class SourceCoverageError(RuntimeError):
    """Raised when the canonical source is not fully covered by processing.

    This is the explicit failure the pipeline emits instead of silently
    delivering an apparently complete booklet that dropped part of the source.
    """


def _as_range(value: object) -> SourceRange:
    """Normalise many range shapes into a :class:`SourceRange`.

    Accepts ``(start, end)`` tuples, :class:`SourceRange`, and any object with
    ``start_offset``/``end_offset`` (the booklet ``SourceRange`` model) or
    ``start``/``end`` attributes.
    """
    if isinstance(value, SourceRange):
        return value
    if isinstance(value, tuple) and len(value) == 2:
        start, end = value
        return SourceRange(int(start), int(end))
    start = getattr(value, "start_offset", None)
    end = getattr(value, "end_offset", None)
    if start is None or end is None:
        start = getattr(value, "start", None)
        end = getattr(value, "end", None)
    if start is None or end is None:
        raise TypeError(f"cannot interpret {type(value)!r} as a source range")
    return SourceRange(int(start), int(end))


@dataclass(slots=True)
class CoverageSummary:
    """Result of checking a set of processed ranges against ``source_length``."""

    source_length: int
    ranges: list[SourceRange]
    #: Union length of all ranges, after merging overlaps/duplicates.
    covered_length: int
    #: ``source_length - covered_length`` -- must be ``0`` for a complete run.
    missing_length: int
    #: Uncovered intervals (always empty when ``complete`` is true).
    gaps: list[SourceRange]
    #: Number of range pairs that overlapped (diagnostic; does not make the
    #: run incomplete, but is reported so callers can warn).
    overlaps: int
    #: Number of ranges identical to another range (diagnostic only).
    duplicates: int
    #: Whether the union of ranges equals ``[0, N]`` with no gaps.
    complete: bool

    @property
    def processed_length(self) -> int:
        """Total length across all supplied ranges (overlaps counted once)."""
        return self.covered_length

    def assert_complete(self, *, label: str = "canonical source") -> None:
        """Raise :class:`SourceCoverageError` unless the source is fully covered."""
        if self.complete:
            return
        shown = ", ".join(f"[{g.start}:{g.end}]" for g in self.gaps[:5])
        extra = f" (gaps: {shown})" if shown else ""
        raise SourceCoverageError(
            f"{label} coverage incomplete: {self.missing_length} of "
            f"{self.source_length} chars uncovered{extra}"
        )


def build_coverage(
    ranges: Iterable[object],
    source_length: int,
    *,
    label: str = "canonical source",
) -> CoverageSummary:
    """Validate ``ranges`` as a partition of ``[0, source_length]``.

    Raises :class:`ValueError` for out-of-bounds or inverted ranges (those are
    programming/ingestion errors, not recoverable coverage gaps). Returns a
    :class:`CoverageSummary` describing gaps, overlaps and completeness.
    """
    if source_length < 0:
        raise ValueError(f"{label} length must be non-negative, got {source_length}")

    normalized: list[SourceRange] = []
    for raw in ranges:
        rng = _as_range(raw)
        if rng.start < 0 or rng.end < 0:
            raise ValueError(f"{label} range {rng.start}:{rng.end} has negative offset")
        if rng.start > rng.end:
            raise ValueError(f"{label} range {rng.start}:{rng.end} is inverted")
        if rng.start == rng.end:
            continue  # empty range contributes nothing and is not a gap
        if rng.end > source_length:
            raise ValueError(
                f"{label} range {rng.start}:{rng.end} exceeds source length {source_length}"
            )
        normalized.append(rng)

    normalized.sort(key=lambda r: (r.start, r.end))

    # Detect exact duplicates and overlaps while computing the union coverage.
    duplicates = 0
    seen: set[tuple[int, int]] = set()
    overlaps = 0
    merged: list[SourceRange] = []
    for rng in normalized:
        key = (rng.start, rng.end)
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        if merged and rng.start < merged[-1].end:
            overlaps += 1
            # Extend the last merged interval if this one runs past it.
            last = merged[-1]
            merged[-1] = SourceRange(last.start, max(last.end, rng.end))
        else:
            merged.append(rng)

    # Compute the contiguous covered spans and the gaps between them.
    covered = 0
    gaps: list[SourceRange] = []
    cursor = 0
    for rng in merged:
        if rng.start > cursor:
            gaps.append(SourceRange(cursor, rng.start))
        cursor = rng.end
        covered += rng.length
    if cursor < source_length:
        gaps.append(SourceRange(cursor, source_length))
    covered = min(covered, source_length)

    return CoverageSummary(
        source_length=source_length,
        ranges=normalized,
        covered_length=covered,
        missing_length=source_length - covered,
        gaps=gaps,
        overlaps=overlaps,
        duplicates=duplicates,
        complete=not gaps,
    )


def find_gaps(ranges: Iterable[object], source_length: int) -> list[SourceRange]:
    """Return the uncovered intervals of ``[0, source_length]``."""
    return build_coverage(ranges, source_length).gaps


def assert_full_coverage(
    ranges: Iterable[object],
    source_length: int,
    *,
    label: str = "canonical source",
) -> None:
    """Raise :class:`SourceCoverageError` unless ``ranges`` cover ``[0, N]``."""
    build_coverage(ranges, source_length, label=label).assert_complete(label=label)


def ranges_from_sections(
    sections: Sequence[object],
) -> list[SourceRange]:
    """Extract processed source ranges from booklet ``NoteSection`` objects.

    The canonical producer is the pipeline's ``input_ranges`` on the merged
    :class:`~gamas_bot.notes.StructuredNotes`, but callers may also pass the
    sections directly; both carry ``source_block_ids``-derived intervals via
    ``input_ranges``. This helper accepts any object exposing ``input_ranges``
    or a ``source_range`` attribute.
    """
    ranges: list[SourceRange] = []
    for section in sections:
        candidate = getattr(section, "input_ranges", None)
        if candidate:
            ranges.extend(_as_range(item) for item in candidate)
            continue
        rng = getattr(section, "source_range", None)
        if rng is not None:
            ranges.append(_as_range(rng))
    return ranges


def notes_ranges(notes: object) -> list[SourceRange]:
    """Return the canonical source ranges a booklet recorded as processed.

    The authoritative record is ``StructuredNotes.input_ranges`` -- the exact
    partition the pipeline attached to every generated section. Sections are
    used as a fallback for booklets that carry per-section ranges instead.

    An empty result means the booklet carries **no provenance at all**, so
    coverage cannot be measured. That is a different condition from a *gap*:
    a gap is a measured hole and always fails explicitly.
    """
    candidate = getattr(notes, "input_ranges", None)
    if candidate:
        return [_as_range(item) for item in candidate]
    sections = getattr(notes, "sections", None)
    if sections:
        return ranges_from_sections(sections)
    return []
