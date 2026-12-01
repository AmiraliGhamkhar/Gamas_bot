"""Global Outline as an explicit, authoritative planning stage.

Requirement #7: the project already contains Global Outline functionality. This
module does **not** replace it -- it makes it explicit and authoritative as a
planning artifact while keeping the canonical source authoritative.

Two artifacts are produced here:

``OutlinePlan``
    The flattened, validated outline: one entry per planned section with the
    fields the downstream generator needs -- ``section_id``, ``title``,
    ``topic``, ``source_start``, ``source_end``, ``key_concepts``,
    ``dependencies`` and ``expected_content``. The outline *organizes* the
    source; it never invents source content.

``CoverageMap``
    The explicit map from planned sections to canonical source intervals. Its
    union MUST equal ``[0, N]``. This is the artefact the Coverage Map stage
    of the pipeline consumes and the Final Verification stage re-checks.

The canonical source remains the source of truth; the Global Outline is the
*planning* source of truth.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .coverage import CoverageSummary, SourceRange, build_coverage

__all__ = [
    "OutlinePlan",
    "OutlineEntry",
    "CoverageMap",
    "build_outline_plan",
    "build_coverage_map",
    "plan_from_metadata",
]


@dataclass(frozen=True, slots=True)
class OutlineEntry:
    """One planned section of the Global Outline.

    Attributes:
        section_id: stable identifier of the planned section.
        title: section title.
        topic: the topic the section must cover (the outline description).
        source_start: inclusive start offset in the canonical source.
        source_end: exclusive end offset in the canonical source.
        key_concepts: concepts the section must explain.
        dependencies: ids of sections whose content this section builds on.
        expected_content: the content the section is expected to contain.
        required_dimensions: pedagogical dimensions required by the source.
        important_numbers: numeric facts that must survive into the section.
        chapter_id: the chapter this section belongs to.
    """

    section_id: str
    title: str
    topic: str
    source_start: int
    source_end: int
    key_concepts: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()
    expected_content: str = ""
    required_dimensions: tuple[str, ...] = ()
    important_numbers: tuple[str, ...] = ()
    chapter_id: str = ""

    @property
    def source_range(self) -> SourceRange:
        return SourceRange(self.source_start, self.source_end)

    @property
    def length(self) -> int:
        return self.source_end - self.source_start


@dataclass(frozen=True, slots=True)
class OutlinePlan:
    """The validated Global Outline, flattened into ordered sections."""

    title: str
    entries: tuple[OutlineEntry, ...]
    #: Source-unit ranges the outline was built from (``u<start>-<end>`` ids).
    unit_ranges: tuple[SourceRange, ...] = ()

    def __len__(self) -> int:
        return len(self.entries)

    def __iter__(self):
        return iter(self.entries)


@dataclass(slots=True)
class CoverageMap:
    """The explicit planned-section -> canonical-source coverage map.

    ``ranges`` is the union of every planned section's source interval. The
    coverage invariant (``union == [0, N]``) is enforced by
    :meth:`assert_complete`.
    """

    source_length: int
    entries: tuple[OutlineEntry, ...] = ()
    ranges: tuple[SourceRange, ...] = ()
    summary: CoverageSummary | None = None

    @property
    def complete(self) -> bool:
        return bool(self.summary.complete) if self.summary is not None else False

    @property
    def missing_length(self) -> int:
        return self.summary.missing_length if self.summary is not None else self.source_length

    def assert_complete(self, *, label: str = "canonical source") -> None:
        """Raise :class:`~gamas_bot.booklet.coverage.SourceCoverageError` on a gap."""
        if self.summary is None:
            raise AssertionError("coverage map was not computed")
        self.summary.assert_complete(label=label)


def _unit_ranges_from_metadata(
    metadata: Mapping[str, Any] | None,
) -> tuple[SourceRange, ...]:
    """Extract the ordered source-unit ranges recorded next to the outline."""
    if not metadata:
        return ()
    artifact = metadata.get("global_outline")
    if not artifact:
        return ()
    try:
        import json

        payload = json.loads(artifact)
    except (TypeError, ValueError):
        return ()
    ranges: list[SourceRange] = []
    for unit in payload.get("units", ()):  # type: ignore[union-attr]
        try:
            start = int(unit["start"])
            end = int(unit["end"])
        except (KeyError, TypeError, ValueError):
            continue
        ranges.append(SourceRange(start, end))
    return tuple(ranges)


def _as_strings(value: Any) -> tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(str(item) for item in value if isinstance(item, str))
    return ()


def build_outline_plan(
    outline: Mapping[str, Any],
    unit_ranges: Sequence[SourceRange],
) -> OutlinePlan:
    """Flatten a validated Global Outline into an ordered :class:`OutlinePlan`.

    ``unit_ranges`` maps the outline's ``source_unit_ids`` (of the form
    ``u<start>-<end>``) to their canonical source intervals. Each planned
    section inherits the union of the intervals it references.
    """
    by_id: dict[str, SourceRange] = {}
    for rng in unit_ranges:
        by_id[f"u{rng.start}-{rng.end}"] = rng

    entries: list[OutlineEntry] = []
    for chapter in outline.get("chapters", ()):  # type: ignore[union-attr]
        chapter_id = str(chapter.get("id", ""))
        for topic in chapter.get("topics", ()):
            refs = _as_strings(topic.get("source_unit_ids"))
            ranges = [by_id[ref] for ref in refs if ref in by_id]
            if not ranges:
                # A reference without a known interval would silently lose
                # source coverage; skip the entry rather than invent a range.
                continue
            start = min(r.start for r in ranges)
            end = max(r.end for r in ranges)
            entries.append(
                OutlineEntry(
                    section_id=str(topic.get("id", "")),
                    title=str(topic.get("title", "")),
                    topic=str(topic.get("description", "")),
                    source_start=start,
                    source_end=end,
                    key_concepts=_as_strings(topic.get("key_terms")),
                    dependencies=_as_strings(topic.get("dependencies")),
                    expected_content=str(topic.get("description", "")),
                    required_dimensions=_as_strings(topic.get("required_dimensions")),
                    important_numbers=_as_strings(topic.get("important_numbers")),
                    chapter_id=chapter_id,
                )
            )
    return OutlinePlan(
        title=str(outline.get("title", "")),
        entries=tuple(entries),
        unit_ranges=tuple(unit_ranges),
    )


def build_coverage_map(
    plan: OutlinePlan,
    source_length: int,
    *,
    label: str = "canonical source",
) -> CoverageMap:
    """Build the explicit Coverage Map of a Global Outline.

    The map is computed from the *planned* source intervals, so it proves the
    outline organizes the entire canonical source before any section is
    written.
    """
    ranges = tuple(entry.source_range for entry in plan.entries)
    summary = build_coverage(ranges, source_length, label=label)
    return CoverageMap(
        source_length=source_length,
        entries=plan.entries,
        ranges=ranges,
        summary=summary,
    )


def plan_from_metadata(
    metadata: Mapping[str, Any] | None,
    source_length: int,
    *,
    label: str = "canonical source",
) -> CoverageMap | None:
    """Build a :class:`CoverageMap` from a plan's ``global_outline`` metadata.

    Returns ``None`` when no outline was recorded (the deterministic planner
    path), so callers can distinguish "no outline" from "outline with a gap".
    """
    if not metadata or not metadata.get("global_outline"):
        return None
    import json

    try:
        payload = json.loads(metadata["global_outline"])
    except (TypeError, ValueError):
        return None
    outline = payload.get("outline")
    if not isinstance(outline, dict):
        return None
    unit_ranges = _unit_ranges_from_metadata(metadata)
    plan = build_outline_plan(outline, unit_ranges)
    return build_coverage_map(plan, source_length, label=label)
