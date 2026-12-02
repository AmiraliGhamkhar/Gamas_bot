"""Events and exact source intervals for topic-first booklet mapping."""
from __future__ import annotations

import json
import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from .document_model import PLAN_SCHEMA_VERSION, ContentPlan, NormalizedDocument, SourceRange
from .transcript import sentence_spans, starts_a_topic


@dataclass(frozen=True, slots=True)
class SemanticUnit:
    topic_id: str
    title: str
    parent_id: str | None
    source_range: SourceRange
    # Optional orientation, never part of this unit's evidence or coverage.
    preceding_context: SourceRange | None = None
    # Ordered topic IDs/titles when consecutive small topics are packed into
    # one provider request. Empty tuple means a single topic (topic_id/title).
    packed_topic_ids: tuple[str, ...] = ()
    packed_titles: tuple[str, ...] = ()

    @property
    def covered_topic_ids(self) -> tuple[str, ...]:
        return self.packed_topic_ids or (self.topic_id,)

    @property
    def covered_titles(self) -> tuple[str, ...]:
        return self.packed_titles or (self.title,)


def chapter_map_for_plan(plan: ContentPlan) -> dict[str, str]:
    """Map each planned topic ID to its chapter ID from Global Outline or plan hierarchy.

    Handles malformed or incomplete ``global_outline`` metadata safely by
    falling back to each topic's root ``parent_id`` (or its own ``topic.id``).
    """
    result: dict[str, str] = {}
    raw_outline = dict(plan.metadata).get("global_outline")
    if raw_outline:
        try:
            artifact = json.loads(raw_outline)
            outline = artifact.get("outline") if isinstance(artifact, dict) else None
            chapters = outline.get("chapters") if isinstance(outline, dict) else None
            if isinstance(chapters, list):
                by_title = {topic.title: topic.id for topic in plan.topics if topic.title}
                for ch_idx, chapter in enumerate(chapters, 1):
                    if not isinstance(chapter, dict):
                        continue
                    ch_id = str(chapter.get("id") or f"ch{ch_idx:02d}").strip()
                    for item in chapter.get("topics") or ():
                        if not isinstance(item, dict):
                            continue
                        tid = item.get("id")
                        if isinstance(tid, str) and tid:
                            result[tid] = ch_id
                        else:
                            title = str(item.get("title") or "").strip()
                            if title and title in by_title:
                                result[by_title[title]] = ch_id
        except (ValueError, TypeError, KeyError):
            result.clear()

    by_id = {topic.id: topic for topic in plan.topics}
    for topic in plan.topics:
        if topic.id in result:
            continue
        root = topic
        seen: set[str] = {root.id}
        while root.parent_id and root.parent_id in by_id and root.parent_id not in seen:
            root = by_id[root.parent_id]
            seen.add(root.id)
        result[topic.id] = root.id
    return result


def pack_semantic_units(
    source: SemanticSource,
    units: Sequence[SemanticUnit],
    *,
    target_chars: int,
    fits: Callable[[str], bool] | None = None,
    chapter_by_topic: Mapping[str, str] | None = None,
) -> list[SemanticUnit]:
    """Pack consecutive small units in source order up to ``target_chars``.

    Preserves exact contiguous source offsets and every ``source_block_id``
    while keeping the request count bounded (typically 1–3 calls for sources up
    to ~50k chars instead of one request per page, slide, or short topic).
    When ``chapter_by_topic`` is supplied, units from different chapters are
    never packed into the same generation unit.
    """
    if target_chars <= 0 or len(units) <= 1:
        return list(units)

    def flush(group: list[SemanticUnit]) -> SemanticUnit:
        if len(group) == 1:
            return group[0]
        first, last = group[0], group[-1]
        block_ids = tuple(
            dict.fromkeys(bid for unit in group for bid in unit.source_range.block_ids)
        )
        # Deduplicate by identity, not by title: distinct source topics can
        # legitimately have the same heading. Keep titles aligned with IDs.
        topics: dict[str, str] = {}
        for unit in group:
            for topic_id, title in zip(unit.covered_topic_ids, unit.covered_titles, strict=True):
                topics.setdefault(topic_id, title)
        topic_ids = tuple(topics)
        titles = tuple(topics.values())
        return SemanticUnit(
            topic_id=first.topic_id,
            title=first.title,
            parent_id=first.parent_id,
            source_range=SourceRange(
                first.source_range.start_offset,
                last.source_range.end_offset,
                block_ids,
            ),
            preceding_context=first.preceding_context,
            packed_topic_ids=topic_ids if len(topic_ids) > 1 else (),
            packed_titles=titles if len(topic_ids) > 1 else (),
        )

    packed: list[SemanticUnit] = []
    group: list[SemanticUnit] = [units[0]]
    for unit in units[1:]:
        start = group[0].source_range.start_offset
        prev_end = group[-1].source_range.end_offset
        end = unit.source_range.end_offset
        contiguous = unit.source_range.start_offset == prev_end
        within_target = end - start <= target_chars
        same_chapter = (
            chapter_by_topic is None
            or chapter_by_topic.get(group[0].topic_id) == chapter_by_topic.get(unit.topic_id)
        )
        if contiguous and within_target and same_chapter and (fits is None or fits(source.text[start:end])):
            group.append(unit)
        else:
            packed.append(flush(group))
            group = [unit]
    packed.append(flush(group))
    return packed


@dataclass(frozen=True, slots=True)
class SemanticRecovery:
    topic_id: str
    reason: str
    original: SourceRange
    replacements: tuple[SourceRange, ...]


def build_semantic_topics(document: NormalizedDocument, plan: ContentPlan) -> list[SemanticUnit]:
    """Use the complete ordered plan, with no size-based packing across topics.

    Normalized blocks retain page, slide and section identity. A parent's own
    source runs before its children; child source is not repeated in the parent.
    """
    plan.validate(document)
    if plan.schema_version != PLAN_SCHEMA_VERSION or any(not topic.source_ranges for topic in plan.topics):
        raise ValueError("semantic segmentation requires a range-backed plan")
    units = [SemanticUnit(
        topic.id, topic.title, topic.parent_id,
        SourceRange(topic.source_ranges[0].start_offset, topic.source_ranges[-1].end_offset, topic.source_block_ids),
    ) for topic in plan.topics]

    # The presentation adapter emits a structural document label before the
    # first slide. Attach this label to the first slide, not a paid empty
    # lesson. Never coalesce a preamble that contains actual source prose.
    if document.source_type == "pptx" and len(units) > 1:
        wrapper, first_slide = units[:2]
        prefix = document.text[:wrapper.source_range.end_offset].strip()
        if first_slide.title.startswith("اسلاید ") and prefix in {
            "## متن اسلایدها", "## متن اسلایدها و گفتار ارائه به تفکیک اسلاید",
        }:
            first = replace(first_slide, source_range=SourceRange(
                0, first_slide.source_range.end_offset,
                wrapper.source_range.block_ids + first_slide.source_range.block_ids,
            ))
            units = [replace(unit, parent_id=None) if unit.parent_id == wrapper.topic_id else unit
                     for unit in [first, *units[2:]]]
    return units


_PARAGRAPH = re.compile(r"\n[ \t]*\n+")
_LINE = re.compile(r"\n")
_SPACE = re.compile(r"\s+")

# Continuation markers indicating that the text immediately following a cut
# belongs to the preceding educational unit (example, mechanism step,
# comparison, explanation/elaboration, or Markdown table row).
_CONTINUATION_START = re.compile(
    r"^\s*(?:"
    # Examples following a concept/definition
    r"(?:مثال|برای\s+مثال|به\s+عنوان\s+مثال|مثلاً|مثلا|نمونه\s*[:：]|"
    r"example\s*[:：]|for\s+example\b|e\.g\.)|"
    # Mechanism / procedure steps (step 2+, numbered continuations, sequential adverbs)
    r"(?:مرحله[ٔ‌ی]?\s*(?:[۲-۹]|[1-9]\d|[2-9]|دوم|سوم|چهارم|پنجم|بعدی|نهایی)|"
    r"(?:گام|قدم)\s*(?:[۲-۹]|[1-9]\d|[2-9]|دوم|سوم|چهارم|پنجم|بعدی)|"
    r"step\s*(?:[2-9]|[1-9]\d)|"
    r"(?:[۲-۹]|[1-9]\d|[2-9])\s*[.)\-–:]\s+|"
    r"(?:سپس|پس\s+از\s+آن|در\s+مرحله[ٔ‌ی]?\s+بعد|در\s+ادامه|نهایتاً|در\s+نهایت)\b|"
    r"(?:then|next|after\s+that|subsequently|finally)[,\s])|"
    # Comparisons & contrasts
    r"(?:در\s+مقایسه\s+با|برخلاف|در\s+مقابل|اما\s+در|تفاوت\s+(?:آن|این|اصلی)|"
    r"in\s+contrast\b|whereas\b|compared\s+(?:to|with)\b|unlike\b)|"
    # Explanations / causal elaborations
    r"(?:یعنی|به\s+عبارت\s+دیگر|علت\s+این|زیرا|چون|بنابراین|در\s+نتیجه|"
    r"that\s+is\b|in\s+other\s+words\b|because\b|therefore\b|thus\b)|"
    # Markdown table row continuation
    r"\|)" ,
    re.IGNORECASE,
)


def _breaks_educational_unit(text: str, cut: int) -> bool:
    """Return True if cutting at ``cut`` splits an example, step, comparison, explanation, or table."""
    if cut <= 0 or cut >= len(text):
        return False
    following = text[cut:cut + 120]
    if _CONTINUATION_START.match(following):
        return True
    return False


class SemanticSource:
    """Indexes the canonical source once so subdivisions preserve actual block IDs."""

    def __init__(self, document: NormalizedDocument) -> None:
        self.text = document.text
        self.blocks = document.source_blocks
        self.blocks_by_id = {block.id: block for block in self.blocks}
        self.locators_by_id = {unit.unit_id: unit.locator for unit in document.units if unit.locator}
        self.starts = tuple(block.start_offset for block in self.blocks)
        self.ends = tuple(block.end_offset for block in self.blocks)

    def span(self, start: int, end: int) -> SourceRange:
        if not 0 <= start < end <= len(self.text):
            raise ValueError("semantic source range is out of bounds")
        left = bisect_right(self.ends, start)
        right = bisect_left(self.starts, end)
        return SourceRange(start, end, tuple(block.id for block in self.blocks[left:right]))

    def body(self, unit: SemanticUnit) -> str:
        span = unit.source_range
        return self.text[span.start_offset:span.end_offset]

    def _cut(self, start: int, end: int, target: int, *, minimum: int) -> int:
        """Rightmost strong boundary near the fitted limit, then a finer cut."""
        relaxed_min = start + max(1, (target - start) // 3)
        left = bisect_left(self.starts, min(minimum, relaxed_min))
        right = bisect_right(self.starts, target)
        at_blocks = [block.start_offset for block in self.blocks[left:right]]
        strong = [block.start_offset for block in self.blocks[left:right]
                  if block.page_number is not None or block.slide_number is not None or block.kind == "section"
                  or starts_a_topic(block.text)]
        text = self.text[start:target + 1]
        # For a single oversized page/block, subtopics can still be separated
        # by paragraphs, heading/list lines, sentences, then token fragments.
        candidates = (
            strong,
            at_blocks,
            (start + match.end() for match in _PARAGRAPH.finditer(text)),
            (start + match.end() for match in _LINE.finditer(text)),
            (start + finish for _, finish in sentence_spans(text)),
            (start + match.end() for match in _SPACE.finditer(text)),
        )
        for cuts in candidates:
            all_cuts = [cut for cut in cuts if relaxed_min <= cut <= target and start < cut < end]
            if not all_cuts:
                continue
            strict_valid = [cut for cut in all_cuts if cut >= minimum]
            cohesive = [cut for cut in strict_valid if not _breaks_educational_unit(self.text, cut)]
            if cohesive:
                return max(cohesive)
            # If every cut in [minimum, target] would split an educational unit
            # (example, step, comparison, explanation, or table), allow backing
            # up slightly to relaxed_min to keep the educational unit intact.
            relaxed_cohesive = [cut for cut in all_cuts if not _breaks_educational_unit(self.text, cut)]
            if relaxed_cohesive:
                return max(relaxed_cohesive)
            if strict_valid:
                return max(strict_valid)
        return target

    def subunit(self, unit: SemanticUnit, start: int, end: int, overlap_chars: int) -> SemanticUnit:
        origin = unit.source_range.start_offset
        context = unit.preceding_context if start == origin else None
        if overlap_chars and start > origin:
            context_start = max(origin, start - overlap_chars)
            # Avoid beginning the orientation excerpt mid-word when possible.
            if context_start > origin and not self.text[context_start - 1].isspace():
                match = _SPACE.search(self.text, context_start, start)
                if match:
                    context_start = match.end()
            if context_start < start:
                context = self.span(context_start, start)
        return replace(unit, source_range=self.span(start, end), preceding_context=context)

    def fit(
        self, units: Sequence[SemanticUnit], fits: Callable[[str], bool], *,
        overlap_chars: int = 0, max_probe_chars: int | None = None,
    ) -> list[SemanticUnit]:
        """Keep fitting topics intact; partition only oversized ones."""
        result: list[SemanticUnit] = []
        for unit in units:
            start, end = unit.source_range.start_offset, unit.source_range.end_offset
            while start < end:
                if (max_probe_chars is None or end - start <= max_probe_chars) and fits(self.text[start:end]):
                    result.append(unit if start == unit.source_range.start_offset else self.subunit(unit, start, end, overlap_chars))
                    break
                lo, hi = start, min(end, start + max_probe_chars + 1) if max_probe_chars is not None else end
                while hi - lo > 1:
                    middle = (lo + hi) // 2
                    if fits(self.text[start:middle]):
                        lo = middle
                    else:
                        hi = middle
                if lo == start:
                    raise ValueError("request has no capacity for a source character")
                cut = self._cut(start, end, lo, minimum=start + max(1, (lo - start) // 2))
                result.append(self.subunit(unit, start, cut, overlap_chars))
                start = cut
        return result

    def bisect(self, unit: SemanticUnit, *, overlap_chars: int = 0) -> tuple[SemanticUnit, ...]:
        """Split an affected unit after a typed provider overflow, not its siblings."""
        start, end = unit.source_range.start_offset, unit.source_range.end_offset
        if end - start < 2:
            return ()
        middle = (start + end) // 2
        # Prefer balanced recovery; an isolated opening header is not enough.
        minimum = start + max(1, (end - start) // 3)
        maximum = min(end - 1, end - (end - start) // 3)
        cut = self._cut(start, end, maximum, minimum=minimum)
        if cut == maximum and not self.text[cut - 1].isspace():
            cut = self._cut(start, end, middle, minimum=start + 1)
            if cut < minimum:
                cut = middle
        return self.subunit(unit, start, cut, overlap_chars), self.subunit(unit, cut, end, overlap_chars)
