"""Note generation: the note model, the prompts, and a map-reduce pipeline.

This replaces v2's ``structuring`` + ``editorial`` + ``qa`` stack (≈6,100
lines) with one module and a fixed call budget:

* **one map call per transcript chunk** — run concurrently (bounded by
  ``NOTE_CONCURRENCY``), each with a deterministic position/context block so
  nothing is lost at chunk edges;
* **one optional reduce pass** — the editorial compile that merges the chunk
  notes into a coherent booklet. A booklet too large for one request is
  compiled in groups of whole sections (bounded levels); if the pass fails, the
  deterministic merge is delivered instead;
* **bounded command-driven repair**, ordered by critical faithfulness,
  coverage, and structural cleanup (by default at most one call per identified
  node; the configured booklet repair budget caps all repair requests). Oversized
  requests carry only affected sections and source evidence; an unsupported
  span that cannot be repaired is deterministically removed and re-audited;
* **isolated map outcomes and deterministic recovery.** A failed provider or
  malformed chunk never discards successful chunks; an exhausted chain yields
  a source-preserving ``StructuredNotes`` fallback whenever source exists.

The note dataclasses, the Persian prompts and the conservative deterministic
merge are ported from v2 nearly verbatim: they encode the content-preservation
contract (numbers, units, English terms and examples are never dropped) that
the raw-text priority is built on.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field as dataclass_field, replace
from typing import TYPE_CHECKING, Any

import aiohttp

from .document_model import ContentPlan, NormalizedDocument, PlannedTopic, SourceBlock, SourceRange, normalize_source_text

try:
    import orjson as _orjson
except ImportError:  # pragma: no cover - optional fast-path
    _orjson = None  # type: ignore[assignment]

# The public prompt surface of the note pipeline. It is re-exported here (not
# only imported) because callers, benchmarks and tests address it through this
# module: ``build_system_prompt``, ``build_compile_system_prompt``,
# ``MODE_RULES``, ``COMPILE_SYSTEM_PROMPT`` and the message builders. The text
# itself lives in ``_prompt_block`` so that it cannot be assembled differently
# per call site — see that module's docstring for the cache contract.
from ._prompt_block import (  # noqa: F401  (re-exported public prompt surface)
    COMPILE_SYSTEM_PROMPT,
    CONTEXT_DIGEST_MAX_CHARS,
    CONTEXT_HEAD_CHARS,
    COVERAGE_FILL_RULES,
    DRAFT_HEADING,
    MODE_RULES,
    NEIGHBOUR_CONTEXT_CHARS,
    PRESENTATION_CHUNK_TOPIC_MAX_CHARS,
    PRESENTATION_PROMPT,
    SOURCE_DIGEST_HEADING,
    SINGLE_CHUNK_HEADER,
    build_chunk_message,
    build_compile_system_prompt,
    build_edit_message,
    build_system_prompt,
    build_presentation_system_prompt,
    edit_system_prompt,
    notes_system_prompt,
    section_writer_system_prompt,
    synthesis_system_prompt,
)

from .booklet.telemetry import (
    BookletTelemetry,
    current_job_id,
    current_telemetry,
    enter_scope,
    exit_scope,
    record_call,
    record_lineage_event,
)
from .config import Settings, resolve_note_mode
from .llm import (
    LLMContextOverflowError,
    LLMError,
    LLMOutputBudgetError,
    booklet_input_budget,
    build_chunk_budget,
    complete_json,
)
from .notes_evidence import (
    MIN_CLAIM_SUPPORT,
    NoteQualityReport,
    Signal,
    SignalAudit,
    audit_notes,
    classify_claim_risk,
    content_words,
    coverage_thresholds,
    evidence_windows,
    extract_number_occurrences,
    extract_signals,
    extract_term_occurrences,
    prose_claim_evidence,
    sentence_coverage,
    split_sentences,
)
from .progress import to_persian_digits
from .semantic_segments import (
    SemanticRecovery,
    SemanticSource,
    SemanticUnit,
    build_semantic_topics,
    chapter_map_for_plan,
    pack_semantic_units,
)
from .textnorm import normalize_for_compare
from .transcript import split_transcript

# ===========================================================================
# Booklet pipeline stages that live in the booklet package
#
# The merge, the quality gate and the deterministic fallback have their own
# modules under :mod:`gamas_bot.booklet`. They are re-exported here so every
# historical import keeps working.
# ===========================================================================

from .booklet.failure_policy import is_recoverable_provider_failure
from .booklet.fallback import (  # noqa: F401  (compatibility re-export)
    _fallback_title,
    deterministic_fallback_notes,
    is_usable_transcript,
)
from .booklet.gate import (  # noqa: F401  (compatibility re-export)
    FINAL_SENTENCE_COVERAGE_FLOOR,
    MAX_PRACTICAL_TIPS,
    acceptance_failure,
    booklet_output_violations,
    enforce_final_acceptance,
    gate_notes,
    notes_need_repair,
    safety_failure,
    structurally_valid_booklet,
)
from .booklet.merge import (  # noqa: F401  (compatibility re-export)
    _combine_sections,
    _literal_continuation_title,
    _section_reference,
    merge_structured_notes,
)

# ===========================================================================
# Booklet data model
#
# The canonical definitions live in :mod:`gamas_bot.booklet.models`. They are
# re-exported here so every historical import keeps working:
# ``from gamas_bot.notes import StructuredNotes`` is still valid.
# ===========================================================================

from .booklet.models import (  # noqa: F401  (compatibility re-export)
    _GENERIC_BOOKLET_TITLES,
    instructional_source_text,
    section_payload,
    section_plain_text,
    FORBIDDEN_BOOKLET_METADATA_FIELDS,
    MAX_SOURCE_LOCATORS_PER_SECTION,
    MAX_TEXT_CHARS,
    MAX_TITLE_CHARS,
    PRACTICE_QUESTION_KINDS,
    QUALITY_DEGRADED,
    QUALITY_RECOVERED,
    QUALITY_REPAIRED,
    QUALITY_VERIFIED,
    TABLE_CELL_MAX_CHARS,
    TIP_KINDS,
    VALID_CALLOUT_KINDS,
    FailedSection,
    GlossaryEntry,
    MergeConflict,
    NoteCallout,
    NoteDefinition,
    NoteQualityError,
    NoteSection,
    NoteTable,
    PracticalTip,
    PracticeQuestion,
    RepairIssue,
    StructuredNotes,
    StructuringError,
    _as_list,
    _as_text,
    _bounded_text,
    _compare_key,
    _contains_forbidden_booklet_metadata,
    _looks_like_backend_report,
    _normalise_tables,
    _scrub_line,
    _string_list,
    _table_identity,
    scrub_backend_artifacts,
)

if TYPE_CHECKING:
    # Re-exported for type checkers: the booklet model annotates its
    # ``verification_report`` field with this type.
    from .booklet.verification import VerificationReport  # noqa: F401

logger = logging.getLogger(__name__)

#: A merge below this size is not worth an editorial compile call.
COMPILE_MIN_NOTES_CHARS = 400
#: Worst-case size of the editorial message scaffolding (headings, separators,
#: the digest wrapper and the JSON envelope) that is neither the system prompt
#: nor the booklet body. The compile budget reserves it explicitly instead of
#: assuming the topic digest is the only other material in the window.
EDIT_MESSAGE_RESERVE_CHARS = 4096
#: Absolute ceiling on the compile request, however large the configured
#: window is: a larger merged booklet is delivered as the deterministic merge
#: rather than re-sent as one enormous request. The operative budget below
#: that ceiling is derived from the context window per request (see
#: :func:`effective_compile_max_chars`); ``NOTE_COMPILE_MAX_CHARS`` can further
#: lower that budget when an operator sets it explicitly.
COMPILE_HARD_MAX_CHARS = 160000
#: The deterministic digest/neighbour bounds. They live in the prompt module
#: because the chunk-context reserve is derived from them; ``notes`` re-exports
#: them so existing callers keep one import site.
#: (see ``gamas_bot._prompt_block``: CONTEXT_HEAD_CHARS,
#: PRESENTATION_CHUNK_TOPIC_MAX_CHARS, CONTEXT_DIGEST_MAX_CHARS,
#: NEIGHBOUR_CONTEXT_CHARS)

#: How many times one oversized request may be halved before the step gives up
#: (1 → 2 → 4 → 8 → 16 requests, each cut at a paragraph/sentence boundary).
MAX_CONTEXT_SPLITS = 4
#: Maximum number of section tasks scheduled at once, not a source-size cap.
#: Provider concurrency is separately bounded by the note semaphore.
MAX_NOTE_CHUNKS = 200

#: Hard ceiling on practical tips in one booklet; a long lecture may contain
#: more advice than a study document should surface at once.
#: How many missing signals one repair request may carry. The windows are
#: bounded, so the repair request stays far below the compile budget.
MAX_REPAIR_SIGNALS = 40
#: Source characters of context handed to the repair pass per missing signal.
REPAIR_WINDOW_CHARS = 160
# Normalized, command-driven repair codes. They deliberately describe an
# operation rather than a generic "repair the booklet" request, which makes a
# bounded edit auditable and lets the repair prompt carry only the affected
# sections and source windows.
REPAIR_UNSUPPORTED_CLAIM = "REPAIR_UNSUPPORTED_CLAIM"
REPAIR_MISSING_NUMBER = "REPAIR_MISSING_NUMBER"
REPAIR_MISSING_TERM = "REPAIR_MISSING_TERM"
REPAIR_MISSING_CONTENT = "REPAIR_MISSING_CONTENT"
REPAIR_WRONG_NUMBER = "REPAIR_WRONG_NUMBER"
REPAIR_WRONG_TERM = "REPAIR_WRONG_TERM"
REPAIR_TABLE = "REPAIR_TABLE"
REPAIR_LOCATOR = "REPAIR_LOCATOR"
REPAIR_COVERAGE = "REPAIR_COVERAGE"

REPAIR_CRITICAL_CODES = frozenset(
    {REPAIR_UNSUPPORTED_CLAIM, REPAIR_WRONG_NUMBER, REPAIR_WRONG_TERM}
)
REPAIR_COVERAGE_CODES = frozenset(
    {REPAIR_MISSING_NUMBER, REPAIR_MISSING_TERM, REPAIR_MISSING_CONTENT, REPAIR_COVERAGE}
)










# ===========================================================================
# Note model
# ===========================================================================






#: The kinds a practical tip may carry. The label is the lecturer's stance,
#: which the evidence layer can check against the basis sentence.




















# ===========================================================================
# Backend-artifact scrubbing (ported verbatim: the patterns are the contract)
# ===========================================================================




#: A line this short, with no sentence terminator, is a raw backend report
#: (``HTTP 429 rate limit``) rather than a sentence someone wrote about the
#: subject. Only such lines are treated as diagnostic plumbing.








#: Legacy marker kept for compatibility with consumers of older artifacts.
#: New parsed fields are no longer shortened to per-field character limits.
TRUNCATION_MARKER = " …"


#: Keys a model uses when it wraps a single text value in an object although the
#: contract asks for a plain string (``{"text": …}``, ``{"content": …}``).










# ===========================================================================
# Heading topic identity (the merge's definition of "the same topic")
# ===========================================================================

MIN_SHARED_TOPIC_WORDS = 2

#: Combining marks that trail a continuation word: the Persian ezafe
#: («ادامهٔ …» = «ادامه» + U+0654), harakat and ZWNJ.
_CONTINUATION_MARKS = "\u064b-\u065f\u200c"

_CONTINUATION_PREFIX = re.compile(
    r"^(?:\(?\s*(?:ادامه|دنباله|تکمله|بخش\s+(?:بعد|دوم|۲|2)|part\s*(?:2|ii)|cont(?:inued)?)"
    r"\s*\)?[\s.:،\-—»" + _CONTINUATION_MARKS + r"]*)+",
    re.IGNORECASE,
)
_CONTINUATION_SUFFIX = re.compile(
    r"[\s(«\[:،\-—" + _CONTINUATION_MARKS + r"]*(?:ادامه|دنباله|تکمله|بخش\s+بعد|continued|cont\.?|part\s+(?:2|ii))[\s)»\]:،\-—.]*$",
    re.IGNORECASE,
)
_HEADING_STOPWORDS = frozenset(
    {
        "و", "در", "به", "از", "با", "بر", "برای", "که", "این", "آن", "های",
        "ها", "یک", "یا", "تا", "را", "هم", "می", "شود", "است", "اسلاید",
        "the", "of", "and", "a", "an", "to", "in", "on", "for", "with", "part",
        "section", "slide",
    }
)




def heading_topic_key(heading: str) -> str:
    """Topic identity of a heading, with continuation markers removed.

    «مقدمه», «ادامهٔ مقدمه», «مقدمه (ادامه)» are the same topic written three
    ways; the merge needs exactly one definition of that identity.
    """
    key = _compare_key(heading)
    if not key:
        return ""
    previous = None
    while previous != key:
        previous = key
        key = _CONTINUATION_PREFIX.sub("", key)
        key = _CONTINUATION_SUFFIX.sub("", key)
        key = key.strip(" .:،-—»«()[]")
    return key


def heading_topic_words(heading: str) -> frozenset[str]:
    key = heading_topic_key(heading) or _compare_key(heading)
    words = re.findall(r"[^\W_]+", key, re.UNICODE)
    return frozenset(
        word
        for word in words
        if word not in _HEADING_STOPWORDS and (len(word) > 1 or word.isdigit())
    )


def _heading_numbers(heading: str) -> tuple[str, ...]:
    key = heading_topic_key(heading) or _compare_key(heading)
    return tuple(re.findall(r"\d+", key))


def headings_share_a_topic(first: str, second: str, *, minimum: int = MIN_SHARED_TOPIC_WORDS) -> bool:
    """Do two headings clearly describe one topic? (conservative)"""
    key_a = heading_topic_key(first)
    key_b = heading_topic_key(second)
    if key_a and key_a == key_b:
        return True
    words_a = heading_topic_words(first)
    words_b = heading_topic_words(second)
    if not words_a or not words_b:
        return False
    if words_a == words_b:
        return True
    shared = words_a & words_b
    if len(shared) < minimum:
        return False
    return words_a <= words_b or words_b <= words_a


def headings_overlap(first: str, second: str, *, threshold: float = 0.5) -> bool:
    """A looser topic test, used *only* across a chunk boundary."""
    nums_a = _heading_numbers(first)
    nums_b = _heading_numbers(second)
    if nums_a and nums_b and nums_a != nums_b:
        return False
    words_a = heading_topic_words(first)
    words_b = heading_topic_words(second)
    if not words_a or not words_b:
        return False
    shared = words_a & words_b
    if len(shared) < MIN_SHARED_TOPIC_WORDS:
        return False
    return len(shared) / len(words_a | words_b) >= threshold


# ===========================================================================
# Prompt-facing helpers and the response schema
# ===========================================================================

#: CR-3: FULL is the single source of truth, and the note-generation ``mode``
#: parameter is kept on the public builders for backward compatibility.
#:
#: The prompt text itself lives in :mod:`gamas_bot._prompt_block`: one static
#: agent prompt, one static editorial prompt, and the two user-message
#: builders. It is deliberately not assembled here any more — the assembled
#: form differed per chunk (context block, source locators) and per source
#: kind, which made every request of a job an uncached prompt on a provider
#: that caches by prefix. See that module for the contract itself.

def notes_response_schema() -> dict:
    """Strict JSON Schema for the canonical educational booklet contract.

    The provider-facing shape deliberately has no transcript identity, turn or
    timing fields.  Optional instructional structures remain optional because
    a source cannot justify every kind of table, formula, example or warning.
    """
    text_array = {"type": "array", "items": {"type": "string"}}
    definition = {
        "type": "object",
        "properties": {
            "term": {"type": "string"},
            "term_en": {"type": "string"},
            "definition": {"type": "string"},
        },
        "additionalProperties": False,
    }
    table = {
        "type": "object",
        "properties": {
            "caption": {"type": "string"},
            "headers": text_array,
            "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
        },
        "additionalProperties": False,
    }
    section = {
        "type": "object",
        "properties": {
            "heading": {"type": "string"},
            "source_locators": {"type": "array", "items": {"type": "string"}},
            "paragraphs": text_array,
            "bullets": text_array,
            "definitions": {"type": "array", "items": definition},
            "examples": text_array,
            "steps": text_array,
            "formulas": text_array,
            "key_points": text_array,
            "tables": {"type": "array", "items": table},
            "callouts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"kind": {"type": "string"}, "text": {"type": "string"}},
                    "additionalProperties": False,
                },
            },
        },
        "required": ["heading"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "subtitle": {"type": "string"},
            "summary": {"type": "string"},
            "learning_objectives": text_array,
            "sections": {"type": "array", "items": section},
            "practical_tips": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "basis": {"type": "string"},
                        "kind": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            },
            "key_points": text_array,
            "practice_questions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "question": {"type": "string"},
                        "answer": {"type": "string"},
                        "kind": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            },
            "review_questions": text_array,
            "common_mistakes": text_array,
            "final_review": text_array,
            "glossary": {"type": "array", "items": definition},
        },
        "required": ["sections"],
        "additionalProperties": False,
    }

def _response_schema(settings: Settings) -> dict | None:
    """The schema to send, or ``None`` when structured output is off."""
    return notes_response_schema() if getattr(settings, "note_structured_output", False) else None


# ===========================================================================
# Deterministic merge (ported verbatim: conservative, no re-summarising)
# ===========================================================================










































# ===========================================================================
# JSON parsing
# ===========================================================================


def _load_json_payload(payload: dict, *, mode: str = "full") -> StructuredNotes:
    try:
        notes = StructuredNotes.from_payload(payload, provider_reply=True)
    except (KeyError, TypeError) as exc:
        raise StructuringError("پاسخ سرویس تولید جزوه ساختار معتبری نداشت.") from exc
    if not notes.sections:
        raise StructuringError("ساختار پاسخ جزوه بخش آموزشیِ قابل‌خواندن نداشت.")
    return notes


# ===========================================================================
# Deterministic lecture context (no LLM call: chunk openings)
# ===========================================================================

_SLIDE_TOPIC_HEADING_RE = re.compile(
    r"(?m)^###\s+((?:ادامهٔ\s+)?اسلاید\s+[0-9۰-۹٠-٩]+(?:\s*[—–-]\s*[^\n]+)?|"
    r"(?:ادامهٔ\s+)?گفتار بدون نگاشت مطمئن به اسلاید)"
)
_LEADING_WRAPPER_HEADINGS_RE = re.compile(r"^(?:\s*#{1,6}\s+[^\n]+\n+)+")


@dataclass(frozen=True, slots=True)
class LectureContext:
    """Bounded chunk orientation, separate from the complete content plan."""

    title: str = ""
    topics: tuple[str, ...] = ()
    plan: ContentPlan | None = None

    @property
    def is_empty(self) -> bool:
        return not (self.title or self.topics)

    def topic_for(self, index: int, total: int) -> str:
        if 0 < index <= len(self.topics):
            return self.topics[index - 1]
        return ""


_SENTENCE_SPAN = re.compile(r"(?:[!?؟…]+|؛|(?<!\d)\.(?!\d))[»)\]”\"']*")


def _chunk_topic_summary(chunk: str) -> str:
    """Summarize the topics of one chunk from its slide headings or opening sentence."""
    slide_headings = [
        " ".join(match.split())
        for match in _SLIDE_TOPIC_HEADING_RE.findall(chunk)
        if match.strip()
    ]
    slide_headings = list(dict.fromkeys(slide_headings))
    if slide_headings:
        summary = "؛ ".join(slide_headings)
        if len(summary) > PRESENTATION_CHUNK_TOPIC_MAX_CHARS:
            summary = summary[:PRESENTATION_CHUNK_TOPIC_MAX_CHARS].rsplit("؛", 1)[0] + "؛ …"
        return summary
    stripped = chunk.strip()
    unwrapped = _LEADING_WRAPPER_HEADINGS_RE.sub("", stripped).strip() or stripped
    opening = unwrapped[:CONTEXT_HEAD_CHARS]
    first_sentence = opening
    match = _SENTENCE_SPAN.search(opening)
    if match and match.end() >= 10:
        first_sentence = opening[: match.end()]
    return " ".join(first_sentence.split())


def build_context(
    chunks: list[str], *, plan: ContentPlan | None = None,
    source_ranges: Sequence[SourceRange] = (),
) -> LectureContext:
    """Project a full source plan onto the existing positional prompt digest.

    Callers without source ranges keep the original slide/opening hints.
    Prompt limits never truncate or change the canonical plan.
    """
    if plan is not None and len(source_ranges) != len(chunks):
        raise ValueError("context source ranges must align with chunks")
    by_block = {
        block_id: topic.title for topic in (plan.topics if plan is not None else ())
        for block_id in topic.source_block_ids
    }
    topics: list[str] = []
    used_chars = 0
    for index, chunk in enumerate(chunks):
        topic = ""
        if plan is not None:
            titles = dict.fromkeys(by_block[block_id] for block_id in source_ranges[index].block_ids if block_id in by_block)
            for title in titles:
                addition = ("؛ " if topic else "") + title
                if len(topic) + len(addition) > PRESENTATION_CHUNK_TOPIC_MAX_CHARS:
                    break
                topic += addition
        if not topic:
            topic = _chunk_topic_summary(chunk)
        if not topic:
            # Keep one slot per input chunk: topic_for(index) is positional.
            topics.append("")
            continue
        position = to_persian_digits(len(topics) + 1)
        rendered_topic = f"({position}) {topic}"
        separator_chars = 2 if used_chars else 0  # the Persian comma and following space
        addition_chars = separator_chars + len(rendered_topic)
        if used_chars + addition_chars > CONTEXT_DIGEST_MAX_CHARS:
            # Preserve positional alignment even after the digest size cap.
            topics.append("")
            continue
        topics.append(topic)
        used_chars += addition_chars
    return LectureContext(title=plan.title if plan is not None else "", topics=tuple(topics), plan=plan)


def context_block_for(
    context: LectureContext, documents: list[str], index: int
) -> str:
    """The orientation block for part ``index``: the topic map and neighbours.

    The topic of *this* part is not repeated here — the chunk template appends
    it after the text (``build_chunk_message``), so it appears exactly once in
    the request. The neighbour windows are short sentences so a boundary
    sentence can be continued rather than restarted; they are never long enough
    to be noted again.
    """
    total = len(documents)
    lines: list[str] = []
    listed_topics = [
        f"({to_persian_digits(position)}) {topic}"
        for position, topic in enumerate(context.topics, start=1)
        if topic
    ]
    if listed_topics:
        lines.append("موضوع‌های درس به ترتیب: " + "، ".join(listed_topics))
    if index > 1:
        previous_tail = documents[index - 2].strip()[-NEIGHBOUR_CONTEXT_CHARS:].strip()
        if previous_tail:
            lines.append("چند جملهٔ پایانی بخش پیشین (فقط برای پیوند): … " + previous_tail)
    if index < total:
        next_head = documents[index].strip()[:NEIGHBOUR_CONTEXT_CHARS].strip()
        if next_head:
            lines.append("چند جملهٔ آغاز بخش بعدی (فقط برای پیوند): " + next_head + " …")
    return "\n".join(lines)


# ===========================================================================
# Completeness validator & coverage-gap fill (CR-4)
# ===========================================================================

# A 60% source match is a partial summary, not a complete booklet. These
# floors operate on instructional units and hard signals, never character
# similarity; a source-preserving fallback remains available after bounded repair.
COMPLETENESS_THRESHOLD = 0.85
#: A source unit counts as covered when a substantial share of its content words
#: appears in the draft (or its topic clearly overlaps a section heading).
COMPLETENESS_UNIT_RATIO = 0.65
#: Hard bound on targeted fill requests per booklet (a cost/loop guard).
MAX_COVERAGE_GAPS = 6
#: Characters of source text handed to one targeted fill request.
COVERAGE_GAP_CHARS = 700

#: Skeleton blocks that must all be present for a booklet to be "complete".
#: Structural blocks (cover, objectives, TOC, sections, key points, end summary,
#: glossary) are mandatory; the instructional block types (formulas, tables,
#: ...) are reported but optional because not every lecture contains all of them.
REQUIRED_SKELETON_BLOCKS: tuple[str, ...] = (
    "cover_title", "objectives", "toc", "sections",
    "key_points", "end_summary", "glossary",
)


@dataclass(frozen=True, slots=True)
class CompletenessReport:
    """A pure, deterministic assessment of a booklet against its source."""

    total_units: int
    covered_units: int
    coverage: float
    threshold: float
    skeleton: dict
    skeleton_complete: bool
    missing_units: tuple[str, ...]

    @property
    def meets_threshold(self) -> bool:
        return self.skeleton_complete and self.coverage >= self.threshold

    def summary(self) -> str:
        return (
            f"units={self.covered_units}/{self.total_units} "
            f"coverage={self.coverage:.2f} threshold={self.threshold:.2f} "
            f"skeleton={'ok' if self.skeleton_complete else 'incomplete'} "
            f"gaps={len(self.missing_units)}"
        )


# Presentation extractors preserve their own structure so the model can orient
# itself, but these labels are not lesson facts and must never become required
# booklet content. Keep the actual slide/narration prose intact; only explicit
# source mechanics (speaker identity and semester/session labels) are removed.
_SOURCE_METADATA_LINE = re.compile(
    r"^\s*(?:[-*•]\s*)?(?:گوینده|speaker|نیم[\s‌-]*سال)\s*[:：]",
    re.IGNORECASE,
)
_SPEAKER_NOTE_PREFIX = re.compile(r"^(\s*)یادداشت\s+گوینده\s*[:：]\s*", re.IGNORECASE)
_SLIDE_PREFIX = re.compile(
    r"^(\s*)#{1,6}\s*اسلاید\s*[0-9۰-۹٠-٩]+\s*[—–-]?\s*", re.IGNORECASE
)
_LESSON_LABEL_PREFIX = re.compile(r"^(\s*)[-*•]\s*درس\s*[:：]\s*", re.IGNORECASE)




def booklet_skeleton(notes: StructuredNotes) -> dict[str, bool]:
    """Report which skeleton blocks are present in a structured booklet."""
    sections = list(notes.sections)
    headings = [section.heading.strip() for section in sections if section.heading.strip()]
    return {
        # cover + lesson title
        "cover_title": bool(notes.title.strip()),
        # overall lesson objective
        "objectives": bool(notes.learning_objectives) or bool(notes.summary.strip()),
        # table of contents (derived from section headings by the exporter)
        "toc": bool(headings),
        # logical sections in source order
        "sections": bool(sections),
        "definitions": any(section.definitions for section in sections),
        "examples": any(section.examples for section in sections),
        "steps": any(section.steps for section in sections),
        "formulas": any(section.formulas for section in sections),
        "tables": any(section.all_tables for section in sections),
        "callouts": any(section.callouts for section in sections),
        "key_points": bool(notes.key_points) or any(s.key_points for s in sections),
        # A closing review is a real canonical field, not a renderer duplicate.
        "end_summary": bool(notes.final_review),
        # English-term glossary is rendered from glossary or section definitions
        "glossary": bool(notes.glossary) or any(s.definitions for s in sections),
    }


def _drafted_text(notes: StructuredNotes) -> str:
    parts: list[str] = [notes.title, notes.subtitle, notes.summary]
    parts.extend(notes.learning_objectives)
    parts.extend(notes.key_points)
    parts.extend(notes.review_questions)
    parts.extend(f"{qa.question} {qa.answer}" for qa in notes.practice_questions)
    parts.extend(notes.common_mistakes)
    parts.extend(notes.final_review)
    parts.extend(f"{tip.text} {tip.basis}" for tip in notes.practical_tips)
    parts.extend(f"{entry.term} {entry.definition}" for entry in notes.glossary)
    parts.extend(section_plain_text(section) for section in notes.sections)
    return "\n".join(part for part in parts if part)


def _unit_is_covered(
    unit: str,
    drafted_words: frozenset[str],
    section_headings: list[str],
    *,
    unit_ratio: float,
) -> bool:
    words = content_words(unit)
    if not words:
        return True
    if len(words & drafted_words) / len(words) >= unit_ratio:
        return True
    # Reuse the topic-overlap helper: a section heading that clearly shares the
    # unit's topic still counts as coverage under heavy (grounded) paraphrase.
    lead = " ".join(unit.split()[:12])
    return any(headings_overlap(lead, heading) for heading in section_headings)


def _coverage_inputs(notes: StructuredNotes, unit_ratio: float):
    drafted_words = content_words(_drafted_text(notes))
    section_headings = [s.heading for s in notes.sections if s.heading.strip()]
    def covered(unit: str) -> bool:
        return _unit_is_covered(unit, drafted_words, section_headings, unit_ratio=unit_ratio)
    return covered


def find_coverage_gaps(
    source: str,
    notes: StructuredNotes,
    *,
    max_gaps: int = MAX_COVERAGE_GAPS,
    unit_ratio: float = COMPLETENESS_UNIT_RATIO,
) -> tuple[str, ...]:
    """Legacy sentence-overlap diagnostic; not an acceptance or repair gate.

    The canonical booklet verifier uses plan/source-block obligations instead.
    This helper remains available for older callers that need the historical
    lexical estimate.
    """
    source = instructional_source_text(source)
    covered = _coverage_inputs(notes, unit_ratio)
    gaps: list[str] = []
    for unit in split_sentences(source):
        if not covered(unit):
            gaps.append(unit)
        if len(gaps) >= max_gaps * 3:  # bounded detection, still informative
            break
    return tuple(gaps)


def assess_completeness(
    source: str,
    notes: StructuredNotes,
    *,
    threshold: float = COMPLETENESS_THRESHOLD,
    unit_ratio: float = COMPLETENESS_UNIT_RATIO,
) -> CompletenessReport:
    """Return the historical lexical estimate (pure, no LLM).

    Kept for compatibility and diagnostics; it does not replace
    ``booklet.completeness.assess_booklet_completeness`` or the canonical
    verifier's acceptance report.
    """
    source = instructional_source_text(source)
    units = split_sentences(source)
    covered = _coverage_inputs(notes, unit_ratio)
    missing = tuple(unit for unit in units if not covered(unit))
    covered_count = len(units) - len(missing)
    coverage = 1.0 if not units else covered_count / len(units)
    skeleton = booklet_skeleton(notes)
    skeleton_complete = all(skeleton[name] for name in REQUIRED_SKELETON_BLOCKS)
    return CompletenessReport(
        total_units=len(units),
        covered_units=covered_count,
        coverage=coverage,
        threshold=threshold,
        skeleton=skeleton,
        skeleton_complete=skeleton_complete,
        missing_units=missing,
    )


def meets_completeness_threshold(
    report: CompletenessReport, *, threshold: float | None = None
) -> bool:
    """True when both the skeleton and the coverage floor are satisfied."""
    floor = report.threshold if threshold is None else threshold
    return report.skeleton_complete and report.coverage >= floor


#: Historical public prompt constant retained for compatibility. The live
#: coverage/repair path now delegates to booklet.verification and does not issue
#: a separate sentence-gap fill request.
COVERAGE_FILL_SYSTEM_PROMPT = notes_system_prompt() + COVERAGE_FILL_RULES

def build_fill_document(gaps, notes: StructuredNotes, source: str = "") -> str:
    """Build the historical fill payload for legacy callers; not used in-loop."""
    selected_gaps = list(gaps)[:MAX_COVERAGE_GAPS]
    units = "\n".join(
        "- " + str(gap)[:COVERAGE_GAP_CHARS] for gap in selected_gaps
    )
    excerpts: list[str] = []
    for gap in selected_gaps:
        words = [word for word in re.findall(r"[\w-]{4,}", str(gap)) if word]
        match_at = next((source.casefold().find(word.casefold()) for word in words
                         if source.casefold().find(word.casefold()) >= 0), -1)
        if match_at >= 0:
            excerpt = source[max(0, match_at - 250):match_at + 650].strip()
            if excerpt and excerpt not in excerpts:
                excerpts.append(excerpt)
    source_excerpt = "\n\n".join(excerpts[:MAX_COVERAGE_GAPS])[:8_000]
    headings = "، ".join(s.heading for s in notes.sections if s.heading.strip())[:600]
    return (
        "### واحد آموزشی جاافتاده\n" + units + "\n\n"
        "### گزیده‌های مرتبط از متن اصلی\n" + (source_excerpt or "(برای این شکاف گزیدهٔ متنی پیدا نشد)") + "\n\n"
        "### عنوان بخش‌های فعلی جزوه\n" + (headings or "(هنوز بخشی نیست)") + "\n\n"
        "### دستور\n"
        "فقط همین واحد را — همان‌گونه که در متن منبع آمده — در قالب JSON جزوه برگردان تا به "
        "بخش‌ها افزوده شود. هیچ مطلب تازه‌ای اضافه نکن."
    )


async def fill_coverage_gaps(
    session: aiohttp.ClientSession,
    settings: Settings,
    source: str,
    notes: StructuredNotes,
    *,
    semaphore: asyncio.Semaphore | None = None,
) -> StructuredNotes:
    """Compatibility entry point; coverage now uses the same per-node cap."""
    from .booklet.verification import verify_and_repair

    document = NormalizedDocument.from_source_text(source)
    from .booklet.planning import build_content_plan

    plan = await build_content_plan(document, settings, session)
    if len(plan.topics) == 1 and not any(section.topic_id for section in notes.sections):
        topic = plan.topics[0]
        notes = replace(notes, sections=tuple(replace(
            section, topic_id=topic.id, source_block_ids=topic.unit_ids,
        ) for section in notes.sections))
    router = SectionWriter(replace(settings, note_completeness_fill=True), session, semaphore=semaphore)
    return await verify_and_repair(notes, document, plan, router)


# ===========================================================================
# Compile (reduce) pass
# ===========================================================================






def compact_notes_payload(notes: StructuredNotes) -> dict:
    """The notes as a compact payload: empty fields are omitted."""
    payload: dict = {}
    if notes.title:
        payload["title"] = notes.title
    if notes.subtitle:
        payload["subtitle"] = notes.subtitle
    if notes.summary:
        payload["summary"] = notes.summary
    if notes.learning_objectives:
        payload["learning_objectives"] = list(notes.learning_objectives)
    sections: list[dict] = [section_payload(section) for section in notes.sections]
    payload["sections"] = sections
    if notes.key_points:
        payload["key_points"] = list(notes.key_points)
    if notes.practice_questions:
        payload["practice_questions"] = [
            {"question": qa.question, "answer": qa.answer, "kind": qa.kind}
            for qa in notes.practice_questions
        ]
    if notes.review_questions:
        payload["review_questions"] = list(notes.review_questions)
    if notes.common_mistakes:
        payload["common_mistakes"] = list(notes.common_mistakes)
    if notes.final_review:
        payload["final_review"] = list(notes.final_review)
    if notes.practical_tips:
        payload["practical_tips"] = [
            {"text": tip.text, "basis": tip.basis, "kind": tip.kind}
            for tip in notes.practical_tips
        ]
    if notes.glossary:
        payload["glossary"] = [
            {"term": e.term, "term_en": e.term_en, "definition": e.definition}
            if e.term_en
            else {"term": e.term, "definition": e.definition}
            for e in notes.glossary
        ]
    return payload


def build_source_digest(context: LectureContext) -> str:
    """The editorial orientation map; it is not source evidence.

    The compile request does not re-send the whole transcript (it would blow
    the budget); it sends the deterministic topic map for ordering only. The
    editorial prompt explicitly forbids treating it as evidence for new facts.
    """
    listed_topics = [
        f"({to_persian_digits(position)}) {topic}"
        for position, topic in enumerate(context.topics, start=1)
        if topic
    ]
    if not listed_topics:
        return "موضوع‌های درس به ترتیب در دسترس نیست."
    return "موضوع‌های درس به ترتیب: " + "، ".join(listed_topics)


def _notes_structured_item_count(notes: StructuredNotes) -> int:
    return (
        sum(
            len(section.definitions)
            + len(section.formulas)
            + len(section.steps)
            + len(section.examples)
            + len(section.all_tables)
            + len(section.callouts)
            for section in notes.sections
        )
        + len(notes.practical_tips)
        + len(notes.practice_questions)
    )


def _notes_body_chars(notes: StructuredNotes) -> int:
    total = 0
    for section in notes.sections:
        total += sum(len(p) for p in section.paragraphs)
        total += sum(len(b) for b in section.bullets)
        total += sum(len(d.term) + len(d.definition) for d in section.definitions)
        total += sum(len(e) for e in section.examples)
        total += sum(len(s) for s in section.steps)
        total += sum(len(f) for f in section.formulas)
        total += sum(len(k) for k in section.key_points)
        total += sum(len(c.text) for c in section.callouts)
        for table in section.all_tables:
            total += sum(len(h) for h in table.headers)
            total += sum(len(cell) for row in table.rows for cell in row)
    total += sum(len(tip.text) + len(tip.basis) for tip in notes.practical_tips)
    total += sum(len(qa.question) + len(qa.answer) for qa in notes.practice_questions)
    return total


def compile_accepts(compiled: StructuredNotes, merged: StructuredNotes) -> bool:
    """Check educational payload and owning references, not a size/shape proxy.

    Additive excerpts and annotations are validated separately by the edit
    interpreter. Original ordered bodies, steps, tables and booklet metadata
    cannot be replaced, even by a candidate with the same apparent coverage.
    """
    if not compiled.has_content or len(compiled.sections) != len(merged.sections):
        return False
    if replace(compiled, sections=(), title=merged.title, quality_state=merged.quality_state) != replace(merged, sections=()):
        return False
    if (compiled.input_ranges != merged.input_ranges or compiled.semantic_recoveries != merged.semantic_recoveries
            or compiled.failed_sections != merged.failed_sections or compiled.merge_conflicts != merged.merge_conflicts):
        return False

    def identity(section: NoteSection) -> tuple:
        return (section.section_id, section.topic_id, section.parent_topic_id,
                tuple(dict.fromkeys(section.paragraphs)), tuple(dict.fromkeys(section.bullets)),
                tuple(section.definitions), tuple(section.examples),
                tuple(section.steps), tuple(section.formulas))

    by_body: dict[tuple, list[NoteSection]] = {}
    for section in compiled.sections:
        by_body.setdefault(identity(section), []).append(section)
    for original in merged.sections:
        candidates = by_body.get(identity(original), [])
        for index, candidate in enumerate(candidates):
            if (set(original.key_points) <= set(candidate.key_points)
                    and set(original.callouts) <= set(candidate.callouts)
                    and all(table in candidate.all_tables for table in original.all_tables)
                    and set(original.source_locators) <= set(candidate.source_locators)
                    and set(original.source_block_ids) <= set(candidate.source_block_ids)):
                candidates.pop(index)
                break
        else:
            return False
    return True


# ===========================================================================
# Grounding gate and one-pass repair
# ===========================================================================




















def _iter_section_text_fields(section: NoteSection, section_index: int):
    """Yield displayable section fields with stable paths for issue reports."""
    yield section_index, f"sections[{section_index}].heading", section.heading
    for field_name in (
        "paragraphs", "bullets", "examples", "steps", "formulas", "key_points",
        "source_locators",
    ):
        for item_index, value in enumerate(getattr(section, field_name)):
            yield section_index, f"sections[{section_index}].{field_name}[{item_index}]", value
    for item_index, definition in enumerate(section.definitions):
        yield section_index, f"sections[{section_index}].definitions[{item_index}].term", definition.term
        yield section_index, f"sections[{section_index}].definitions[{item_index}].definition", definition.definition
    for table_index, table in enumerate(section.all_tables):
        for header_index, value in enumerate(table.headers):
            yield section_index, f"sections[{section_index}].tables[{table_index}].headers[{header_index}]", value
        for row_index, row in enumerate(table.rows):
            for cell_index, value in enumerate(row):
                yield section_index, f"sections[{section_index}].tables[{table_index}].rows[{row_index}][{cell_index}]", value
    for item_index, callout in enumerate(section.callouts):
        yield section_index, f"sections[{section_index}].callouts[{item_index}].text", callout.text


def _signal_matches(candidate: object, expected: object) -> bool:
    return (
        getattr(candidate, "kind", "") == getattr(expected, "kind", "")
        and getattr(candidate, "value", "") == getattr(expected, "value", "")
        and (
            not getattr(candidate, "unit", "")
            or not getattr(expected, "unit", "")
            or getattr(candidate, "unit", "") == getattr(expected, "unit", "")
        )
    )


def _signal_occurrence(notes: StructuredNotes, signal: object) -> tuple[int, str, str]:
    """Locate the first artifact field that asserts *signal*, if any."""
    for section_index, field, text in (
        item
        for index, section in enumerate(notes.sections)
        for item in _iter_section_text_fields(section, index)
    ):
        if any(_signal_matches(found, signal) for found in extract_signals(text, mask=False)):
            return section_index, field, text[:1_000]
    return -1, "", ""


def _section_for_evidence(notes: StructuredNotes, evidence: str) -> int:
    """Choose the least-surprising section for a source-only addition."""
    words = content_words(evidence)
    if not words or not notes.sections:
        return -1
    scores = [len(words & content_words(section_plain_text(section))) for section in notes.sections]
    best = max(scores, default=0)
    return scores.index(best) if best else -1


def build_repair_issues(
    notes: StructuredNotes,
    report: NoteQualityReport,
    source: str,
    *,
    limit: int = MAX_REPAIR_SIGNALS,
) -> tuple[RepairIssue, ...]:
    """Normalize evidence findings into minimal, issue-specific repair commands.

    The returned data intentionally includes the offending span and its source
    window. It is used for provider input only; logs report codes and counts,
    never source or artifact text.
    """
    issues: list[RepairIssue] = []
    audit = report.audit
    evidence_by_signal = {
        (signal.kind, signal.value, signal.unit): window
        for signal, window in evidence_windows(
            source, [*audit.missing, *audit.fabricated], radius=REPAIR_WINDOW_CHARS
        )
    }
    for signal in audit.fabricated:
        section_index, field, current = _signal_occurrence(notes, signal)
        code = REPAIR_WRONG_NUMBER if signal.kind == "number" else REPAIR_WRONG_TERM
        risk = classify_claim_risk(current or signal.label)
        issues.append(
            RepairIssue(
                code=code,
                severity="critical",
                section_id=f"s{section_index + 1}" if section_index >= 0 else "",
                field=field,
                current_text=current or signal.label,
                source_evidence=evidence_by_signal.get((signal.kind, signal.value, signal.unit), ""),
                action="REMOVE_OR_REWRITE_FROM_SOURCE",
                source_signal_metadata=(
                    ("kind", signal.kind), ("label", signal.label),
                    ("value", signal.value), ("unit", signal.unit), ("risk", risk),
                ),
            )
        )
    for claim in sorted(report.unsupported_claims, key=lambda item: item.risk != "high"):
        source_evidence = source[claim.span[0]:claim.span[1]].strip() if claim.span[1] else ""
        issues.append(
            RepairIssue(
                code=REPAIR_UNSUPPORTED_CLAIM,
                severity="critical",
                section_id=f"s{claim.section_index + 1}" if claim.section_index >= 0 else "",
                field=claim.field,
                current_text=claim.claim[:1_000],
                source_evidence=source_evidence[:1_000],
                action="REMOVE_OR_REWRITE_FROM_SOURCE",
                source_signal_metadata=(
                    ("shared_ratio", f"{claim.shared_ratio:.3f}"), ("risk", claim.risk)
                ),
            )
        )
    for signal in audit.missing:
        code = REPAIR_MISSING_NUMBER if signal.kind == "number" else REPAIR_MISSING_TERM
        evidence = evidence_by_signal.get((signal.kind, signal.value, signal.unit), "")
        section_index = _section_for_evidence(notes, evidence)
        issues.append(
            RepairIssue(
                code=code,
                severity="high",
                section_id=f"s{section_index + 1}" if section_index >= 0 else "",
                field="",
                current_text="",
                source_evidence=evidence,
                action="ADD_FROM_SOURCE",
                source_signal_metadata=(
                    ("kind", signal.kind), ("label", signal.label),
                    ("value", signal.value), ("unit", signal.unit),
                ),
            )
        )
    # Signal coverage has priority. Sentence gaps are supplemental and are
    # capped so repair never becomes an unbounded source resend.
    if report.coverage.ratio < FINAL_SENTENCE_COVERAGE_FLOOR:
        for gap in find_coverage_gaps(source, notes, max_gaps=3):
            section_index = _section_for_evidence(notes, gap)
            issues.append(
                RepairIssue(
                    code=REPAIR_MISSING_CONTENT,
                    severity="medium",
                    section_id=f"s{section_index + 1}" if section_index >= 0 else "",
                    field="",
                    source_evidence=gap[:COVERAGE_GAP_CHARS],
                    action="ADD_FROM_SOURCE",
                )
            )
    if report.tables_rejected:
        issues.append(
            RepairIssue(
                code=REPAIR_TABLE,
                severity="medium",
                current_text="; ".join(report.dropped_cells[:4]),
                action="KEEP_REMOVED_UNLESS_SOURCE_SUPPORTS_A_VALID_TABLE",
            )
        )
    if report.locators_rejected:
        issues.append(
            RepairIssue(
                code=REPAIR_LOCATOR,
                severity="low",
                action="REMOVE_UNSUPPORTED_LOCATORS",
                source_signal_metadata=(("rejected", str(report.locators_rejected)),),
            )
        )
    # Preserve priority order while collapsing duplicate commands for the same
    # field/signal. A single command may carry several equivalent detector
    # observations but should never cause duplicate provider edits.
    unique: list[RepairIssue] = []
    seen: set[tuple[str, str, str, str]] = set()
    for issue in issues:
        key = (issue.code, issue.section_id, issue.field, issue.current_text)
        if key not in seen:
            seen.add(key)
            unique.append(issue)
    # High-risk medical assertions lead the bounded request, irrespective of
    # how many lower-risk term/coverage findings appeared before them.
    unique.sort(
        key=lambda issue: dict(issue.source_signal_metadata).get("risk") != "high"
    )
    return tuple(unique[:max(1, limit)])


def _subset_notes(notes: StructuredNotes, sections: Sequence[NoteSection]) -> StructuredNotes:
    """The notes limited to ``sections`` (global fields kept: they are cheap)."""
    return replace(notes, sections=tuple(sections))


def build_repair_document(
    notes: StructuredNotes,
    report: NoteQualityReport,
    source: str,
    *,
    mode: str = "full",
    sections: Sequence[NoteSection] | None = None,
    issues: Sequence[RepairIssue] | None = None,
    pass_name: str = "claim_repair",
) -> str:
    """Build a bounded, command-driven edit request, never a generic rewrite.

    The provider receives only the affected section JSON, normalized issue
    records, and the sentence/window that supports each requested change. Valid
    sections and valid spans are explicitly immutable. When no correct source
    replacement is visible, the command requires removal rather than a guess.
    """
    selected_issues = tuple(issues or build_repair_issues(notes, report, source))
    selected_issues = selected_issues[:MAX_REPAIR_SIGNALS]
    targeted = sections is not None
    booklet = _subset_notes(notes, sections) if sections is not None else notes
    draft = DRAFT_HEADING + "\n" + json.dumps(compact_notes_payload(booklet), ensure_ascii=False)
    issue_json = json.dumps(
        [issue.to_payload() for issue in selected_issues], ensure_ascii=False, separators=(",", ":")
    )
    scope = (
        "فقط همین بخش‌ها را، به همان ترتیب و با همان عنوان، برگردانید؛ بخش‌های دیگر "
        "در این درخواست وجود ندارند و نباید ساخته شوند.\n"
        if targeted
        else ""
    )
    number_floor, term_floor = coverage_thresholds(resolve_note_mode(mode))
    issue_labels: list[str] = []
    if any(issue.code in REPAIR_COVERAGE_CODES for issue in selected_issues):
        issue_labels.append("### موارد جامانده از جزوه: فقط با شاهد منبعِ همان مسئله برگردانید.")
    if any(issue.code in REPAIR_CRITICAL_CODES for issue in selected_issues):
        issue_labels.append("### مواردی که در متن منبع نیست: حذف کنید یا فقط با شاهد درست بازنویسی کنید.")
    if any(dict(issue.source_signal_metadata).get("risk") == "high" for issue in selected_issues):
        issue_labels.append(
            "### اولویت ایمنی پزشکی: برای دوز، درمان، تشخیص یا آستانهٔ بالینی "
            "بدون شاهد دقیق فقط حذف کنید؛ مقدار یا توصیهٔ جایگزین نسازید."
        )
    return "\n\n".join(
        tuple(issue_labels) + (
            "### فرمان تعمیر\n"
            f"مرحله: {pass_name}\n"
            + scope
            + "شما جزوهٔ تازه تولید نمی‌کنید؛ فقط همین پیش‌نویس را ویرایش می‌کنید. "
            "کمترین بازهٔ لازم را تغییر دهید، همهٔ بخش‌ها و جمله‌های معتبر را حفظ کنید، "
            "ترتیب منبع را تغییر ندهید و فقط از شواهد زیر استفاده کنید. اگر جایگزین درست "
            "از شواهد پیدا نیست، ادعای بی‌پشتوانه را حذف کنید؛ هرگز حدس نزنید.\n"
            f"پوشش اعداد/اصطلاح‌ها فقط در صورت داشتن شاهد منبع می‌تواند به {number_floor:.0%}/"
            f"{term_floor:.0%} برسد.",
            "### مسئله‌های دقیق تعمیر (JSON)\n" + issue_json,
            "### قرارداد خروجی\n"
            "فقط یک شیء JSON معتبر با همان schema پیش‌نویس برگردانید. هیچ بخش، عدد، اصطلاح، "
            "مرجع، دوز، تاریخ یا جملهٔ تازه‌ای که در شواهد نیست اضافه نکنید.",
            draft,
        )
    )


_SCRUB_SENTENCE = re.compile(r"(?<=[.!?؟…])\s+")
_SCRUB_LOCAL_CLAUSE = re.compile(
    r"(?<=[،,؛;:])\s+|\s+(?=(?:و|اما|ولی|بلکه|سپس|همچنین|and|but|then)\s+)",
    re.IGNORECASE,
)
_SCRUB_LEADING_CONNECTOR = re.compile(
    r"^(?:و|اما|ولی|بلکه|سپس|همچنین|and|but|then)\s+", re.IGNORECASE
)


def _scrub_occurrence_matches(
    occurrence: Signal,
    rejected: frozenset[Signal | str],
) -> bool:
    for item in rejected:
        if isinstance(item, Signal):
            if (
                item.kind == occurrence.kind
                and item.value == occurrence.value
                and (item.kind != "number" or item.unit == occurrence.unit)
            ):
                return True
        elif item == occurrence.value:
            # Compatibility for older callers that supplied a value-only set.
            return True
    return False


def _clause_has_source_support(
    clause: str, source_sentence_words: Sequence[frozenset[str]]
) -> bool:
    words = content_words(clause)
    if not words:
        return True
    if not source_sentence_words:
        return False
    return max(
        (len(words & source_words) / len(words) for source_words in source_sentence_words),
        default=0.0,
    ) >= MIN_CLAIM_SUPPORT


def _remove_local_spans(text: str, spans: Sequence[tuple[int, int]]) -> str:
    if not spans:
        return text
    chars = list(text)
    for start, end in sorted(set(spans), reverse=True):
        for index in range(max(0, start), min(len(chars), end)):
            if chars[index] not in "\r\n":
                chars[index] = " "
    cleaned = "".join(chars)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\(\s*\)|\[\s*\]", "", cleaned)
    cleaned = re.sub(r"\s+([،,؛;:])", r"\1", cleaned)
    cleaned = re.sub(r"([،,؛;:])\s*([،,؛;:])", r"\1", cleaned)
    return cleaned.strip()


def _scrub_text(
    text: str,
    *,
    fabricated_numbers: frozenset[Signal | str] = frozenset(),
    fabricated_terms: frozenset[Signal | str] = frozenset(),
    unsupported_claims: frozenset[str] = frozenset(),
    source: str = "",
) -> tuple[str, int]:
    """Remove only the unsupported local fact/claim; retain adjacent content.

    Numeric and term matchers now target exact occurrence spans (including
    Persian number words and units). Independent clauses are salvaged locally;
    only a high-risk medical clause is removed as a unit when it contains an
    unsupported assertion. Claim-level removal is separately checked against
    source clauses so one unsupported clause cannot erase a supported neighbor.
    """
    if not text or not (fabricated_numbers or fabricated_terms or unsupported_claims):
        return text, 0
    source_sentence_words = [
        content_words(sentence) for sentence in split_sentences(source)
    ]
    if not source_sentence_words and source:
        source_sentence_words = [content_words(source)]
    normalized_claims = {
        " ".join(normalize_for_compare(claim).split())
        for claim in unsupported_claims
        if claim.strip()
    }
    kept_sentences: list[str] = []
    removed = 0
    for sentence in _SCRUB_SENTENCE.split(text):
        stripped = sentence.strip()
        if not stripped:
            continue
        normalized_sentence = " ".join(normalize_for_compare(stripped).split())
        sentence_is_unsupported = any(
            claim and (normalized_sentence == claim or claim in normalized_sentence)
            for claim in normalized_claims
        )
        clauses = [part.strip() for part in _SCRUB_LOCAL_CLAUSE.split(stripped) if part.strip()]
        if not clauses:
            continue
        kept_clauses: list[str] = []
        prior_clause_removed = False
        for clause in clauses:
            if sentence_is_unsupported and source:
                if not _clause_has_source_support(clause, source_sentence_words):
                    removed += 1
                    prior_clause_removed = True
                    continue
            elif sentence_is_unsupported:
                removed += 1
                prior_clause_removed = True
                continue

            number_hits = [
                occurrence
                for occurrence in extract_number_occurrences(clause, mask=False)
                if _scrub_occurrence_matches(occurrence.signal, fabricated_numbers)
            ]
            term_hits = [
                occurrence
                for occurrence in extract_term_occurrences(clause)
                if _scrub_occurrence_matches(occurrence.signal, fabricated_terms)
            ]
            if (number_hits or term_hits) and classify_claim_risk(clause) == "high":
                # For dose/treatment/diagnosis/threshold assertions, keeping the
                # surrounding imperative or condition without its value can
                # itself be unsafe. The clause split protects neighboring facts.
                removed += 1
                prior_clause_removed = True
                continue
            spans = [
                (occurrence.start, occurrence.end)
                for occurrence in (*number_hits, *term_hits)
            ]
            cleaned = _remove_local_spans(clause, spans)
            removed += len(set(spans))
            if not cleaned:
                prior_clause_removed = True
                continue
            if prior_clause_removed:
                cleaned = _SCRUB_LEADING_CONNECTOR.sub("", cleaned).strip()
            kept_clauses.append(cleaned)
            prior_clause_removed = False
        if kept_clauses:
            # A removed clause can leave a separator hanging at the join point;
            # trim only that punctuation and preserve the remaining words.
            kept_clauses[-1] = kept_clauses[-1].rstrip(" ،,؛;:")
            sentence_result = " ".join(part for part in kept_clauses if part).strip()
            if sentence_result:
                kept_sentences.append(sentence_result)
    if removed == 0:
        return text, 0
    return " ".join(kept_sentences), removed


def scrub_unsupported_content(
    notes: StructuredNotes, report: NoteQualityReport, *, source: str = ""
) -> tuple[StructuredNotes, int]:
    """Deterministically remove source-disproved claims without gutting a draft.

    This is the final safe recovery after a targeted repair fails or cannot
    establish a replacement. It handles fabricated numbers, invented terms and
    prose claims, unlike the former number-only scrub.
    """
    fabricated_numbers = frozenset(
        signal for signal in report.audit.fabricated if signal.kind == "number"
    )
    fabricated_terms = frozenset(
        signal for signal in report.audit.fabricated if signal.kind in ("term", "url")
    )
    unsupported_claims = frozenset(
        normalize_for_compare(claim.claim)
        for claim in report.unsupported_claims
        if claim.claim.strip()
    )
    if not (fabricated_numbers or fabricated_terms or unsupported_claims):
        return notes, 0
    removed = 0

    def scrub(value: str) -> str:
        nonlocal removed
        cleaned, count = _scrub_text(
            value,
            fabricated_numbers=fabricated_numbers,
            fabricated_terms=fabricated_terms,
            unsupported_claims=unsupported_claims,
            source=source,
        )
        removed += count
        return cleaned

    def scrub_tuple(values_in: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(value for value in (scrub(item) for item in values_in) if value.strip())

    sections: list[NoteSection] = []
    for section_index, section in enumerate(notes.sections, start=1):
        definitions_list: list[NoteDefinition] = []
        for entry in section.definitions:
            cleaned_term = scrub(entry.term)
            cleaned_definition = scrub(entry.definition)
            if cleaned_term.strip() and cleaned_definition.strip():
                definitions_list.append(
                    replace(entry, term=cleaned_term, definition=cleaned_definition)
                )
        definitions = tuple(definitions_list)
        callouts_list: list[NoteCallout] = []
        for callout in section.callouts:
            cleaned_callout = scrub(callout.text)
            if cleaned_callout.strip():
                callouts_list.append(replace(callout, text=cleaned_callout))
        callouts = tuple(callouts_list)
        tables: list[NoteTable] = []
        for table in section.all_tables:
            headers = [scrub(header) for header in table.headers]
            if not all(header.strip() for header in headers):
                continue
            rows = [
                [scrub(cell) for cell in row]
                for row in table.rows
            ]
            rows = [row for row in rows if any(cell.strip() for cell in row)]
            if rows:
                tables.append(
                    replace(table, caption=scrub(table.caption), headers=headers, rows=rows)
                )
        cleaned = replace(
            section,
            heading=scrub(section.heading) or f"بخش {to_persian_digits(section_index)}",
            paragraphs=scrub_tuple(section.paragraphs),
            bullets=scrub_tuple(section.bullets),
            definitions=definitions,
            examples=scrub_tuple(section.examples),
            steps=scrub_tuple(section.steps),
            formulas=scrub_tuple(section.formulas),
            key_points=scrub_tuple(section.key_points),
            callouts=callouts,
            table=tables[0] if tables else None,
            tables=tuple(tables[1:]),
        )
        if cleaned.has_content:
            sections.append(cleaned)
    tips_list: list[PracticalTip] = []
    for tip in notes.practical_tips:
        cleaned_tip = scrub(tip.text)
        cleaned_basis = scrub(tip.basis)
        if cleaned_tip.strip() and cleaned_basis.strip():
            tips_list.append(replace(tip, text=cleaned_tip, basis=cleaned_basis))
    tips = tuple(tips_list)
    glossary_list: list[GlossaryEntry] = []
    for glossary_entry in notes.glossary:
        cleaned_glossary_term = scrub(glossary_entry.term)
        cleaned_glossary = scrub(glossary_entry.definition)
        if cleaned_glossary_term.strip() and cleaned_glossary.strip():
            glossary_list.append(
                replace(
                    glossary_entry,
                    term=cleaned_glossary_term,
                    definition=cleaned_glossary,
                )
            )
    glossary = tuple(glossary_list)
    practice_list: list[PracticeQuestion] = []
    for qa in notes.practice_questions:
        cleaned_q = scrub(qa.question)
        cleaned_a = scrub(qa.answer)
        if cleaned_q.strip():
            practice_list.append(replace(qa, question=cleaned_q, answer=cleaned_a))
    scrubbed = replace(
        notes,
        title=scrub(notes.title),
        subtitle=scrub(notes.subtitle),
        summary=scrub(notes.summary),
        sections=tuple(sections),
        key_points=scrub_tuple(notes.key_points),
        learning_objectives=scrub_tuple(notes.learning_objectives),
        review_questions=scrub_tuple(notes.review_questions),
        practice_questions=tuple(practice_list),
        common_mistakes=scrub_tuple(notes.common_mistakes),
        final_review=scrub_tuple(notes.final_review),
        practical_tips=tips,
        glossary=glossary,
        quality_state=QUALITY_DEGRADED,
    )
    if removed:
        logger.warning("note deterministic scrub removed=%d source-disproved span(s)", removed)
    return scrubbed, removed


def scrub_fabricated_numbers(
    notes: StructuredNotes, audit: SignalAudit
) -> tuple[StructuredNotes, int]:
    """Backward-compatible number-only scrub used by older call sites/tests."""
    report = NoteQualityReport(audit=audit, coverage=sentence_coverage("", notes))
    return scrub_unsupported_content(notes, report)

def _critical_issue_count(report: NoteQualityReport) -> int:
    return len(report.audit.fabricated) + len(report.unsupported_claims)


def _repair_priority(report: NoteQualityReport) -> tuple[int, int, int, int, int, int]:
    """Lexicographic quality: faithfulness dominates recall and presentation."""
    return (
        -_critical_issue_count(report),
        -len(report.audit.fabricated),
        -len(report.unsupported_claims),
        -len(report.audit.missing),
        int(round(report.audit.number_coverage * 10_000)),
        int(round(report.audit.term_coverage * 10_000)),
    )


def repair_improves(candidate: NoteQualityReport, current: NoteQualityReport) -> bool:
    """Legacy quality comparison retained for API compatibility.

    The live booklet repair loop does not call this helper; candidate acceptance
    is determined by targeted local validation followed by full re-verification.
    """
    current_critical = _critical_issue_count(current)
    candidate_critical = _critical_issue_count(candidate)
    if candidate_critical > current_critical:
        return False
    if candidate_critical < current_critical:
        return True
    if candidate.audit.fabricated or candidate.unsupported_claims:
        # No priority win, and a hard failure remains: do not swap a known bad
        # artifact for a differently bad one.
        return False
    if candidate.audit.number_coverage + 1e-9 < current.audit.number_coverage:
        return False
    if candidate.audit.term_coverage + 1e-9 < current.audit.term_coverage - 0.05:
        return False
    if candidate.coverage.ratio + 0.05 < current.coverage.ratio:
        return False
    return _repair_priority(candidate) > _repair_priority(current) or (
        candidate.coverage.ratio > current.coverage.ratio + 1e-9
    )












def ensure_structured_booklet(notes: StructuredNotes, source: str) -> StructuredNotes:
    """Repair mandatory booklet structure locally, preserving source content.

    A malformed/empty model shape is replaced with a source-preserving outline;
    optional sections are never invented. The function is intentionally local
    and deterministic so schema/format problems do not require another provider
    call or turn a usable transcript into a failed job.
    """
    source_usable = is_usable_transcript(source)
    if not source_usable and not any(section.has_content for section in notes.sections):
        raise StructuringError("متن پیاده‌سازی‌شده برای ساخت جزوه محتوای قابل‌استفاده‌ای نداشت.")
    sections: list[NoteSection] = []
    changed = False
    for index, section in enumerate(notes.sections, start=1):
        body = section_plain_text(replace(section, heading="")).strip()
        if not section.has_content or not body:
            changed = True
            continue
        heading = section.heading.strip() or f"بخش {to_persian_digits(index)}"
        if heading != section.heading:
            changed = True
        sections.append(replace(section, heading=heading))
    if not sections:
        if not source_usable:
            raise StructuringError("متن پیاده‌سازی‌شده برای ساخت جزوه محتوای قابل‌استفاده‌ای نداشت.")
        return deterministic_fallback_notes(source)

    title = notes.title.strip()
    if not title or normalize_for_compare(title) in _GENERIC_BOOKLET_TITLES:
        if source_usable:
            title = _fallback_title(source)
        else:
            title = sections[0].heading.strip() if sections else "جزوهٔ گاماس"
        changed = True

    # A final review is mandatory for a delivered full booklet. When a provider
    # omits it, reuse already source-grounded material rather than fabricate a
    # new recap or spend another whole-booklet request.
    final_review = tuple(item for item in notes.final_review if item.strip())
    if not final_review:
        candidates = list(notes.key_points)
        if not candidates:
            candidates = [point for section in sections for point in section.key_points]
        if not candidates:
            candidates = [
                value
                for section in reversed(sections)
                for value in (*section.paragraphs, *section.bullets)
                if value.strip()
            ]
        final_review = tuple(dict.fromkeys(candidates[:8]))
        changed = True
    if changed and notes.quality_state == QUALITY_VERIFIED:
        state = QUALITY_REPAIRED
    else:
        state = notes.quality_state
    return replace(
        notes,
        title=title,
        sections=tuple(sections),
        final_review=final_review,
        quality_state=state,
    )


# ===========================================================================
# The map-reduce pipeline
# ===========================================================================


def effective_chunk_chars(
    settings: Settings, *, system_prompt: str, extra_reserve_chars: int = 0
) -> int:
    """Return the authoritative safe source-character ceiling for one request."""
    budget = build_chunk_budget(
        settings, system=system_prompt,
        user_metadata=" " * max(0, extra_reserve_chars),
        schema=_response_schema(settings), task="BOOKLET_GENERATION",
    )
    if budget.input_tokens <= 0 or budget.chunk_char_ceiling <= 0:
        raise StructuringError(
            "پنجرهٔ زمینهٔ مدل پس از کسر دستور، قالب، سقف پاسخ و حاشیهٔ ایمنی، فضایی برای متن ورودی ندارد."
        )
    return budget.chunk_char_ceiling


def effective_compile_max_chars(
    settings: Settings, *, mode: str = "full", presentation: bool = False
) -> int:
    """Editorial character ceiling; route dispatch also checks actual token budgets."""
    from .booklet.synthesis import synthesis_schema

    available_tokens = booklet_input_budget(
        settings, system=synthesis_system_prompt(), user_metadata="",
        schema=synthesis_schema() if settings.note_structured_output else None, task="BOOKLET_COMPILE",
    )
    if available_tokens <= 0:
        return 0
    derived = min(int(available_tokens * settings.llm_token_estimation_chars_per_token), COMPILE_HARD_MAX_CHARS)
    if settings.note_compile_max_chars > 0:
        return min(settings.note_compile_max_chars, derived)
    return derived


MAX_NOTE_CONCURRENCY = 8


def _note_semaphore(settings: Settings, chunks: int) -> asyncio.Semaphore:
    """Bound map concurrency by the setting *and* the number of chunks.

    A semaphore of ``NOTE_CONCURRENCY`` over two chunks is two idle slots, and
    over a hundred chunks it is a rate-limit generator; the useful limit is the
    smaller of the configured value and the actual work, capped at
    :data:`MAX_NOTE_CONCURRENCY`.
    """
    configured = max(1, int(getattr(settings, "note_concurrency", 1) or 1))
    return asyncio.Semaphore(max(1, min(configured, MAX_NOTE_CONCURRENCY, max(1, chunks))))




_SectionKey = tuple[str, int, int]


def _section_key(unit: SemanticUnit) -> _SectionKey:
    return unit.topic_id, unit.source_range.start_offset, unit.source_range.end_offset


@dataclass(slots=True)
class SectionCheckpoint:
    """Job-local progress. Serialize via a caller-owned, trusted checkpoint store.

    It is not a booklet artifact. Only verified response shapes are retained;
    local fallback and failed provider replies are not cached as successes.
    """

    fingerprint: str = ""
    plan: ContentPlan | None = None
    completed: dict[_SectionKey, StructuredNotes] = dataclass_field(default_factory=dict)
    split_reasons: dict[_SectionKey, str] = dataclass_field(default_factory=dict)
    lineage_events: list[dict[str, Any]] = dataclass_field(default_factory=list)

    def record_event(self, **event: Any) -> None:
        record_lineage_event(self.lineage_events, **event)

    def to_payload(self) -> dict:
        return {
            "version": 2, "fingerprint": self.fingerprint,
            "plan": self.plan.to_payload() if self.plan is not None else None,
            "completed": [[list(key), notes.to_payload()] for key, notes in sorted(self.completed.items())],
            "splits": [[list(key), reason] for key, reason in sorted(self.split_reasons.items())],
            "lineage_events": list(self.lineage_events),
        }

    @classmethod
    def from_payload(cls, payload: object) -> SectionCheckpoint:
        if (not isinstance(payload, dict) or payload.get("version") not in (1, 2)
                or not isinstance(payload.get("fingerprint"), str)):
            raise ValueError("invalid section checkpoint")
        plan = ContentPlan.from_payload(payload["plan"]) if payload.get("plan") is not None else None
        checkpoint = cls(payload["fingerprint"], plan)
        if payload.get("version") == 2:
            events = payload.get("lineage_events")
            if not isinstance(events, list):
                raise ValueError("invalid lineage event list")
            for event in events:
                if (not isinstance(event, dict)
                        or not isinstance(event.get("stage"), str)
                        or not isinstance(event.get("event"), str)
                        or not isinstance(event.get("status"), str)
                        or type(event.get("sequence")) is not int or event["sequence"] < 1
                        or any(not isinstance(event.get(field, ""), str)
                               for field in ("unit_id", "request_id", "reason"))
                        or any(not isinstance(event.get(field, []), list)
                               or any(not isinstance(value, str) for value in event.get(field, []))
                               for field in ("topic_ids", "source_block_ids", "section_ids"))
                        or (event.get("source_range") is not None
                            and (not isinstance(event["source_range"], list)
                                 or len(event["source_range"]) != 2
                                 or any(type(value) is not int for value in event["source_range"])) )):
                    raise ValueError("invalid lineage event")
                # Rebuild from the strict, content-free fields only. This keeps
                # checkpoint payloads from becoming a source/prompt side channel.
                checkpoint.lineage_events.append({
                    "sequence": event["sequence"],
                    "stage": event["stage"],
                    "event": event["event"],
                    "status": event["status"],
                    "unit_id": str(event.get("unit_id") or ""),
                    "request_id": str(event.get("request_id") or ""),
                    "topic_ids": [str(value) for value in event.get("topic_ids", ())],
                    "source_range": event.get("source_range"),
                    "source_block_ids": [str(value) for value in event.get("source_block_ids", ())],
                    "section_ids": [str(value) for value in event.get("section_ids", ())],
                    "reason": str(event.get("reason") or "")[:80],
                })
        for field in ("completed", "splits"):
            items = payload.get(field)
            if not isinstance(items, list):
                raise ValueError("invalid section checkpoint entries")
            seen: set[_SectionKey] = set()
            for item in items:
                if not isinstance(item, list) or len(item) != 2:
                    raise ValueError("invalid section checkpoint entry")
                key, data = item
                if (not isinstance(key, list) or len(key) != 3 or not isinstance(key[0], str)
                        or type(key[1]) is not int or type(key[2]) is not int or not 0 <= key[1] < key[2]):
                    raise ValueError("invalid section checkpoint range key")
                identity = (key[0], key[1], key[2])
                if identity in seen:
                    raise ValueError("duplicate section checkpoint range key")
                seen.add(identity)
                if field == "completed" and isinstance(data, dict):
                    checkpoint.completed[identity] = _load_json_payload(data)
                elif field == "splits" and data in ("context_overflow", "output_truncation"):
                    checkpoint.split_reasons[identity] = data
                else:
                    raise ValueError("invalid section checkpoint entry value")
        if checkpoint.completed.keys() & checkpoint.split_reasons.keys():
            raise ValueError("completed section cannot also require splitting")
        if not checkpoint.fingerprint and (checkpoint.completed or checkpoint.split_reasons):
            raise ValueError("unbound section checkpoint")
        return checkpoint


class SectionGenerationError(StructuringError):
    """An incomplete map can be resumed, never delivered as a complete booklet.

    ``partial_notes`` is a degraded diagnostic artifact containing only valid
    completed sections. The checkpoint is the authoritative resume payload;
    callers may retain the partial draft but must not claim complete coverage.
    """

    def __init__(self, failures: tuple[FailedSection, ...], checkpoint: SectionCheckpoint) -> None:
        super().__init__("یک یا چند موضوع ساخته نشد؛ جزوهٔ ناقص به‌عنوان خروجی کامل تحویل داده نمی‌شود.")
        self.failures = failures
        self.checkpoint = checkpoint
        completed = [checkpoint.completed[key] for key in sorted(checkpoint.completed)]
        self.partial_notes = (
            replace(
                merge_structured_notes(completed),
                quality_state=QUALITY_DEGRADED,
                failed_sections=failures,
            )
            if completed else None
        )


CheckpointCallback = Callable[[SectionCheckpoint], Awaitable[None]]


_SECTION_LOCATOR_LINE = re.compile(
    r"(?m)^[ \t]*\[((?:صفحهٔ|اسلاید|بخش|page|slide|section)[ \t]+[^\]\n]{1,100})\][ \t]*$", re.I,
)


def _section_provenance(
    notes: StructuredNotes, source: SemanticSource, unit: SemanticUnit,
    plan: ContentPlan | None = None,
) -> StructuredNotes:
    # Bind to real blocks, even if an oversized page was split after its
    # locator line. Bracket delimiters are input syntax, not the stored label.
    refs = unit.source_range.block_ids
    locators = dict.fromkeys(
        " ".join(label.strip("[]").split())
        for block_id in refs
        for label in ((source.locators_by_id[block_id],) if block_id in source.locators_by_id else
                      _SECTION_LOCATOR_LINE.findall(source.blocks_by_id[block_id].text))
    )
    allowed = tuple(locators)
    topics = {topic.id: topic for topic in plan.topics} if plan is not None else {}
    covered = [topics[key] for key in unit.covered_topic_ids if key in topics]
    sections: list[NoteSection] = []
    for index, section in enumerate(notes.sections, 1):
        selected = topics.get(unit.topic_id)
        if covered:
            heading = normalize_for_compare(section.heading)
            exact_matches = [topic for topic in covered if normalize_for_compare(topic.title) == heading]
            if len(exact_matches) == 1:
                selected = exact_matches[0]
            elif len(covered) == len(notes.sections):
                # Packed generation requests are instructed to return one
                # section per topic. Position is a deterministic fallback when
                # headings are editorial variants rather than exact titles.
                selected = covered[index - 1]
        topic_id = selected.id if selected is not None else unit.topic_id
        parent_id = selected.parent_id if selected is not None else unit.parent_id
        sections.append(replace(
            section, source_locators=allowed, topic_id=topic_id, parent_topic_id=parent_id,
            section_id=f"{topic_id}:{unit.source_range.start_offset}:{unit.source_range.end_offset}:{index}",
            source_block_ids=refs,
        ))
    return replace(notes, input_ranges=(unit.source_range,), sections=tuple(sections))


_MAX_SHARED_TERMINOLOGY = 16


def _chapter_for_topic(topic: PlannedTopic, plan: ContentPlan) -> dict[str, str] | None:
    """Resolve chapter identity directly from the canonical ContentPlan."""
    if topic.chapter_id or topic.chapter_title:
        return {"id": topic.chapter_id, "title": topic.chapter_title}
    by_id = {item.id: item for item in plan.topics}
    root = topic
    seen: set[str] = {root.id}
    while root.parent_id and root.parent_id in by_id and root.parent_id not in seen:
        root = by_id[root.parent_id]
        seen.add(root.id)
    if root.title:
        return {"id": root.id, "title": root.title}
    return None


def _section_prompt_metadata(
    topic: PlannedTopic,
    plan: ContentPlan,
    position: int,
    *,
    strict: bool,
    packed_topics: Sequence[PlannedTopic] = (),
    source_body: str = "",
) -> str:
    # The plan projection is deliberately structural. No other topic's prose,
    # examples, numbers, or source text is included in this writer's request.
    # The explicit content expectations the section must not drop -- critical
    # terminology and important numbers -- travel under ``must_preserve`` so the
    # writer knows exactly what has to survive into the section, instead of
    # being left to notice every term or number on its own. Source-grounded
    # facts (``important_facts``) are deliberately omitted here: they are full
    # source sentences already carried in the source body, and repeating them
    # would inflate the request budget without adding new information.
    #
    # For a packed or split unit the expectations are aggregated across only the
    # topics whose source ranges are actually in this unit (``packed_topics``),
    # never a sibling topic whose blocks were not assigned here. When the
    # unit's source body is available, expectations are further scoped to the
    # signals that actually appear in that body, so a split leaf is never asked
    # to preserve a term or number from a block it does not own. Only non-empty
    # expectations are included; an empty list means the source had none, never
    # that one was lost.
    scoped = packed_topics or (topic,)
    terms: list[str] = []
    numbers: list[str] = []
    dimensions: list[str] = []
    for item in scoped:
        terms.extend(item.critical_terms)
        numbers.extend(item.important_numbers)
        dimensions.extend(item.required_dimensions)
    if source_body:
        terms = [term for term in terms if term in source_body]
        numbers = [number for number in numbers if number in source_body]
    must_preserve: dict[str, tuple[str, ...]] = {}
    if terms:
        must_preserve["terms"] = tuple(dict.fromkeys(terms))
    if numbers:
        must_preserve["numbers"] = tuple(dict.fromkeys(numbers))
    # The dimensions the plan derived from the source are a *minimum* content
    # contract, not a hint. They travel next to ``must_preserve`` for the same
    # reason: the writer must not have to rediscover, on its own, that this
    # range explains a mechanism, carries an example, or states an exception.
    required_dimensions = tuple(dict.fromkeys(dimensions))
    if required_dimensions:
        must_preserve["dimensions"] = required_dimensions

    by_id = {item.id: item for item in plan.topics}
    prev_topic = plan.topics[position - 2] if position > 1 else None
    next_topic = plan.topics[position] if position < len(plan.topics) else None

    dependencies = [
        {"id": dep_id, "title": by_id[dep_id].title}
        for dep_id in topic.depends_on
        if dep_id in by_id and by_id[dep_id].title
    ]

    # Collect compact shared canonical terminology: only terms that appear in
    # at least two topics across the plan (genuinely shared booklet terms), so
    # single-topic tokens never leak into an unrelated unit's prompt.
    term_counts: dict[str, int] = {}
    for item in plan.topics:
        for term in dict.fromkeys(item.critical_terms):
            if term:
                term_counts[term] = term_counts.get(term, 0) + 1
    shared_terms: list[str] = []
    for neighbor in (
        *(by_id[d] for d in topic.depends_on if d in by_id),
        *(item for item in (prev_topic, next_topic) if item is not None),
        *plan.topics,
    ):
        for term in neighbor.critical_terms:
            if term and term_counts.get(term, 0) >= 2 and term not in shared_terms:
                shared_terms.append(term)
                if len(shared_terms) >= _MAX_SHARED_TERMINOLOGY:
                    break
        if len(shared_terms) >= _MAX_SHARED_TERMINOLOGY:
            break

    topic_payload: dict[str, object] = {
        "id": topic.id,
        "title": topic.title,
        "parent_id": topic.parent_id,
        "dimensions_if_evidenced": topic.required_dimensions,
        "must_preserve": must_preserve,
    }
    if dependencies:
        topic_payload["depends_on"] = dependencies

    plan_payload: dict[str, object] = {
        "position": position,
        "topic_count": len(plan.topics),
        "previous_id": prev_topic.id if prev_topic is not None else None,
        "next_id": next_topic.id if next_topic is not None else None,
    }
    if prev_topic is not None and prev_topic.title:
        plan_payload["previous_title"] = prev_topic.title
    if next_topic is not None and next_topic.title:
        plan_payload["next_title"] = next_topic.title
    chapter = _chapter_for_topic(topic, plan)
    if chapter is not None:
        plan_payload["chapter"] = chapter
    if shared_terms:
        plan_payload["shared_terminology"] = tuple(shared_terms)

    payload: dict[str, object] = {
        "topic": topic_payload,
        "plan": plan_payload,
        "strict_grounding": strict,
    }
    if topic.description and (not source_body or topic.description in source_body):
        topic_payload["expected_content"] = topic.description
    if len(packed_topics) > 1:
        payload["packed_topics"] = [
            {"id": item.id, "title": item.title, **({"parent_id": item.parent_id} if item.parent_id else {})}
            for item in packed_topics
        ]
    return "موضوع و طرح (فقط ساختار): " + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class SectionWriter:
    """Bind topic-local generation to the existing provider router and semaphore."""

    def __init__(
        self, settings: Settings, session: aiohttp.ClientSession, *, mode: str = "full",
        semaphore: asyncio.Semaphore | None = None, checkpoint: SectionCheckpoint | None = None,
        on_checkpoint: CheckpointCallback | None = None,
    ) -> None:
        self.settings = settings
        self.session = session
        self.mode = mode
        self.semaphore = semaphore or _note_semaphore(settings, settings.note_concurrency)
        self.checkpoint = checkpoint if checkpoint is not None else SectionCheckpoint()
        self.recoveries: list[SemanticRecovery] = []
        self.failures: list[FailedSection] = []
        self._binding: tuple[NormalizedDocument, ContentPlan] | None = None
        self._on_checkpoint = on_checkpoint
        self._checkpoint_lock = asyncio.Lock()

    async def save_checkpoint(self) -> None:
        if self._on_checkpoint is not None:
            async with self._checkpoint_lock:
                try:
                    await self._on_checkpoint(self.checkpoint)
                except Exception as exc:
                    logger.warning("section checkpoint store failed error=%s", type(exc).__name__)

    def bind(self, document: NormalizedDocument, plan: ContentPlan, units: Sequence[SemanticUnit] = ()) -> None:
        if self._binding is not None and self._binding[0] is document and self._binding[1] is plan:
            return
        digest = hashlib.sha256(document.text.encode("utf-8", errors="surrogatepass"))
        digest.update(plan.to_json().encode("utf-8", errors="surrogatepass"))
        digest.update(section_writer_system_prompt().encode("utf-8"))
        digest.update(str((self.mode, self.settings.note_strict_grounding)).encode("ascii"))
        for unit in units:
            digest.update(repr(_section_key(unit)).encode("utf-8"))
        fingerprint = digest.hexdigest()
        if self.checkpoint.fingerprint and self.checkpoint.fingerprint != fingerprint:
            raise ValueError("section checkpoint belongs to a different source or plan")
        self.checkpoint.fingerprint = fingerprint
        self.checkpoint.plan = plan
        self._binding = (document, plan)

    def failure(self, source: SemanticSource, unit: SemanticUnit, exc: Exception) -> StructuredNotes:
        recovered: StructuredNotes | None = None
        if self.settings.note_enable_deterministic_fallback:
            try:
                recovered = deterministic_fallback_notes(source.body(unit), title=unit.title)
            except StructuringError:
                pass
        failure = FailedSection(unit.topic_id, unit.source_range, type(exc).__name__, recovered is not None)
        self.failures.append(failure)
        logger.warning("section writer topic=%s range=%d:%d outcome=%s error=%s", unit.topic_id,
                       unit.source_range.start_offset, unit.source_range.end_offset,
                       "FALLBACK" if recovered is not None else "FAILED", failure.error_type)
        if recovered is None:
            if self.checkpoint is not None:
                self.checkpoint.record_event(
                    stage="generated_sections", event="section_generation_failed", status="failed",
                    unit_id=unit.unit_id, topic_ids=unit.covered_topic_ids,
                    source_range=(unit.source_range.start_offset, unit.source_range.end_offset),
                    source_block_ids=unit.source_range.block_ids, reason=failure.error_type,
                )
            raise SectionGenerationError((failure,), self.checkpoint) from exc
        if unit.title and recovered.sections and recovered.sections[0].heading.startswith("بخش "):
            recovered = replace(
                recovered,
                sections=(replace(recovered.sections[0], heading=unit.title), *recovered.sections[1:]),
            )
        recovered = _section_provenance(
            recovered, source, unit, plan=self._binding[1] if self._binding is not None else None,
        )
        if self.checkpoint is not None:
            self.checkpoint.record_event(
                stage="generated_sections", event="deterministic_fallback", status="recovered",
                unit_id=unit.unit_id, topic_ids=unit.covered_topic_ids,
                source_range=(unit.source_range.start_offset, unit.source_range.end_offset),
                source_block_ids=unit.source_range.block_ids,
                section_ids=tuple(section.section_id for section in recovered.sections),
                reason=failure.error_type,
            )
        return recovered

    @staticmethod
    def topics_for_range(unit: SemanticUnit, plan: ContentPlan) -> tuple[PlannedTopic, ...]:
        ids = set(unit.covered_topic_ids)
        return tuple(topic for topic in plan.topics if topic.id in ids and any(
            span.start_offset < unit.source_range.end_offset
            and unit.source_range.start_offset < span.end_offset
            for span in topic.source_ranges
        ))

    @classmethod
    def rebind_split_unit(cls, unit: SemanticUnit, plan: ContentPlan) -> SemanticUnit:
        """Bind an overflow leaf to the topics its exact source range intersects."""
        topics = cls.topics_for_range(unit, plan)
        if not topics:
            return unit
        first = topics[0]
        return replace(unit, topic_id=first.id, title=first.title, parent_id=first.parent_id,
                       packed_topic_ids=tuple(topic.id for topic in topics) if len(topics) > 1 else (),
                       packed_titles=tuple(topic.title for topic in topics) if len(topics) > 1 else ())

    async def write_unit(
        self, topic: PlannedTopic, source: SemanticSource, unit: SemanticUnit, plan: ContentPlan,
        *, position: int, index: int, total: int, header: str = "", standalone: bool = False,
    ) -> StructuredNotes:
        def render(part: SemanticUnit) -> str:
            body = source.body(part)
            packed_topics = self.topics_for_range(part, plan)
            part_topic = packed_topics[0] if packed_topics else topic
            part_position = plan.topics.index(part_topic) + 1 if part_topic in plan.topics else position
            metadata = _section_prompt_metadata(
                part_topic,
                plan,
                part_position,
                strict=self.settings.note_strict_grounding,
                packed_topics=packed_topics if len(packed_topics) > 1 else (),
                source_body=body,
            )
            # A packed body owns several topics, not just the first one. The
            # plural topic marker makes the writer produce one section per
            # topic; otherwise the model sees one label and silently drops the
            # rest, leaving the verification pass to reconstruct them.
            covered = tuple(item.title for item in packed_topics) if len(packed_topics) > 1 else ()
            if total == 1:
                return build_chunk_message(body, index=1, total=1, topics=covered,
                                           header=(header or SINGLE_CHUNK_HEADER) + "\n" + metadata)
            return build_chunk_message(body, index=index, total=total, topic=part_topic.title,
                                       topics=covered, context_block=metadata, header=header)

        try:
            result = await _structure_piece(
                self.session, self.settings, source, unit, system_prompt=section_writer_system_prompt(),
                mode=self.mode, semaphore=self.semaphore, render=render, recovery_events=self.recoveries,
                writer=self, standalone=standalone,
            )
        except SectionGenerationError:
            raise
        except (LLMError, StructuringError) as exc:
            # A caller-supplied/legacy piece implementation may raise before
            # handing off to the normal leaf failure handler.
            return self.failure(source, unit, exc)
        return result if result.input_ranges else _section_provenance(result, source, unit, plan=plan)


async def generate_section(
    topic: PlannedTopic, document: NormalizedDocument, plan: ContentPlan, router: SectionWriter,
) -> NoteSection:
    """Write one planned topic, using the same mapper as booklet generation.

    The booklet path retains rich metadata and separate nested sections; the
    one-section adapter combines their typed content for single-topic callers.
    """
    if plan.topic(topic.id) != topic:
        raise ValueError("planned topic is not part of the supplied plan")
    units = build_semantic_topics(document, plan)
    unit = next((unit for unit in units if unit.topic_id == topic.id), None)
    if unit is None:
        raise ValueError("topic is not an independent semantic unit")
    router.bind(document, plan)
    source = SemanticSource(document)
    position = plan.topics.index(topic) + 1
    metadata = _section_prompt_metadata(topic, plan, position,
                                        strict=router.settings.note_strict_grounding,
                                        source_body=source.body(unit))
    budget = effective_chunk_chars(router.settings, system_prompt=section_writer_system_prompt(),
                                   extra_reserve_chars=len(metadata) + 200)
    units = source.fit([unit], lambda body: len(body) <= budget, max_probe_chars=budget)
    results: list[StructuredNotes] = []
    for start in range(0, len(units), MAX_NOTE_CHUNKS):
        batch = await asyncio.gather(*(
            router.write_unit(topic, source, part, plan, position=position, index=index,
                              total=len(units), standalone=True)
            for index, part in enumerate(units[start:start + MAX_NOTE_CHUNKS], start + 1)
        ), return_exceptions=True)
        for result in batch:
            if isinstance(result, BaseException):
                raise result
            results.append(result)
    notes = merge_structured_notes(results)
    section = notes.sections[0]
    for following in notes.sections[1:]:
        section = _combine_sections(section, following)
    return section


async def _structure_piece(
    session: aiohttp.ClientSession,
    settings: Settings,
    source: SemanticSource,
    unit: SemanticUnit,
    *,
    system_prompt: str,
    mode: str,
    semaphore: asyncio.Semaphore,
    render: Callable[[SemanticUnit], str],
    recovery_events: list[SemanticRecovery],
    overlap_chars: int = 0,
    depth: int = 0,
    writer: SectionWriter | None = None,
    standalone: bool = False,
) -> StructuredNotes:
    """Generate one unit; overflow replaces just its exact owned interval.

    A truncated response cannot prove which claims or sections finished. Never
    stitch JSON fragments: request smaller independent source sections and
    validate every response through the same StructuredNotes loader.
    """
    key = _section_key(unit)
    checkpoint = writer.checkpoint if writer is not None else None
    if checkpoint is not None and key in checkpoint.completed:
        checkpoint.record_event(
            stage="section_generation", event="checkpoint_reuse", status="reused",
            unit_id=unit.unit_id, topic_ids=unit.covered_topic_ids,
            source_range=(unit.source_range.start_offset, unit.source_range.end_offset),
            source_block_ids=unit.source_range.block_ids,
        )
        return _section_provenance(
            checkpoint.completed[key], source, unit,
            plan=writer._binding[1] if writer is not None and writer._binding is not None else None,
        )
    reason = checkpoint.split_reasons.get(key) if checkpoint is not None else None
    if reason is None:
        request_id = ""

        def record_failed_response(exc: Exception) -> None:
            if checkpoint is not None and request_id:
                checkpoint.record_event(
                    stage="model_response", event="generation_response", status="failed",
                    unit_id=unit.unit_id, request_id=request_id, topic_ids=unit.covered_topic_ids,
                    source_range=(unit.source_range.start_offset, unit.source_range.end_offset),
                    source_block_ids=unit.source_range.block_ids, reason=type(exc).__name__,
                )

        try:
            validated_notes: StructuredNotes | None = None

            def validate_booklet_payload(candidate: dict) -> None:
                nonlocal validated_notes
                validated_notes = _load_json_payload(candidate, mode=mode)

            async with semaphore:
                message = render(unit)
                request_budget = build_chunk_budget(
                    settings, system=system_prompt, user_metadata="",
                    schema=_response_schema(settings), task="BOOKLET_GENERATION",
                )
                if not request_budget.fits_user_message(message):
                    raise LLMContextOverflowError(
                        "rendered booklet request exceeds the shared provider input budget"
                    )
                request_id = f"generation:{unit.unit_id}:{len(checkpoint.lineage_events) + 1}" if checkpoint is not None else ""
                if checkpoint is not None:
                    checkpoint.record_event(
                        stage="chunks", event="generation_chunk", status="ready",
                        unit_id=unit.unit_id, topic_ids=unit.covered_topic_ids,
                        source_range=(unit.source_range.start_offset, unit.source_range.end_offset),
                        source_block_ids=unit.source_range.block_ids,
                    )
                    checkpoint.record_event(
                        stage="model_request", event="generation_request", status="started",
                        unit_id=unit.unit_id, request_id=request_id, topic_ids=unit.covered_topic_ids,
                        source_range=(unit.source_range.start_offset, unit.source_range.end_offset),
                        source_block_ids=unit.source_range.block_ids,
                    )
                record_call("BOOKLET_GENERATION", system=system_prompt, user=message,
                            chars_per_token=settings.llm_token_estimation_chars_per_token)
                payload = await complete_json(
                    session, settings, system=system_prompt, user=message,
                    schema=_response_schema(settings), task="BOOKLET_GENERATION", adaptive_capacity=True,
                    validate_payload=validate_booklet_payload,
                )
            notes = validated_notes if validated_notes is not None else _load_json_payload(payload, mode=mode)
            if standalone and settings.note_strict_grounding:
                notes, report = gate_notes(notes, source.body(unit), strict=True, mode=mode)
                if (issue := safety_failure(report)) or not notes.sections:
                    raise NoteQualityError("بخش مستقل شاهد کافی ندارد.", reason=issue or "invalid_structure")
            elif standalone and not settings.note_strict_grounding:
                # Direct mode retains lexical enrichment, but cannot establish
                # unsupported measurements or high-risk clinical instructions.
                audit = audit_notes(source.body(unit), notes)
                clinical = classify_claim_risk(notes.to_json()) == "high"
                if any(signal.kind == "number" and (signal.unit or clinical) for signal in audit.fabricated):
                    raise NoteQualityError("اندازه‌گیری بدون شاهد در بخش.", reason="unsupported_facts")
                if (clinical and any(
                        claim.risk == "high" for claim in prose_claim_evidence(source.body(unit), notes))):
                    raise NoteQualityError("دستور بالینی بدون شاهد در بخش.", reason="unsupported_claims")
            provenanced_notes = _section_provenance(
                notes, source, unit,
                plan=writer._binding[1] if writer is not None and writer._binding is not None else None,
            )
            if checkpoint is not None:
                section_ids = tuple(section.section_id for section in provenanced_notes.sections)
                checkpoint.record_event(
                    stage="model_response", event="generation_response", status="validated",
                    unit_id=unit.unit_id, request_id=request_id, topic_ids=unit.covered_topic_ids,
                    source_range=(unit.source_range.start_offset, unit.source_range.end_offset),
                    source_block_ids=unit.source_range.block_ids, section_ids=section_ids,
                )
                checkpoint.record_event(
                    stage="generated_sections", event="section_generated", status="generated",
                    unit_id=unit.unit_id, request_id=request_id, topic_ids=unit.covered_topic_ids,
                    source_range=(unit.source_range.start_offset, unit.source_range.end_offset),
                    source_block_ids=unit.source_range.block_ids, section_ids=section_ids,
                )
                checkpoint.completed[key] = notes
                assert writer is not None
                await writer.save_checkpoint()
            return provenanced_notes
        except (LLMContextOverflowError, LLMOutputBudgetError) as exc:
            record_failed_response(exc)
            tentative = source.bisect(unit, overlap_chars=overlap_chars) if depth < MAX_CONTEXT_SPLITS else ()
            can_split = bool(tentative) and all(
                is_usable_transcript(instructional_source_text(source.body(child)))
                for child in tentative
            )
            if not can_split:
                if checkpoint is not None:
                    checkpoint.record_event(
                        stage="section_generation", event="generation_failed", status="failed",
                        unit_id=unit.unit_id, topic_ids=unit.covered_topic_ids,
                        source_range=(unit.source_range.start_offset, unit.source_range.end_offset),
                        source_block_ids=unit.source_range.block_ids, reason=type(exc).__name__,
                    )
                if writer is not None:
                    if checkpoint is not None:
                        await writer.save_checkpoint()
                    return writer.failure(source, unit, exc)
                raise
            reason = "context_overflow" if isinstance(exc, LLMContextOverflowError) else "output_truncation"
            if checkpoint is not None:
                checkpoint.record_event(
                    stage="section_generation", event="generation_split", status="retried",
                    unit_id=unit.unit_id, topic_ids=unit.covered_topic_ids,
                    source_range=(unit.source_range.start_offset, unit.source_range.end_offset),
                    source_block_ids=unit.source_range.block_ids, reason=reason,
                )
                checkpoint.split_reasons[key] = reason
                assert writer is not None
                await writer.save_checkpoint()
        except (LLMError, StructuringError) as exc:
            record_failed_response(exc)
            if checkpoint is not None:
                checkpoint.record_event(
                    stage="section_generation", event="generation_failed", status="failed",
                    unit_id=unit.unit_id, topic_ids=unit.covered_topic_ids,
                    source_range=(unit.source_range.start_offset, unit.source_range.end_offset),
                    source_block_ids=unit.source_range.block_ids, reason=type(exc).__name__,
                )
            if writer is not None:
                if checkpoint is not None:
                    await writer.save_checkpoint()
                return writer.failure(source, unit, exc)
            raise
    children = source.bisect(unit, overlap_chars=overlap_chars)
    if writer is not None and writer._binding is not None:
        children = tuple(writer.rebind_split_unit(child, writer._binding[1]) for child in children)
    if not children or depth >= MAX_CONTEXT_SPLITS:
        raise StructuringError("بازهٔ نامعتبر در بازیابی بخش.")
    event = SemanticRecovery(unit.topic_id, reason, unit.source_range, tuple(child.source_range for child in children))
    recovery_events.append(event)
    logger.info("section writer split reason=%s topic=%s range=%d:%d depth=%d", reason, unit.topic_id,
                unit.source_range.start_offset, unit.source_range.end_offset, depth + 1)
    outcomes = await asyncio.gather(*(_structure_piece(
        session, settings, source, child, system_prompt=system_prompt, mode=mode, semaphore=semaphore,
        render=render, recovery_events=recovery_events, overlap_chars=overlap_chars, depth=depth + 1, writer=writer, standalone=standalone,
    ) for child in children), return_exceptions=True)
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
    parts = [item for item in outcomes if isinstance(item, StructuredNotes)]
    return replace(merge_structured_notes(parts), input_ranges=tuple(span for part in parts for span in part.input_ranges),
                   quality_state=QUALITY_RECOVERED if any(part.quality_state == QUALITY_RECOVERED for part in parts)
                   else parts[0].quality_state)


def _merged_chars(notes: StructuredNotes) -> int:
    """Serialized size of the merged booklet, the compile budget's unit."""
    return len(json.dumps(compact_notes_payload(notes), ensure_ascii=False))


def compile_skip_reason(
    notes: StructuredNotes,
    settings: Settings,
    *,
    mode: str,
    presentation: bool,
) -> str | None:
    """Why the editorial pass will not run, or ``None`` when it will.

    One predicate for two callers that must never disagree: ``synthesize_booklet``
    decides whether to send the request, and the progressive-booklet callback
    decides whether a *draft* is worth delivering. When the compile is skipped
    the pass returns the merge unchanged, so a draft would be byte-identical to
    the booklet the user is about to receive — a second file that says nothing
    new.
    """
    if not settings.note_compile:
        return "disabled"
    if _merged_chars(notes) < COMPILE_MIN_NOTES_CHARS:
        return "small"
    if effective_compile_max_chars(settings, mode=mode, presentation=presentation) <= 0:
        return "no-budget"
    return None


def compile_will_run(
    notes: StructuredNotes,
    settings: Settings,
    *,
    mode: str,
    presentation: bool,
) -> bool:
    """Whether the booklet is eligible for the optional editorial pass."""
    return compile_skip_reason(notes, settings, mode=mode, presentation=presentation) is None


#: Deterministic verification codes that the bounded editorial pass can act
#: on (coverage omissions and structural/edit defects). Unsupported claims and
#: measurement mismatches belong to the separate targeted repair pass.
_COMPILE_EDIT_CODES = frozenset({
    "missing_number", "missing_date", "missing_term", "missing_topic", "missing_dimension",
    "duplicate_content", "duplicate_section", "duplicate_identifier", "identifier_conflict",
    "topic_order", "empty_section", "empty_heading", "missing_title", "missing_final_review",
})


def booklet_needs_compile(notes: StructuredNotes, plan: ContentPlan) -> bool:
    """Cheap deterministic signals that the editorial pass can act on.

    The compile stage only edits existing references, duplicates, titles and
    order. When the deterministic merge shows none of those signals, sending
    the whole booklet to a model buys no coverage and no factual content.
    """
    if notes.merge_conflicts:
        return True
    if not notes.title.strip() or normalize_for_compare(notes.title) in _GENERIC_BOOKLET_TITLES:
        return True
    seen: set[tuple] = set()
    for section in notes.sections:
        for field in ("paragraphs", "bullets"):
            values = getattr(section, field)
            if len(set(values)) != len(values):
                return True
        if section.has_content:
            key = (section.topic_id, section.source_block_ids, section.heading,
                   section.paragraphs, section.bullets, section.key_points)
            if key in seen:
                return True
            seen.add(key)
    positions: dict[str, int] = {}
    for index, section in enumerate(notes.sections):
        if section.topic_id and section.topic_id not in positions:
            positions[section.topic_id] = index
    for topic in plan.topics:
        position = positions.get(topic.id)
        if position is None:
            continue
        for dependency in (*topic.depends_on, topic.parent_id):
            if dependency in positions and positions[dependency] > position:
                return True
    return False


async def synthesize_booklet(
    sections: StructuredNotes | Sequence[NoteSection], plan: ContentPlan,
    document: NormalizedDocument, router: SectionWriter,
) -> StructuredNotes:
    """Apply opt-in editorial edits to a deterministic booklet, not a rewrite."""
    from .booklet.synthesis import synthesize_booklet as edit_booklet

    return await edit_booklet(sections, plan, document, router)


#: Called with the deterministic merge before the editorial compile runs, so
#: the caller can deliver it while the compile is still in flight.
MergedCallback = Callable[["StructuredNotes"], Awaitable[None]]

#: Called with ``"validating"`` and ``"compiling"`` when the pipeline enters the
#: evidence gate and the editorial pass. It lets the job layer report a real
#: stage instead of one opaque "generating notes" window; a failure inside the
#: callback is logged and never fails the booklet.
StageCallback = Callable[[str], Awaitable[None]]

#: Called with ``"missing_numbers"`` or ``"missing_terms"`` when a booklet is
#: accepted but still omits source facts, so the job reports a partial result
#: instead of claiming a complete, verified booklet.
IncompleteCallback = Callable[[str], Awaitable[None]]


async def _structure_booklet(
    normalized: NormalizedDocument,
    settings: Settings,
    session: aiohttp.ClientSession,
    *,
    mode: str = "full",
    presentation: bool = False,
    on_merged: MergedCallback | None = None,
    source_locators: bool = False,
    on_stage: StageCallback | None = None,
    section_checkpoint: SectionCheckpoint | None = None,
    on_section_checkpoint: CheckpointCallback | None = None,
) -> StructuredNotes:
    """Map-reduce a prepared LLM document into one structured booklet.

    * the normalized plan owns topic/page/slide boundaries; only oversized
      topics are subdivided to fit the configured route budgets;
    * one map request per fitted unit (bounded concurrency), followed by the
      existing deterministic merge and optional editorial pass;
    * typed context/output exhaustion replaces only the affected range after
      provider failover, with bounded source-preserving recovery;
    * failed coverage recovers locally or fails the booklet instead of
      delivering only the successful subset;
    * a failed compile falls back to the deterministic merge;
    * ``on_merged`` receives that merge before the compile starts, which is what
      lets the caller deliver a booklet while the editorial pass still runs.
    """
    document = normalized.text
    if not document:
        raise StructuringError("متن ورودی خالی بود.")
    resolved_mode = resolve_note_mode(mode)
    async def notify(stage: str) -> None:
        """Report a pipeline stage without ever failing the booklet."""
        if on_stage is None:
            return
        try:
            await on_stage(stage)
        except Exception:  # noqa: BLE001 - reporting is never a note failure
            logger.warning("note stage callback failed stage=%s", stage, exc_info=True)

    # One static prompt for every source kind: the source kind and the source
    # locators are carried by the user message, never by this string. A prompt
    # that changed with the source kind could not be prefix-cached, and a job
    # that mixes audio and slides would pay for two different prefixes.
    base_system = section_writer_system_prompt()
    source_header = PRESENTATION_PROMPT.rstrip("\n") if presentation else ""
    source = SemanticSource(normalized)
    plan = section_checkpoint.plan if section_checkpoint is not None else None
    if plan is None:
        from .booklet.planning import build_content_plan

        plan = await build_content_plan(normalized, settings, session)
    else:
        # Resume data is a trust boundary: reject stale, conflicting or
        # source-mismatched plans before any provider generation starts.
        plan.validate(normalized)
    if section_checkpoint is not None:
        section_checkpoint.plan = plan
    schema = _response_schema(settings)

    def fit_plan(active_plan: ContentPlan) -> list[SemanticUnit]:
        topics = build_semantic_topics(normalized, active_plan)
        budget = build_chunk_budget(
            settings, system=base_system, user_metadata="", schema=schema,
            task="BOOKLET_GENERATION",
        )
        if budget.input_tokens <= 0 or budget.chunk_char_ceiling <= 0:
            raise StructuringError(
                "پنجرهٔ زمینهٔ مدل پس از کسر دستور، قالب، سقف پاسخ و حاشیهٔ ایمنی، فضایی برای متن ورودی ندارد."
            )
        max_chars = budget.chunk_char_ceiling
        pack_target = budget.pack_target_chars
        logger.info("booklet chunk budget %s", budget.diagnostics())

        def topics_for_range(start: int, end: int) -> tuple[PlannedTopic, ...]:
            return tuple(topic for topic in active_plan.topics if any(
                span.start_offset < end and start < span.end_offset
                for span in topic.source_ranges
            ))

        def rendered_requests(text: str, topic_rows: Sequence[PlannedTopic]) -> tuple[str, ...]:
            if not topic_rows:
                return ()
            part_topic = topic_rows[0]
            position = active_plan.topics.index(part_topic) + 1
            packed = topic_rows if len(topic_rows) > 1 else ()
            metadata = _section_prompt_metadata(
                part_topic, active_plan, position, strict=settings.note_strict_grounding,
                packed_topics=packed, source_body=text,
            )
            covered_titles = tuple(topic.title for topic in topic_rows) if len(topic_rows) > 1 else ()
            max_index = max(1, len(normalized.text))
            multiple = build_chunk_message(
                text, index=max_index, total=max_index, topic=part_topic.title,
                topics=covered_titles, context_block=metadata, header=source_header,
            )
            single = build_chunk_message(
                text, index=1, total=1, topics=covered_titles,
                header=(source_header or SINGLE_CHUNK_HEADER) + "\\n" + metadata,
            )
            # The final number of chunks is not known until every range is fit.
            # Validate both framing forms; the multi-part form reserves the
            # largest possible index/total based on this source's character count.
            return multiple, single

        def fits_request(text: str, topic_rows: Sequence[PlannedTopic], char_limit: int) -> bool:
            return len(text) <= char_limit and all(
                budget.fits_user_message(message) for message in rendered_requests(text, topic_rows)
            )

        def fits_unit(unit: SemanticUnit, text: str) -> bool:
            rows = topics_for_range(unit.source_range.start_offset, unit.source_range.end_offset)
            return fits_request(text, rows, max_chars)

        fitted = source.fit(
            topics, lambda text: len(text) <= max_chars, fits_unit=fits_unit,
            max_probe_chars=max_chars,
        )
        chapter_map = chapter_map_for_plan(active_plan)

        def fits_packed(group: Sequence[SemanticUnit], text: str) -> bool:
            start = group[0].source_range.start_offset
            end = group[-1].source_range.end_offset
            return fits_request(text, topics_for_range(start, end), pack_target)

        # Keep the fine-grained educational structure in the plan while
        # combining consecutive topics into provider-sized requests. The
        # writer is told every topic it owns and emits one section per topic.
        units = (
            pack_semantic_units(
                source,
                fitted,
                target_chars=pack_target,
                fits_group=fits_packed,
                chapter_by_topic=chapter_map,
            )
            if pack_target > 0 and len(fitted) > 1
            else fitted
        )
        telemetry = current_telemetry()
        if telemetry is not None:
            telemetry.record_units(len(topics), len(units))
        return units

    units = await asyncio.to_thread(fit_plan, plan)
    if not units:
        raise StructuringError("متن ورودی خالی بود.")
    if 1 < len(units) and (section_checkpoint is None or not section_checkpoint.fingerprint):
        from .booklet.planning import maybe_refine_plan

        refined = await maybe_refine_plan(plan, normalized, settings, session)
        if refined is not plan:
            plan = refined
            units = await asyncio.to_thread(fit_plan, plan)
    input_ranges = tuple(unit.source_range for unit in units)
    semaphore = _note_semaphore(settings, len(units))
    writer = SectionWriter(settings, session, mode=resolved_mode, semaphore=semaphore, checkpoint=section_checkpoint,
                           on_checkpoint=on_section_checkpoint)
    await asyncio.to_thread(writer.bind, normalized, plan, units)
    by_topic = {topic.id: (position, topic) for position, topic in enumerate(plan.topics, 1)}

    def sorted_failures() -> tuple[FailedSection, ...]:
        return tuple(sorted(writer.failures, key=lambda failure: failure.source_range.start_offset))

    def with_provenance(notes: StructuredNotes) -> StructuredNotes:
        # Input ranges are an exact partition, not merely a count of calls.
        # Reject gaps, overlaps, reordering and forged block identities before
        # an apparently complete artifact can reach verification or rendering.
        cursor = 0
        for span in input_ranges:
            if (span.start_offset != cursor or span.end_offset <= cursor or span.end_offset > len(source.text)
                    or source.span(span.start_offset, span.end_offset).block_ids != span.block_ids):
                raise StructuringError("پوشش محدوده‌های متن منبع معتبر نیست؛ جزوه تحویل داده نشد.")
            cursor = span.end_offset
        if cursor != len(source.text):
            raise StructuringError("همهٔ محدوده‌های متن منبع پردازش نشد؛ جزوه تحویل داده نشد.")
        return replace(notes, input_ranges=input_ranges, failed_sections=sorted_failures(), semantic_recoveries=tuple(sorted(
            writer.recoveries, key=lambda event: (event.original.start_offset, -event.original.end_offset, event.reason),
        )))

    async def write(index: int, unit: SemanticUnit) -> StructuredNotes:
        position, topic = by_topic[unit.topic_id]
        try:
            result = await writer.write_unit(topic, source, unit, plan, position=position, index=index,
                                             total=len(units), header=source_header)
            logger.info("section writer topic=%s outcome=%s", unit.topic_id, result.quality_state)
            return result
        except SectionGenerationError:
            raise
        except Exception as exc:
            if not is_recoverable_provider_failure(exc):
                # Unknown bugs and cancellation must not be disguised as a
                # source-only success. Successful siblings remain in the
                # checkpoint for diagnosis/resume.
                raise
            logger.warning("section writer provider failure topic=%s type=%s", unit.topic_id, type(exc).__name__)
            return writer.failure(source, unit, exc)

    from .booklet.verification import verify_and_repair

    async def finish_and_synthesize(
        draft: StructuredNotes, *, allow_repair: bool = True
    ) -> StructuredNotes:
        await notify("validating")

        async def edit(baseline: StructuredNotes) -> StructuredNotes:
            if on_merged is not None:
                try:
                    await on_merged(with_provenance(baseline))
                except Exception:  # noqa: BLE001 - delivery is never a note failure
                    logger.warning("progressive booklet delivery failed", exc_info=True)
            await notify("compiling")
            return await synthesize_booklet(with_provenance(baseline), plan, normalized, writer)

        has_healthy = len(writer.failures) < len(units)

        async def needs_editorial_pass() -> bool:
            """Only ask for an editorial pass when a deterministic signal exists."""
            if booklet_needs_compile(draft, plan):
                return True
            # A full but still provider-free scan catches omitted planned facts
            # that the compile can restore from its quoted source items.
            from .booklet.verification import verify_booklet

            report = await asyncio.to_thread(
                verify_booklet, draft, normalized, plan, strict=settings.note_strict_grounding,
            )
            return any(issue.code in _COMPILE_EDIT_CODES for issue in report.issues)

        # Keep the deterministic merge as the baseline unless the compile is
        # enabled *and* a cheap deterministic signal says an edit can help.
        compile_enabled = compile_will_run(draft, settings, mode=resolved_mode, presentation=presentation)
        can_edit = (allow_repair and not writer.failures and draft.quality_state != QUALITY_RECOVERED
                    and any(section.section_id for section in draft.sections)
                    and compile_enabled and await needs_editorial_pass())
        verified = await verify_and_repair(with_provenance(draft), normalized, plan, writer,
                                           allow_repair=allow_repair and has_healthy,
                                           before_verify=edit if can_edit else None)
        return with_provenance(verified)

    if len(units) == 1:
        single = merge_structured_notes([await write(1, units[0])])
        input_ranges = single.input_ranges
        return await finish_and_synthesize(single)

    # Bound scheduled tasks without imposing a cap on the number of source
    # units. Each batch is gathered in source order and failed units do not
    # cancel their siblings; completed leaves remain available in the checkpoint.
    outcomes: list[StructuredNotes | BaseException] = []
    for start in range(0, len(units), MAX_NOTE_CHUNKS):
        batch = await asyncio.gather(*(
            write(index, unit) for index, unit in enumerate(units[start:start + MAX_NOTE_CHUNKS], start + 1)
        ), return_exceptions=True)
        outcomes.extend(batch)
    for outcome in outcomes:
        if isinstance(outcome, asyncio.CancelledError):
            raise outcome
        if isinstance(outcome, BaseException) and not isinstance(outcome, SectionGenerationError):
            raise outcome
    if any(isinstance(outcome, SectionGenerationError) for outcome in outcomes):
        raise SectionGenerationError(sorted_failures(), writer.checkpoint)
    pieces = [outcome for outcome in outcomes if isinstance(outcome, StructuredNotes)]
    input_ranges = tuple(span for piece in pieces for span in piece.input_ranges)
    merged = merge_structured_notes(pieces)
    return await finish_and_synthesize(merged)


async def structure_document(
    document: str | NormalizedDocument,
    settings: Settings,
    session: aiohttp.ClientSession,
    *,
    mode: str = "full",
    presentation: bool = False,
    on_merged: MergedCallback | None = None,
    source_locators: bool = False,
    on_stage: StageCallback | None = None,
    on_incomplete: IncompleteCallback | None = None,
    section_checkpoint: SectionCheckpoint | None = None,
    on_section_checkpoint: CheckpointCallback | None = None,
) -> StructuredNotes:
    """Produce a booklet, then report whether it is complete.

    The retained artifact carries its verification report. A safe but
    incomplete or recovered booklet can be delivered; callers receive a short
    ``on_incomplete`` reason without any source text in either grounding mode.
    """
    normalized = document if isinstance(document, NormalizedDocument) else (
        normalize_presentation_document(document) if presentation
        else NormalizedDocument.from_source_text(document, source_type="txt")
    )
    telemetry = current_telemetry()
    own_scope = telemetry is None
    if telemetry is None:
        telemetry = BookletTelemetry(job_id=current_job_id())
    token = enter_scope(telemetry) if own_scope else None
    notes: StructuredNotes | None = None
    try:
        telemetry.record_source(normalized.text,
                                chars_per_token=settings.llm_token_estimation_chars_per_token)
        notes = await _structure_booklet(
            normalized, settings, session,
            mode=mode, presentation=presentation, on_merged=on_merged,
            source_locators=source_locators, on_stage=on_stage, section_checkpoint=section_checkpoint,
            on_section_checkpoint=on_section_checkpoint,
        )
        notes = ensure_structured_booklet(notes, normalized.text)
        telemetry.record_result(notes)
        if not structurally_valid_booklet(notes):
            raise StructuringError("جزوهٔ تولیدشده ساختار لازم برای رندر نداشت.")
        report = notes.verification_report
        if on_incomplete is None:
            return notes
        codes = {issue.code for issue in report.issues} if report is not None else set()
        if notes.quality_state == QUALITY_RECOVERED:
            reason = "source_recovery"
        elif report is None or report.passed:
            return notes
        elif codes & {"missing_number", "missing_date"}:
            reason = "missing_numbers"
        elif "missing_term" in codes:
            reason = "missing_terms"
        elif "missing_topic" in codes:
            reason = "missing_topic"
        else:
            reason = "verification_incomplete"
        telemetry.note("incomplete", reason)
        logger.warning("note delivered incomplete reason=%s issue_count=%d", reason,
                       len(report.issues) if report is not None else 0)
        try:
            await on_incomplete(reason)
        except Exception:  # noqa: BLE001 - reporting is never a note failure
            logger.warning("note incomplete callback failed reason=%s", reason, exc_info=True)
        return notes
    except Exception as exc:
        telemetry.fail(f"{type(exc).__name__}:{getattr(exc, 'reason', '') or ''}")
        raise
    finally:
        telemetry.record_result(notes)
        if own_scope:
            telemetry.log_summary()
            exit_scope(token)


_SLIDE_NUMBER_CHARS = "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩"
_SLIDE_NUMBER_ASCII = "01234567890123456789"
_SLIDE_NUMBER_TRANSLATION = str.maketrans(_SLIDE_NUMBER_CHARS, _SLIDE_NUMBER_ASCII)
_SLIDE_OUTLINE_RE = re.compile(
    r"(?m)^###\s+(?:ادامهٔ\s+)?اسلاید\s+([0-9۰-۹٠-٩]+)(?:\s*[—–-]\s*(.*))?\s*$"
)
_SLIDE_NARRATION_RE = re.compile(
    r"(?m)^###\s+گفتار مرتبط با اسلاید\s+([0-9۰-۹٠-٩]+)\s*$"
)
_UNASSIGNED_NARRATION_RE = re.compile(
    r"(?m)^###\s+(?:ادامهٔ\s+)?گفتار بدون نگاشت مطمئن به اسلاید.*$"
)
_UNALIGNED_SECTION_RE = re.compile(
    r"(?m)^##\s+متن پیاده‌سازی‌شدهٔ صدای ارائه[^\n]*$"
)
_PRESENTATION_BLOCK_RE = re.compile(
    r"(?m)^(?:"
    r"##\s+متن پیاده‌سازی‌شدهٔ صدای ارائه[^\n]*(?:\n+\s*###\s+(?:ادامهٔ\s+)?گفتار بدون نگاشت مطمئن به اسلاید)?"
    r"|###\s+(?:(?:ادامهٔ\s+)?اسلاید\s+[0-9۰-۹٠-٩]+|(?:ادامهٔ\s+)?گفتار بدون نگاشت مطمئن به اسلاید)"
    r")"
)


def _number_from_heading(value: str) -> int:
    return int(value.translate(_SLIDE_NUMBER_TRANSLATION))


def _slide_blocks(text: str) -> tuple[dict[int, tuple[str, str]], list[int], str]:
    matches = list(_SLIDE_OUTLINE_RE.finditer(text))
    blocks: dict[int, tuple[str, str]] = {}
    order: list[int] = []
    for index, match in enumerate(matches):
        number = _number_from_heading(match.group(1))
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        title = (match.group(2) or "").strip()
        body = text[match.end():end].strip()
        if number in blocks:
            prior_title, prior_body = blocks[number]
            extra_title = title if prior_title and title != prior_title else ""
            title = prior_title or title
            body = "\n\n".join(part for part in (prior_body, extra_title, body) if part)
        else:
            order.append(number)
        blocks[number] = (title, body)
    return blocks, order, text[:matches[0].start()].strip() if matches else text.strip()


def _slide_narration_blocks(text: str) -> tuple[dict[int, str], str, bool]:
    matches = sorted(
        [*(_SLIDE_NARRATION_RE.finditer(text)), *(_UNASSIGNED_NARRATION_RE.finditer(text))],
        key=lambda match: match.start(),
    )
    if not matches:
        return {}, "", False
    assigned: dict[int, str] = {}
    preamble = text[:matches[0].start()].strip()
    unassigned: list[str] = [preamble] if preamble else []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[match.end():end].strip()
        if match.re is _SLIDE_NARRATION_RE:
            number = _number_from_heading(match.group(1))
            previous = assigned.get(number, "")
            assigned[number] = "\n\n".join(part for part in (previous, body) if part)
        else:
            if body:
                unassigned.append(body)
    return assigned, "\n\n".join(unassigned), bool(assigned)


def build_presentation_document(outline: str, transcript: str) -> str:
    """Build presentation input grouped by slide when narration timings allow it.

    Marked, timestamp-aligned narration is joined to its slide text. Plain or
    unaligned provider output stays in a clearly separate section; it is never
    heuristically assigned to a slide.
    """
    outline, transcript = normalize_source_text(outline), normalize_source_text(transcript)
    slide_blocks, slide_order, outline_preamble = _slide_blocks(outline)
    narration, unassigned, has_markers = _slide_narration_blocks(transcript)
    if has_markers:
        sections: list[str] = []
        if outline_preamble:
            sections.append("## متن اسلایدها\n\n" + outline_preamble)
        sections.append("## متن اسلایدها و گفتار ارائه به تفکیک اسلاید")
        order = list(dict.fromkeys([*slide_order, *sorted(narration)]))
        for number in order:
            title, slide_body = slide_blocks.get(number, ("", ""))
            header = f"### اسلاید {to_persian_digits(number)}"
            if title:
                header += f" — {title}"
            block = [header]
            if slide_body:
                block.append("متن اسلاید و یادداشت‌ها:\n\n" + slide_body)
            if narration.get(number):
                block.append("گفتار مرتبط با این اسلاید:\n\n" + narration[number])
            sections.append("\n\n".join(block))
        if unassigned:
            sections.append(
                "## متن پیاده‌سازی‌شدهٔ صدای ارائه (بدون نگاشت زمانی مطمئن)"
            )
            sections.append(
                "### گفتار بدون نگاشت مطمئن به اسلاید\n\n" + unassigned
            )
        return "\n\n".join(sections)

    sections = []
    if outline.strip():
        sections.append("## متن اسلایدها\n\n" + outline.strip())
    if transcript.strip():
        sections.append("## متن پیاده‌سازی‌شدهٔ صدای ارائه\n\n" + transcript.strip())
    return "\n\n".join(sections)


def _continuation_prefix_for_block(block: str, max_chars: int) -> str:
    """Build a bounded continuation heading for an oversized presentation block."""
    slide_match = _SLIDE_OUTLINE_RE.search(block)
    if slide_match is not None:
        number = to_persian_digits(_number_from_heading(slide_match.group(1)))
        title = (slide_match.group(2) or "").strip()
        short_prefix = f"### ادامهٔ اسلاید {number}\n\n"
        if title:
            with_title = f"### ادامهٔ اسلاید {number} — {title}\n\n"
            if len(with_title) <= max_chars // 3:
                return with_title
        return short_prefix if len(short_prefix) <= max_chars // 2 else ""
    if _UNASSIGNED_NARRATION_RE.search(block) or _UNALIGNED_SECTION_RE.search(block):
        unassigned_prefix = "### ادامهٔ گفتار بدون نگاشت مطمئن به اسلاید\n\n"
        return unassigned_prefix if len(unassigned_prefix) <= max_chars // 2 else ""
    return ""


def _presentation_pieces(text: str, max_chars: int) -> list[tuple[str, str]]:
    """Pack slide blocks as (prompt text, source body) pairs."""
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    text = text.strip()
    if not text:
        return []
    headings = list(_PRESENTATION_BLOCK_RE.finditer(text))
    if not headings:
        return [(piece, piece) for piece in split_transcript(text, max_chars)]

    preamble = text[:headings[0].start()].strip()
    blocks = [
        text[match.start():(headings[index + 1].start() if index + 1 < len(headings) else len(text))].strip()
        for index, match in enumerate(headings)
    ]
    chunks: list[tuple[str, str]] = []
    if preamble:
        if blocks and len(preamble) + 2 < max_chars:
            blocks[0] = f"{preamble}\n\n{blocks[0]}"
        else:
            chunks.extend((part, part) for part in split_transcript(preamble, max_chars))
    current = ""

    def flush() -> None:
        nonlocal current
        if current.strip():
            chunks.append((current.strip(), current.strip()))
        current = ""

    for block in blocks:
        candidate = "\n\n".join(part for part in (current, block) if part)
        if len(candidate) <= max_chars:
            current = candidate
            continue
        if current:
            flush()
        if len(block) <= max_chars:
            current = block
            continue

        prefix = _continuation_prefix_for_block(block, max_chars)
        piece_budget = max(1, max_chars - len(prefix))
        pieces = split_transcript(block, piece_budget) if prefix else split_transcript(block, max_chars)
        for index, piece in enumerate(pieces):
            if index and prefix:
                if len(prefix) + len(piece) <= max_chars:
                    chunks.append((prefix + piece, piece))
                else:
                    for continuation in split_transcript(piece, piece_budget):
                        chunks.append((prefix + continuation, continuation))
            else:
                chunks.append((piece, piece))
    flush()
    return chunks


def split_presentation_document(text: str, max_chars: int) -> list[str]:
    """Pack slide blocks; continuation headings are prompt-only annotations."""
    return [text for text, _body in _presentation_pieces(text, max_chars)]


def normalize_presentation_document(text: str) -> NormalizedDocument:
    headings = list(_PRESENTATION_BLOCK_RE.finditer(text))
    starts = sorted({0, *(match.start() for match in headings), len(text)})
    blocks = []
    for start, end in zip(starts, starts[1:], strict=False):
        body = text[start:end]
        marker = _SLIDE_OUTLINE_RE.match(body)
        number = _number_from_heading(marker.group(1)) if marker is not None else None
        blocks.append(SourceBlock(
            "", "slide" if number is not None else "paragraph", body, start, end,
            slide_number=number,
        ))
    return NormalizedDocument.from_blocks(blocks, source_type="pptx")


async def structure_transcript(
    text: str | NormalizedDocument,
    settings: Settings,
    session: aiohttp.ClientSession,
    *,
    mode: str = "full",
    on_merged: MergedCallback | None = None,
    on_stage: StageCallback | None = None,
    on_incomplete: IncompleteCallback | None = None,
    section_checkpoint: SectionCheckpoint | None = None,
    on_section_checkpoint: CheckpointCallback | None = None,
) -> StructuredNotes:
    """Transcript text (the cleaned LLM document) → structured notes."""
    return await structure_document(
        (text if isinstance(text, NormalizedDocument)
         else NormalizedDocument.from_source_text(text, source_type="audio", kind="transcript")),
        settings, session, mode=mode, presentation=False,
        on_merged=on_merged, on_stage=on_stage, on_incomplete=on_incomplete,
        section_checkpoint=section_checkpoint, on_section_checkpoint=on_section_checkpoint,
    )


async def structure_presentation(
    outline: str,
    transcript: str,
    settings: Settings,
    session: aiohttp.ClientSession,
    *,
    mode: str = "full",
    document: str | None = None,
    on_merged: MergedCallback | None = None,
    on_stage: StageCallback | None = None,
    on_incomplete: IncompleteCallback | None = None,
    section_checkpoint: SectionCheckpoint | None = None,
    on_section_checkpoint: CheckpointCallback | None = None,
) -> StructuredNotes:
    """Slide outline + narration transcript → structured notes."""
    resolved_document = (
        document
        if document is not None
        else build_presentation_document(outline, transcript)
    )
    return await structure_document(
        resolved_document,
        settings,
        session,
        mode=mode,
        presentation=True,
        on_merged=on_merged,
        on_stage=on_stage,
        on_incomplete=on_incomplete, section_checkpoint=section_checkpoint,
        on_section_checkpoint=on_section_checkpoint,
    )
