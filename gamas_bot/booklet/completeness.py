"""Three independent completeness dimensions for a generated booklet.

The booklet pipeline used to answer "is the booklet complete?" with numbers
that measured *processing*, not *content*:

* the range invariant (every source character was assigned to a request),
* a single ``coverage_score`` ratio mixing structural, presence and evidence
  checks,
* the lexical :func:`~gamas_bot.booklet.evidence.coverage.sentence_coverage`
  proxy (a source sentence "counts" once most of its words appear anywhere in
  the booklet),
* the CR-4 ``notes.assess_completeness`` sentence-overlap count in
  :mod:`gamas_bot.notes`.

A model can receive the whole source and still drop a topic, a definition, a
measured value or a technical term. None of those numbers can see that, and a
high range score must never stand in for content. This module therefore answers
three separate questions, each with its own verdict and its own explicit list
of what is missing:

``Range coverage``
    Does every relevant source range carry a processing assignment *and* a
    provenance path into the artifact? -- reuses
    :func:`gamas_bot.booklet.coverage.build_coverage` for the processing half
    and the per-block provenance already recorded on sections for the artifact
    half.

``Semantic coverage``
    Are the topics, concepts, terminology and relationships the plan (the
    Global Outline's canonical form) requires represented? -- per planned
    topic: the topic exists as an educational node, its planned concepts are
    represented, its required pedagogical dimensions exist, and its
    prerequisites precede it.

``Detail coverage``
    Are the important supporting details preserved? -- per planned topic: the
    planned values/dates/measurements, the critical terms, the extracted
    source facts (definitions, formulas, ...) and the typed detail kinds the
    source evidence requires.

Design rules (deliberately conservative):

* **No composite score.** Each dimension reports its own checked/covered
  counts and a ratio of explicit checks, and every missing item is reported by
  name with its topic, its section and its source blocks. Nothing here folds
  the three dimensions into one percentage, and nothing here treats a ratio as
  proof of completeness.
* **Independent.** :attr:`BookletCompleteness.passed` requires each dimension's
  own completeness; a perfect range report cannot compensate for a missing
  topic or a lost measurement, because there is no value that combines them.
* **Source-grounded and deterministic.** Presence is decided by reusing the
  evidence layer (signal extraction, unit compatibility, registered
  terminology aliases) and the plan's own detectors. No provider call and no
  LLM self-assessment is involved.
* **Additive, never weakening.** This module only *adds* a diagnostic view. It
  does not relax any existing gate; the same artifacts (plan, sections, source
  blocks) are read and every existing verifier keeps its behaviour.

These are the three completeness reports, not the whole acceptance taxonomy:
:mod:`gamas_bot.booklet.verification` separately reports structural validity
and source-grounded content correctness. Together, the two APIs keep all four
pipeline concerns explicit without combining their scores.

Vocabulary used below: a *planned topic* is a
:class:`gamas_bot.document_model.PlanTopic`; a *node* is a content-bearing
booklet section.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from ..document_model import ContentPlan, NormalizedDocument, PlanTopic
from .coverage import CoverageSummary, build_coverage, notes_ranges
from .evidence.signals import (
    Signal,
    _build_signal_lookup,
    _comparison_phrase,
    _covers_lookup,
    content_words,
    extract_signals,
    units_compatible,
)
from .evidence.terminology import _term_matches_text

if TYPE_CHECKING:
    from .models import NoteSection

__all__ = [
    "DIMENSIONS",
    "BookletCompleteness",
    "DetailCoverage",
    "DetailDefect",
    "DetailObligation",
    "RangeCoverage",
    "SectionCompleteness",
    "SemanticCoverage",
    "SemanticDefect",
    "SemanticObligation",
    "assess_booklet_completeness",
    "section_completeness",
]

#: The three independent dimensions, in reporting order.
DIMENSIONS = ("range", "semantic", "detail")

#: A concept/detail phrase is represented when this share of its content words
#: is present. It is a structural floor, not a tuned score: it tolerates the
#: ordinary paraphrase a Persian summary makes while still requiring most of
#: the phrase. Single-word requirements are always matched exactly.
_PHRASE_COVERAGE = 0.6

#: A fact counts as preserved only when *one node sentence* carries at least
#: this share of its content words. Requiring one sentence to carry the fact is
#: what separates detail coverage from the whole-booklet word-bag proxy: a fact
#: scattered across unrelated sentences does not count as stated.
_FACT_SENTENCE_COVERAGE = 0.6

#: Dimensions the Detail dimension owns instead: they are *items* (a value, a
#: term, a definition, a formula) with their own extent, so checking them as a
#: presence flag would only report the same absence twice and less precisely.
_DETAIL_DIMENSIONS = frozenset(
    {"numbers", "units", "dates", "abbreviations", "terminology", "definitions", "formulas"}
)

#: Textual markers for the pedagogical dimensions the plan can require. Values
#: mirror the plan's own detector vocabulary so both layers agree about what a
#: dimension looks like in Persian or English prose.
_DIMENSION_MARKERS: dict[str, str] = {
    "mechanism": r"(?:\b(?:mechanism|pathophysiology|pathway|how it works)\b|مکانیسم|سازوکار|پاتوفیزیولوژی|فرآیند|نحوه عمل|چرخه)",
    "classification": r"(?:\b(?:classification|types of|subtypes|categories|stages)\b|طبقه‌بندی|دسته‌بندی|تقسیم‌بندی|زیرگروه|انواع)",
    "causes_risk_factors": r"(?:\b(?:causes?|etiology|risk factors?|triggers?)\b|علت|علل|اتیولوژی|عوامل خطر|ریسک فاکتور|سبب‌شناسی)",
    "signs_symptoms": r"(?:\b(?:signs?|symptoms?|clinical presentation|manifestations?)\b|علائم|نشانه|تظاهرات|سندرم)",
    "diagnosis_treatment": r"(?:\b(?:diagnosis|treatment|therapy|management|regimen)\b|تشخیص|درمان|دارو|تجویز|پروتکل)",
    "examples_comparisons": r"(?:\b(?:for instance|compared to|versus|difference between)\b|مثال|نمونه|مقایسه|تفاوت|شباهت|در برابر)",
    "practical_relevance": r"(?:\b(?:clinical relevance|practical|application|bedside)\b|کاربرد|بالینی|عملی|نکته کلیدی)",
    "exam_pitfalls": r"(?:\b(?:exam|pitfall|common mistake|caveat|warning)\b|نکته امتحانی|اشتباه رایج|خطای رایج|دام|هشدار|آزمون|کنکور)",
}


# ---------------------------------------------------------------------------
# Report model
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RangeCoverage:
    """Dimension 1 -- processing assignment plus an artifact provenance path.

    ``processing`` is the pipeline's range invariant, reused verbatim from
    :mod:`gamas_bot.booklet.coverage`. ``unreferenced_blocks`` is the half the
    invariant never measured: a processed block that no content-bearing node
    cites has no provenance path into the booklet.
    """

    processing: CoverageSummary
    #: Every non-empty source block and its exact ``[start, end)`` span.
    block_ranges: tuple[tuple[str, tuple[int, int]], ...] = ()
    #: Non-empty blocks no content-bearing node cites.
    unreferenced_blocks: tuple[str, ...] = ()
    #: Cited block ids that do not exist, or that lie outside every range the
    #: booklet recorded as processed.
    invalid_references: tuple[str, ...] = ()
    #: Whether the booklet recorded ``input_ranges`` at all. Without it the
    #: processing half is unmeasurable, which is never "complete".
    provenance_available: bool = True

    @property
    def total(self) -> int:
        return len(self.block_ranges)

    @property
    def referenced(self) -> int:
        return self.total - len(self.unreferenced_blocks)

    @property
    def ratio(self) -> float:
        """Share of processed blocks with a provenance path (``0`` if none)."""
        return self.referenced / self.total if self.total else 0.0

    @property
    def gaps(self) -> tuple[tuple[int, int], ...]:
        return tuple((gap.start, gap.end) for gap in self.processing.gaps)

    @property
    def complete(self) -> bool:
        return (
            self.provenance_available
            and self.processing.complete
            and not self.unreferenced_blocks
            and not self.invalid_references
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "complete": self.complete,
            "processing_complete": self.processing.complete,
            "provenance_available": self.provenance_available,
            "source_length": self.processing.source_length,
            "covered_length": self.processing.covered_length,
            "missing_length": self.processing.missing_length,
            "gaps": [list(gap) for gap in self.gaps],
            "blocks": self.total,
            "referenced_blocks": self.referenced,
            "unreferenced_blocks": list(self.unreferenced_blocks),
            "invalid_references": list(self.invalid_references),
        }


@dataclass(frozen=True, slots=True)
class SemanticObligation:
    """One presence check inside the Semantic dimension."""

    #: ``topic`` | ``concept`` | ``dimension`` | ``dependency``
    kind: str
    topic_id: str
    #: The required item: the topic title, a concept phrase, a dimension name
    #: or a prerequisite topic id.
    item: str
    present: bool


@dataclass(frozen=True, slots=True)
class SemanticDefect:
    """A traceable semantic omission.

    ``code`` is ``missing_topic``, ``missing_concept``, ``missing_dimension`` or
    ``topic_order``. ``source_blocks``/``source_ranges`` point at the source the
    topic was planned from so a repair can quote it; ``section_id`` and
    ``section_index`` point at the node that owns the gap (empty/``-1`` when the
    topic has no node at all).
    """

    code: str
    topic_id: str
    item: str
    detail: str = ""
    section_id: str = ""
    section_index: int = -1
    source_blocks: tuple[str, ...] = ()
    source_ranges: tuple[tuple[int, int], ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "topic_id": self.topic_id,
            "item": self.item,
            "detail": self.detail,
            "section_id": self.section_id,
            "section_index": self.section_index,
            "source_blocks": list(self.source_blocks),
            "source_ranges": [list(span) for span in self.source_ranges],
        }


@dataclass(frozen=True, slots=True)
class SemanticCoverage:
    """Dimension 2 -- are planned topics, concepts and relations present?

    The dimension deliberately says nothing about the *amount* of prose: an
    existing node covers its topic, and only the topic's own planned concepts,
    dimensions and prerequisites are checked individually.
    """

    obligations: tuple[SemanticObligation, ...] = ()
    defects: tuple[SemanticDefect, ...] = ()

    @property
    def total(self) -> int:
        return len(self.obligations)

    @property
    def covered(self) -> int:
        return sum(1 for item in self.obligations if item.present)

    @property
    def ratio(self) -> float:
        return self.covered / self.total if self.total else 1.0

    @property
    def topics(self) -> int:
        return sum(1 for item in self.obligations if item.kind == "topic")

    @property
    def topics_present(self) -> int:
        return sum(1 for item in self.obligations if item.kind == "topic" and item.present)

    @property
    def missing_topics(self) -> tuple[str, ...]:
        return tuple(item.topic_id for item in self.defects if item.code == "missing_topic")

    @property
    def complete(self) -> bool:
        return not self.defects

    def as_dict(self) -> dict[str, object]:
        return {
            "complete": self.complete,
            "topics": self.topics,
            "topics_present": self.topics_present,
            "checks": self.total,
            "covered_checks": self.covered,
            "defects": [item.as_dict() for item in self.defects],
        }


@dataclass(frozen=True, slots=True)
class DetailObligation:
    """One detail-presence check inside the Detail dimension.

    ``kind`` is the detail class (``number``, ``term``, ``fact``, ``structure``)
    and ``source`` names the planning field that produced it
    (``important_numbers``, ``critical_terms``, ``important_facts``,
    ``global_terminology`` or ``source_kind``). ``global_scope`` marks a
    requirement the whole booklet may satisfy (a glossary/review restatement),
    which the per-section view therefore does not report.
    """

    kind: str
    topic_id: str
    label: str
    present: bool
    source: str
    global_scope: bool = False


@dataclass(frozen=True, slots=True)
class DetailDefect:
    """A traceable detail omission.

    ``code`` separates the failures the pipeline must not confuse:
    ``missing_number`` (values, dates, measurements), ``missing_term``
    (terminology), ``missing_detail`` (an extracted definition/formula/fact) and
    ``missing_structure`` (a typed detail kind the source requires but the node
    does not carry).
    """

    code: str
    topic_id: str
    label: str
    source: str
    section_id: str = ""
    section_index: int = -1
    source_blocks: tuple[str, ...] = ()
    source_ranges: tuple[tuple[int, int], ...] = ()
    global_scope: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "topic_id": self.topic_id,
            "label": self.label,
            "source": self.source,
            "section_id": self.section_id,
            "section_index": self.section_index,
            "source_blocks": list(self.source_blocks),
            "source_ranges": [list(span) for span in self.source_ranges],
            "global_scope": self.global_scope,
        }


@dataclass(frozen=True, slots=True)
class DetailCoverage:
    """Dimension 3 -- are the important supporting details preserved?"""

    obligations: tuple[DetailObligation, ...] = ()
    defects: tuple[DetailDefect, ...] = ()

    @property
    def total(self) -> int:
        return len(self.obligations)

    @property
    def covered(self) -> int:
        return sum(1 for item in self.obligations if item.present)

    @property
    def ratio(self) -> float:
        return self.covered / self.total if self.total else 1.0

    def counts(self, kind: str) -> tuple[int, int]:
        checked = [item for item in self.obligations if item.kind == kind]
        return sum(1 for item in checked if item.present), len(checked)

    @property
    def complete(self) -> bool:
        return not self.defects

    def as_dict(self) -> dict[str, object]:
        return {
            "complete": self.complete,
            "checks": self.total,
            "covered_checks": self.covered,
            "numbers": list(self.counts("number")),
            "terms": list(self.counts("term")),
            "facts": list(self.counts("fact")),
            "structures": list(self.counts("structure")),
            "defects": [item.as_dict() for item in self.defects],
        }


@dataclass(frozen=True, slots=True)
class SectionCompleteness:
    """One node's own coverage: what that section had to carry.

    ``semantic`` and ``detail`` hold only the checks whose topic this node
    owns, evaluated against this node alone. A node never inherits another
    node's results, so :meth:`BookletCompleteness.section` answers "is this
    section complete?" without reference to the rest of the booklet.
    """

    key: str
    heading: str
    topic_ids: tuple[str, ...] = ()
    source_blocks: tuple[str, ...] = ()
    source_ranges: tuple[tuple[int, int], ...] = ()
    semantic: SemanticCoverage = field(default_factory=SemanticCoverage)
    detail: DetailCoverage = field(default_factory=DetailCoverage)

    @property
    def passed(self) -> bool:
        return self.semantic.complete and self.detail.complete

    def as_dict(self) -> dict[str, object]:
        return {
            "key": self.key,
            "heading": self.heading,
            "topic_ids": list(self.topic_ids),
            "source_blocks": list(self.source_blocks),
            "source_ranges": [list(span) for span in self.source_ranges],
            "passed": self.passed,
            "semantic": self.semantic.as_dict(),
            "detail": self.detail.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class BookletCompleteness:
    """The three dimensions, computed globally and per section.

    There is intentionally no aggregate score. The three reports are the
    answer, and :meth:`defects` returns their union as one traceable list.
    """

    title: str = ""
    source_length: int = 0
    range: RangeCoverage = field(default_factory=lambda: RangeCoverage(build_coverage((), 0)))
    semantic: SemanticCoverage = field(default_factory=SemanticCoverage)
    detail: DetailCoverage = field(default_factory=DetailCoverage)
    sections: tuple[SectionCompleteness, ...] = ()

    @property
    def passed(self) -> bool:
        """All three dimensions complete -- independently, never on average."""
        return self.range.complete and self.semantic.complete and self.detail.complete

    def section(self, key: str) -> SectionCompleteness | None:
        return next((item for item in self.sections if item.key == key), None)

    def defects(self) -> tuple[dict[str, object], ...]:
        """Every defect of every dimension, tagged with its dimension."""
        rows: list[dict[str, object]] = []
        for gap_start, gap_end in self.range.gaps:
            rows.append({
                "dimension": "range", "code": "missing_range",
                "source_ranges": [[gap_start, gap_end]],
            })
        for block_id in self.range.unreferenced_blocks:
            rows.append({
                "dimension": "range", "code": "unreferenced_block", "source_blocks": [block_id],
            })
        for block_id in self.range.invalid_references:
            rows.append({
                "dimension": "range", "code": "invalid_reference", "source_blocks": [block_id],
            })
        if not self.range.provenance_available:
            rows.append({"dimension": "range", "code": "missing_provenance"})
        rows.extend({"dimension": "semantic", **item.as_dict()} for item in self.semantic.defects)
        rows.extend({"dimension": "detail", **item.as_dict()} for item in self.detail.defects)
        return tuple(rows)

    def as_dict(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "title": self.title,
            "source_length": self.source_length,
            "range": self.range.as_dict(),
            "semantic": self.semantic.as_dict(),
            "detail": self.detail.as_dict(),
            "sections": [item.as_dict() for item in self.sections],
        }


# ---------------------------------------------------------------------------
# Internal model
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Node:
    """A content-bearing booklet section with its resolved evidence."""

    index: int
    key: str
    section_id: str
    heading: str
    topic_ids: tuple[str, ...]
    block_ids: tuple[str, ...]
    ranges: tuple[tuple[int, int], ...]
    text: str
    sentences: tuple[str, ...]
    sentence_words: tuple[frozenset[str], ...]
    words: frozenset[str]
    signals: frozenset[Signal]
    definition_terms: frozenset[str]
    structured: frozenset[str]


@dataclass(frozen=True, slots=True)
class _Requirement:
    """One requirement, with the nodes that may satisfy it.

    ``check`` answers the per-node question (the per-section view uses it
    directly); ``global_scope`` marks requirements only the whole booklet can
    answer, which are never attributed to a single section.
    """

    dimension: str
    kind: str
    code: str
    topic_id: str
    item: str
    source: str
    detail: str
    owners: tuple[_Node, ...]
    check: Callable[[_Node], bool]
    global_scope: bool = False
    #: The topic's own source, used when no node exists to point at.
    source_blocks: tuple[str, ...] = ()
    source_ranges: tuple[tuple[int, int], ...] = ()

    @property
    def present(self) -> bool:
        return any(self.check(node) for node in self.owners)

    def owner(self) -> _Node | None:
        """The node a defect should point at: the first unsatisfied owner."""
        for node in self.owners:
            if not self.check(node):
                return node
        return None


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def assess_booklet_completeness(
    notes: object,
    document: NormalizedDocument,
    plan: ContentPlan,
    *,
    source_text: str | None = None,
) -> BookletCompleteness:
    """Measure the three independent coverage dimensions for ``notes``.

    Args:
        notes: the generated booklet; its ``sections`` are the nodes.
        document: the normalized source the plan was built from; its blocks
            supply the ranges and the reference text.
        plan: the authoritative plan (the Global Outline's canonical form).
        source_text: canonical source text for range measurement when it
            differs from ``document.text`` (the pipeline's pre-normalization
            transcript). It only affects the range half.

    Returns:
        A :class:`BookletCompleteness` describing the booklet. Nothing is
        raised: an incomplete booklet is described, not rejected, so the caller
        keeps deciding how a defect affects delivery (existing gates are
        unchanged).
    """
    text = source_text if source_text is not None else document.text
    blocks = _block_ranges(document)
    sections = tuple(getattr(notes, "sections", ()) or ())
    nodes = _build_nodes(sections, plan, blocks)
    requirements = _requirements(plan, nodes, document)

    range_report = _range_coverage(notes, text, blocks, nodes)
    return BookletCompleteness(
        title=str(getattr(notes, "title", "") or ""),
        source_length=len(text),
        range=range_report,
        semantic=_semantic(requirements),
        detail=_detail(requirements),
        sections=_per_section(nodes, requirements),
    )


def section_completeness(
    notes: object,
    document: NormalizedDocument,
    plan: ContentPlan,
    *,
    source_text: str | None = None,
) -> tuple[SectionCompleteness, ...]:
    """The per-section view of :func:`assess_booklet_completeness` alone."""
    return assess_booklet_completeness(notes, document, plan, source_text=source_text).sections


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------


def _section_plain_text(section: "NoteSection") -> str:
    from .models import section_plain_text

    return section_plain_text(section)


def _section_has_content(section: "NoteSection") -> bool:
    from .models import section_plain_text

    return bool(section_plain_text(replace(section, heading="")).strip())


def _structured_kinds(section: "NoteSection") -> frozenset[str]:
    """Typed block kinds a node actually carries."""
    kinds: set[str] = set()
    if getattr(section, "definitions", ()):
        kinds.add("definitions")
    if getattr(section, "formulas", ()):
        kinds.add("formulas")
    if getattr(section, "examples", ()):
        kinds.add("examples")
    if getattr(section, "steps", ()):
        kinds.add("steps")
    if getattr(section, "all_tables", ()):
        kinds.add("tables")
    return frozenset(kinds)


def _block_ranges(document: NormalizedDocument) -> dict[str, tuple[int, int]]:
    """Non-empty source blocks and their exact ``[start, end)`` spans."""
    return {
        block.id: (block.start_offset, block.end_offset)
        for block in document.source_blocks
        if block.text.strip()
    }


def _node_key(section: "NoteSection", index: int) -> str:
    return str(getattr(section, "section_id", "") or "") or f"section:{index}"


def _build_nodes(
    sections: Sequence["NoteSection"],
    plan: ContentPlan,
    blocks: dict[str, tuple[int, int]],
) -> tuple[_Node, ...]:
    """Turn content-bearing sections into evidence-bearing nodes.

    A node's topic ownership is its declared ``topic_id`` first, then every
    topic whose source blocks it cites (the same attribution the verifier
    uses). Its ranges come from those block ids, never from bookkeeping.
    """
    from .evidence.signals import split_sentences

    owner_by_block: dict[str, list[str]] = {}
    for topic in plan.topics:
        for block_id in topic.unit_ids:
            owner_by_block.setdefault(block_id, []).append(topic.id)

    nodes: list[_Node] = []
    for index, section in enumerate(sections):
        if not _section_has_content(section):
            continue
        content = _section_plain_text(section)
        block_ids = tuple(str(block_id) for block_id in getattr(section, "source_block_ids", ()) or ())
        topic_ids: list[str] = []
        declared = str(getattr(section, "topic_id", "") or "")
        if declared:
            topic_ids.append(declared)
        for block_id in block_ids:
            for topic_id in owner_by_block.get(block_id, ()):
                if topic_id not in topic_ids:
                    topic_ids.append(topic_id)
        sentences = tuple(split_sentences(content))
        nodes.append(_Node(
            index=index,
            key=_node_key(section, index),
            section_id=str(getattr(section, "section_id", "") or ""),
            heading=str(getattr(section, "heading", "") or ""),
            topic_ids=tuple(topic_ids),
            block_ids=block_ids,
            ranges=_spans(block_ids, blocks),
            text=content,
            sentences=sentences,
            sentence_words=tuple(content_words(sentence) for sentence in sentences),
            words=content_words(content),
            signals=frozenset(extract_signals(content)),
            definition_terms=frozenset(
                _comparison_phrase(definition.term)
                for definition in getattr(section, "definitions", ()) or ()
            ),
            structured=_structured_kinds(section),
        ))
    return tuple(nodes)


def _spans(block_ids: Iterable[str], blocks: dict[str, tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    return tuple(sorted({blocks[block_id] for block_id in block_ids if block_id in blocks}))


# ---------------------------------------------------------------------------
# Dimension 1 -- range coverage
# ---------------------------------------------------------------------------


def _range_coverage(
    notes: object,
    text: str,
    blocks: dict[str, tuple[int, int]],
    nodes: Sequence[_Node],
) -> RangeCoverage:
    ranges = notes_ranges(notes)
    processing = build_coverage(ranges, len(text))
    cited = tuple(dict.fromkeys(block_id for node in nodes for block_id in node.block_ids))
    cited_known = {block_id for block_id in cited if block_id in blocks}
    unreferenced = tuple(block_id for block_id in blocks if block_id not in cited_known)
    invalid = tuple(block_id for block_id in cited if not _reference_valid(block_id, blocks, processing))
    return RangeCoverage(
        processing=processing,
        block_ranges=tuple((block_id, blocks[block_id]) for block_id in blocks),
        unreferenced_blocks=unreferenced,
        invalid_references=invalid,
        provenance_available=bool(ranges),
    )


def _reference_valid(block_id: str, blocks: dict[str, tuple[int, int]], processing: CoverageSummary) -> bool:
    """A citation is valid when it names a real block inside processed ranges."""
    span = blocks.get(block_id)
    if span is None:
        return False
    if not processing.ranges:
        return False
    return any(rng.start <= span[0] and span[1] <= rng.end for rng in processing.ranges)


# ---------------------------------------------------------------------------
# Requirement construction
# ---------------------------------------------------------------------------


def _requirements(
    plan: ContentPlan,
    nodes: Sequence[_Node],
    document: NormalizedDocument,
) -> tuple[_Requirement, ...]:
    """Every semantic and detail requirement, each bound to its owning nodes."""
    by_topic: dict[str, list[_Node]] = {}
    for node in nodes:
        for topic_id in node.topic_ids:
            by_topic.setdefault(topic_id, []).append(node)
    order = {topic.id: position for position, topic in enumerate(plan.topics)}

    requirements: list[_Requirement] = []
    for topic in plan.topics:
        owners = tuple(by_topic.get(topic.id, ()))
        if not owners:
            requirements.append(_Requirement(
                dimension="semantic", kind="topic", code="missing_topic", topic_id=topic.id,
                item=topic.title, source="title",
                detail="the planned topic has no content-bearing section",
                owners=(), check=lambda _node: False,
                source_blocks=topic.unit_ids,
                source_ranges=tuple(
                    (span.start_offset, span.end_offset) for span in topic.source_ranges
                ),
            ))
            # Without a node, per-item checks would only restate the same
            # absence; the topic-level defect is the actionable finding.
            continue
        requirements.append(_Requirement(
            dimension="semantic", kind="topic", code="missing_topic", topic_id=topic.id,
            item=topic.title, source="title", detail="", owners=owners, check=lambda _node: True,
        ))
        requirements.extend(_semantic_requirements(topic, owners, order, by_topic))
        requirements.extend(_detail_requirements(topic, owners))
    requirements.extend(_global_requirements(plan, nodes))
    return tuple(requirements)


def _semantic_requirements(
    topic: PlanTopic,
    owners: tuple[_Node, ...],
    order: dict[str, int],
    by_topic: dict[str, list[_Node]],
) -> list[_Requirement]:
    requirements: list[_Requirement] = []
    for concept in dict.fromkeys(topic.concepts):
        if not _checkable(concept):
            continue
        requirements.append(_Requirement(
            dimension="semantic", kind="concept", code="missing_concept",
            topic_id=topic.id, item=concept, source="concepts",
            detail="the topic's planned concept is not represented",
            owners=owners,
            check=_checker(_present_in, concept),
        ))
    for dimension in topic.required_dimensions:
        # Dimensions that name an item (a value, a term, a definition) are the
        # Detail dimension's business: reporting them here too would state the
        # same absence twice and less precisely.
        if dimension in _DETAIL_DIMENSIONS:
            continue
        requirements.append(_Requirement(
            dimension="semantic", kind="dimension", code="missing_dimension",
            topic_id=topic.id, item=dimension, source="required_dimensions",
            detail="the dimension the source supports is absent from the topic's nodes",
            owners=owners,
            check=_checker(_dimension_present, dimension),
        ))
    for dependency in dict.fromkeys(topic.depends_on):
        if dependency not in order:
            continue
        prerequisites = tuple(by_topic.get(dependency, ()))

        def ordered(node: _Node, dependency: str = dependency, prerequisites=prerequisites) -> bool:
            # A prerequisite only constrains the booklet when both topics have
            # nodes; comparing positions keeps it independent of section order
            # inside one topic.
            return not prerequisites or prerequisites[0].index <= node.index

        requirements.append(_Requirement(
            dimension="semantic", kind="dependency", code="topic_order",
            topic_id=topic.id, item=dependency, source="depends_on",
            detail="the prerequisite topic appears after the topic that depends on it",
            owners=owners, check=ordered,
        ))
    return requirements


def _detail_requirements(topic: PlanTopic, owners: tuple[_Node, ...]) -> list[_Requirement]:
    requirements: list[_Requirement] = []
    for label in dict.fromkeys(topic.important_numbers):
        requirements.append(_Requirement(
            dimension="detail", kind="number", code="missing_number",
            topic_id=topic.id, item=label, source="important_numbers", detail="",
            owners=owners,
            check=_checker(_number_present, label),
        ))
    for term in dict.fromkeys(topic.critical_terms):
        if not _checkable(term):
            continue
        requirements.append(_Requirement(
            dimension="detail", kind="term", code="missing_term",
            topic_id=topic.id, item=term, source="critical_terms",
            detail="the planned term is not present in the topic's nodes",
            owners=owners,
            check=_checker(_term_present, term),
        ))
    for fact in dict.fromkeys(topic.important_facts):
        if not fact.strip():
            continue
        requirements.append(_Requirement(
            dimension="detail", kind="fact", code="missing_detail",
            topic_id=topic.id, item=fact, source="important_facts",
            detail="no node sentence carries the extracted source fact",
            owners=owners,
            check=_checker(_fact_present, fact),
        ))
    if "formulas" in topic.required_dimensions and not any("formulas" in node.structured for node in owners):
        requirements.append(_Requirement(
            dimension="detail", kind="structure", code="missing_structure",
            topic_id=topic.id, item="formulas", source="source_kind",
            detail="the source states a formula but no node carries one",
            owners=owners, check=_has_formula,
        ))
    return requirements


def _global_requirements(plan: ContentPlan, nodes: Sequence[_Node]) -> list[_Requirement]:
    """Booklet-level terminology from the plan, checked against every node.

    ``ContentPlan.global_terminology`` is the plan's own declared vocabulary.
    It is a booklet-level requirement (a glossary entry or the closing review
    may legitimately carry it), so these checks never appear in a per-section
    verdict.
    """
    if not nodes:
        return []
    # Vocabulary a topic already requires is checked once, at topic scope.
    owned = {
        term
        for topic in plan.topics
        for term in (*topic.critical_terms, *topic.concepts)
    }
    requirements: list[_Requirement] = []
    for term in dict.fromkeys(plan.global_terminology):
        if term in owned or not _checkable(term):
            continue
        requirements.append(_Requirement(
            dimension="detail", kind="term", code="missing_term",
            topic_id="", item=term, source="global_terminology",
            detail="the plan's global terminology is absent from the booklet",
            owners=tuple(nodes), global_scope=True,
            check=_corpus_check(tuple(nodes), _checker(_term_present, term)),
        ))
    return requirements


def _corpus_check(nodes: tuple[_Node, ...], predicate: Callable[[_Node], bool]) -> Callable[[_Node], bool]:
    """Evaluate a per-node predicate once over the booklet's combined text."""

    def check(_node: _Node) -> bool:
        return any(predicate(node) for node in nodes)

    return check


# ---------------------------------------------------------------------------
# Presence predicates
# ---------------------------------------------------------------------------


def _checker(predicate: Callable[[_Node, str], bool], argument: str) -> Callable[[_Node], bool]:
    """Bind a predicate's requirement item, keeping the node check typed."""

    def check(node: _Node) -> bool:
        return predicate(node, argument)

    return check


def _has_formula(node: _Node) -> bool:
    return "formulas" in node.structured


def _checkable(item: str) -> bool:
    """Whether a planned item carries enough content to be a real requirement."""
    return bool(content_words(item))


def _present_in(node: _Node, phrase: str) -> bool:
    """Term/concept presence, reusing the evidence layer's matching rules.

    A phrase is present when (a) all of its hard signals (Latin terms, numbers)
    appear in the node, (b) it matches a registered terminology alias, or
    (c) most of its content words appear -- for a genuine multi-word phrase
    only. A single ordinary Persian word is never satisfied by partial overlap,
    so a concept cannot be "covered" by a synonym's shared prefix.
    """
    if not phrase:
        return False
    signals = extract_signals(phrase)
    if signals:
        lookup = _build_signal_lookup(node.signals)
        if all(_covers_lookup(signal, lookup) for signal in signals):
            return True
    if _term_matches_text(phrase, _comparison_phrase(node.text)):
        return True
    words = content_words(phrase)
    if len(words) >= 2 and words & node.words:
        return len(words & node.words) / len(words) >= _PHRASE_COVERAGE
    return False


def _term_present(node: _Node, term: str) -> bool:
    """Terminology presence, including the node's own typed definitions."""
    if _comparison_phrase(term) in node.definition_terms:
        return True
    return _present_in(node, term)


def _number_present(node: _Node, label: str) -> bool:
    """Whether a planned value/date/measurement survives in the node."""
    expected = [signal for signal in extract_signals(label) if signal.kind == "number"]
    if not expected:
        # A planner-only literal the evidence parser cannot classify as a
        # number is still a detail requirement; check it as text.
        return _present_in(node, label)
    return all(
        any(
            candidate.kind == "number"
            and candidate.value == signal.value
            and units_compatible(signal.unit, candidate.unit)
            for candidate in node.signals
        )
        for signal in expected
    )


def _fact_present(node: _Node, fact: str) -> bool:
    """Whether one node sentence states an extracted source fact.

    Deterministic and local: some *single* sentence of the node must carry at
    least :data:`_FACT_SENTENCE_COVERAGE` of the fact's content words. That is
    deliberately stricter than a whole-booklet word bag -- vocabulary spread
    across unrelated sentences does not state the fact -- and it never asks a
    model to judge paraphrase.
    """
    fact_words = content_words(fact)
    if not fact_words:
        return False
    for words in node.sentence_words:
        if not words:
            continue
        if len(fact_words & words) / len(fact_words) >= _FACT_SENTENCE_COVERAGE:
            return True
    return False


def _dimension_present(node: _Node, dimension: str) -> bool:
    """Whether a node represents a required pedagogical dimension."""
    if dimension in ("definitions", "formulas") and dimension in node.structured:
        return True
    marker = _DIMENSION_MARKERS.get(dimension)
    if marker is None:
        return False
    return bool(re.search(marker, node.text, re.IGNORECASE))


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def _semantic(requirements: Sequence[_Requirement]) -> SemanticCoverage:
    rows = tuple(item for item in requirements if item.dimension == "semantic")
    obligations: list[SemanticObligation] = []
    defects: list[SemanticDefect] = []
    for row in rows:
        present = row.present
        obligations.append(SemanticObligation(row.kind, row.topic_id, row.item, present))
        if present:
            continue
        anchor = row.owner()
        defects.append(SemanticDefect(
            code=row.code, topic_id=row.topic_id, item=row.item, detail=row.detail,
            section_id=anchor.section_id if anchor else "",
            section_index=anchor.index if anchor else -1,
            source_blocks=tuple(_source_blocks(row)),
            source_ranges=tuple(_source_ranges(row)),
        ))
    return SemanticCoverage(tuple(obligations), tuple(defects))


def _detail(requirements: Sequence[_Requirement]) -> DetailCoverage:
    rows = tuple(item for item in requirements if item.dimension == "detail")
    obligations: list[DetailObligation] = []
    defects: list[DetailDefect] = []
    for row in rows:
        present = row.present
        obligations.append(DetailObligation(row.kind, row.topic_id, row.item, present,
                                            row.source, row.global_scope))
        if present:
            continue
        anchor = None if row.global_scope else row.owner()
        defects.append(DetailDefect(
            code=row.code, topic_id=row.topic_id, label=row.item, source=row.source,
            section_id=anchor.section_id if anchor else "",
            section_index=anchor.index if anchor else -1,
            source_blocks=() if row.global_scope else tuple(_source_blocks(row)),
            source_ranges=() if row.global_scope else tuple(_source_ranges(row)),
            global_scope=row.global_scope,
        ))
    return DetailCoverage(tuple(obligations), tuple(defects))


def _source_blocks(row: _Requirement) -> list[str]:
    if not row.owners:
        return list(row.source_blocks)
    seen: list[str] = []
    for node in row.owners:
        for block_id in node.block_ids:
            if block_id not in seen:
                seen.append(block_id)
    return seen


def _source_ranges(row: _Requirement) -> list[tuple[int, int]]:
    if not row.owners:
        return list(row.source_ranges)
    seen: list[tuple[int, int]] = []
    for node in row.owners:
        for span in node.ranges:
            if span not in seen:
                seen.append(span)
    return seen


def _per_section(
    nodes: Sequence[_Node],
    requirements: Sequence[_Requirement],
) -> tuple[SectionCompleteness, ...]:
    """Evaluate every requirement against each owning node separately."""
    reports: list[SectionCompleteness] = []
    for node in nodes:
        semantic_obligations: list[SemanticObligation] = []
        semantic_defects: list[SemanticDefect] = []
        detail_obligations: list[DetailObligation] = []
        detail_defects: list[DetailDefect] = []
        for row in requirements:
            if row.global_scope or node not in row.owners:
                continue
            present = row.check(node)
            topic = row.topic_id
            if row.dimension == "semantic":
                semantic_obligations.append(SemanticObligation(row.kind, topic, row.item, present))
                if not present:
                    semantic_defects.append(SemanticDefect(
                        code=row.code, topic_id=topic, item=row.item, detail=row.detail,
                        section_id=node.section_id, section_index=node.index,
                        source_blocks=node.block_ids, source_ranges=node.ranges,
                    ))
            else:
                detail_obligations.append(DetailObligation(row.kind, topic, row.item, present, row.source))
                if not present:
                    detail_defects.append(DetailDefect(
                        code=row.code, topic_id=topic, label=row.item, source=row.source,
                        section_id=node.section_id, section_index=node.index,
                        source_blocks=node.block_ids, source_ranges=node.ranges,
                    ))
        reports.append(SectionCompleteness(
            key=node.key,
            heading=node.heading,
            topic_ids=node.topic_ids,
            source_blocks=node.block_ids,
            source_ranges=node.ranges,
            semantic=SemanticCoverage(tuple(semantic_obligations), tuple(semantic_defects)),
            detail=DetailCoverage(tuple(detail_obligations), tuple(detail_defects)),
        ))
    return tuple(reports)
