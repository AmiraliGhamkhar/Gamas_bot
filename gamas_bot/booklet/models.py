"""The booklet data model.

Every artifact the pipeline produces is one of these dataclasses. The model is
the *contract* between the generation stages, the verification stages and the
renderers:

* :class:`StructuredNotes` -- the whole booklet,
* :class:`NoteSection` -- one chapter,
* :class:`NoteTable`, :class:`NoteDefinition`, :class:`PracticalTip`,
  :class:`NoteCallout` -- the typed blocks a section may carry,
* :class:`GlossaryEntry`, :class:`PracticeQuestion` -- the booklet's tail,
* :class:`MergeConflict` -- a literal value variant kept instead of resolved,
* :class:`RepairIssue` -- one minimal, source-grounded repair command.

The model is deliberately *closed*: the deny-list
:data:`FORBIDDEN_BOOKLET_METADATA_FIELDS` keeps transcription metadata
(speaker, timeline, timestamps) out of the educational contract, so both the
permissive parser and the strict provider schema fail closed when a provider
tries to smuggle it in.

The canonical definitions live here; :mod:`gamas_bot.notes` re-exports every
name, so ``from gamas_bot.notes import StructuredNotes`` keeps working.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field as dataclass_field
from typing import TYPE_CHECKING

from ..document_model import SourceRange
from ..textnorm import normalize_for_compare

try:  # pragma: no cover - the fast path is optional
    import orjson as _orjson
except ImportError:  # pragma: no cover - the stdlib path is always available
    _orjson = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from ..booklet_verification import VerificationReport
    from ..semantic_segments import SemanticRecovery

logger = logging.getLogger(__name__)

#: A single section text field is bounded by the model, not by the source:
#: the renderer collapses wider cells anyway.
MAX_TEXT_CHARS = 20000

MAX_TITLE_CHARS = 200

TIP_KINDS = ("کاربردی", "آزمونی", "هشدار")

TABLE_CELL_MAX_CHARS = 4000

MAX_SOURCE_LOCATORS_PER_SECTION = 100

VALID_CALLOUT_KINDS = ("نکته", "هشدار", "یادآوری", "تأکید استاد")

PRACTICE_QUESTION_KINDS = ("مفهومی", "آزمونی", "تشریحی", "محاسباتی")

FORBIDDEN_BOOKLET_METADATA_FIELDS = frozenset(
    {
        "speaker",
        "speakers",
        "speaker_id",
        "speaker_name",
        "speaker_turn",
        "speaker_turns",
        "timeline",
        "timestamp",
        "timestamps",
        "start_time",
        "end_time",
        "start",
        "end",
    }
)

QUALITY_VERIFIED = "VERIFIED"

QUALITY_REPAIRED = "REPAIRED"

QUALITY_DEGRADED = "DEGRADED"

QUALITY_RECOVERED = "RECOVERED"


def _looks_like_backend_report(line: str) -> bool:
    """True for a raw status/token line, false for a teaching sentence.

    A report is short and dense in plumbing (``HTTP 429 rate limit, retry
    after 30s``); a sentence that *explains* the same codes runs longer and
    usually ends with a terminator, so it keeps its numbers.
    """
    stripped = line.strip()
    if not stripped:
        return False
    words = len(stripped.split())
    markers = len(_DIAGNOSTIC_TOKEN.findall(stripped)) + len(_META_PHRASE.findall(stripped))
    if markers < 2:
        return False
    if words <= _REPORT_LINE_MAX_WORDS:
        return True
    return not _SENTENCE_END.search(stripped) and words <= _REPORT_LINE_MAX_WORDS * 2

def _scrub_line(line: str) -> tuple[str, int]:
    """Mask backend plumbing on one line; never delete the line itself.

    A line is content the model wrote. Even when it looks like a diagnostic
    cluster (``429``/``rate limit``/``quota`` in a networking lecture) the words
    are masked in place and the rest of the sentence survives — dropping the
    whole line would remove teaching material from a finished booklet. Status
    codes and token counters are only masked when the line actually looks like a
    raw backend report; a full sentence about HTTP 429 is lesson content.
    """
    hits = 0
    for pattern in (_KEY_PREFIX, _REQUEST_ID, _KEY_ASSIGNMENT, _SELF_REFERENCE,
                    _AI_DISCLAIMER):
        line, count = pattern.subn(_REDACTION, line)
        hits += count
    if _looks_like_backend_report(line):
        for pattern in (_META_PHRASE, _DIAGNOSTIC_TOKEN, _STATUS_PHRASE):
            line, count = pattern.subn(_REDACTION, line)
            hits += count
    return line, hits

def scrub_backend_artifacts(text: str) -> str:
    """Remove backend plumbing a model may have echoed into its answer.

    Conservative by design: bare provider names survive (a networking lecture
    may legitimately mention Cloudflare or NVIDIA); only self-references,
    key/id-shaped tokens, diagnostic clusters and meta phrases are masked. Text
    is masked, never dropped: a line whose content is entirely plumbing becomes
    the redaction marker and is then removed only if nothing else is left.
    """
    if not text:
        return text
    cleaned_lines = []
    for line in str(text).splitlines():
        cleaned, _ = _scrub_line(line)
        if cleaned.strip() and cleaned.strip() != _REDACTION:
            cleaned_lines.append(cleaned)
    cleaned = "\n".join(cleaned_lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip()

_BACKEND_NAMES = (
    "OpenAI", "GPT", "ChatGPT", "Gemini", "Google", "Anthropic", "Claude",
    "Mistral", "Cohere", "Deepgram", "Speechmatics", "Whisper",
    "OpenRouter", "Cloudflare", "NVIDIA", "Hugging Face", "HuggingFace",
)

_BACKEND_NAME_ALT = "|".join(re.escape(name) for name in _BACKEND_NAMES)

_KEY_PREFIX = re.compile(
    r"\b(?:sk|sk-ant|ghp|gho|github_pat|hf|gsk|nvapi|xox[baprs])[_-][A-Za-z0-9_-]{8,}\b"
    r"|\bAIza[A-Za-z0-9_-]{12,}\b"
    r"|\bBearer\s+[A-Za-z0-9._~+/=-]{8,}\b"
)

_REQUEST_ID = re.compile(
    r"\b(?:chatcmpl-[A-Za-z0-9]{6,}|req_[A-Za-z0-9]{6,}|resp_[A-Za-z0-9]{6,}"
    r"|cmpl-[A-Za-z0-9]{6,}|msg_[A-Za-z0-9]{6,})\b"
    r"|\bx-request-id\s*[:=]\s*\S+",
    re.IGNORECASE,
)

_KEY_ASSIGNMENT = re.compile(
    r"\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|authorization)\b\s*[\"']?\s*[:=]\s*[\"']?[^\s\"']{6,}",
    re.IGNORECASE,
)

_SELF_REFERENCE = re.compile(
    r"\b(?:powered|generated|created|provided|developed|served|hosted)\s+by\s+(?:"
    + _BACKEND_NAME_ALT + r")\b[\w\s.-]{0,24}"
    r"|\b(?:" + _BACKEND_NAME_ALT + r")\s+(?:API|api|model|endpoint|service|provider|LLM|engine|servers?)\b"
    r"|(?:ساخته|تولید|ارائه|آماده)\s*شده\s*(?:توسط|با)\s+(?:" + _BACKEND_NAME_ALT + r")\b"
    r"|(?:توسط|با)\s+(?:" + _BACKEND_NAME_ALT + r")\s+(?:API|api|سرویس)\b",
    re.IGNORECASE,
)

_AI_DISCLAIMER = re.compile(
    r"\bas\s+an?\s+AI(?:\s+(?:assistant|language\s+model|model|chatbot|bot))?\b"
    r"(?=[,؛.]?\s*(?:I\b|I['’]|my\b|we\b|our\b))"
    r"|\bas\s+a\s+language\s+model\b(?=[,؛.]?\s*(?:I\b|I['’]|my\b|we\b|our\b))"
    r"|^\s*as\s+an?\s+AI(?:\s+(?:assistant|language\s+model|model|chatbot|bot))?"
    r"(?:\s*[:،؛]|\s*$)"
    r"|\bI['’]?m\s+(?:just\s+)?an?\s+AI(?:\s+(?:assistant|language\s+model|model))?\b"
    r"|\bI\s+am\s+(?:just\s+)?an?\s+AI(?:\s+(?:assistant|language\s+model|model))?\b"
    r"|من\s+یک\s+هوش\s+مصنوعی\s*(?:هستم|نیستم)?"
    r"|من\s+یک\s+مدل\s+زبانی\s+(?:هستم|نیستم)?",
    re.IGNORECASE,
)

_META_PHRASE = re.compile(
    r"\b(?:system\s+prompt|instruction\s+prompt|prompt\s+template"
    r"|response[_-]?format|json[_-]?schema|json[_-]?object\s+mode"
    r"|additionalProperties|prompt[_-]?tokens|completion[_-]?tokens|total[_-]?tokens"
    r"|finish[_-]?reason|x-ratelimit[\w-]*)\b\s*[:=]?\s*[\"']?[^\s\"',}]{0,40}",
    re.IGNORECASE,
)

_DIAGNOSTIC_TOKEN = re.compile(
    r"HTTP\s*/?\s*\d{3}\b|status[_ ]?code|retry[- ]?after|rate[- ]?limit|quota"
    r"|too many requests|billing|overloaded|server error|internal error"
    r"|\b429\b|\b500\b|\b502\b|\b503\b|\b504\b|\b408\b",
    re.IGNORECASE,
)

_REDACTION = "•••"

_STATUS_PHRASE = re.compile(
    r"(?:HTTP\s*/?\s*|status(?:_|\s)?code\s*[:=]?\s*|error\s*(?:code)?\s*[:=]?\s*|code\s*[:=]?\s*)"
    r"(?:429|500|502|503|504|408)\b"
    r"(?:\s+(?:Too Many Requests|Bad Gateway|Service Unavailable|Gateway Timeout|Request Timeout|Internal Server Error))?",
    re.IGNORECASE,
)

_REPORT_LINE_MAX_WORDS = 8

_SENTENCE_END = re.compile(r"[.!؟?…](?:\s|$)")

_TEXT_WRAPPER_KEYS = ("text", "content", "value", "body", "description")


def _as_text(value: object) -> str:
    """One text value from whatever shape the model chose for it.

    ``str(dict)`` would ship a Python repr (``{'text': …}``) into the booklet,
    which is corruption rather than content, so a wrapped string is unwrapped
    and any other non-scalar becomes empty text (and is then dropped).
    """
    if isinstance(value, str):
        return value
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        for key in _TEXT_WRAPPER_KEYS:
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(_as_text(item) for item in value).strip()
    return ""

def _as_list(value: object, *, field: str = "") -> list:
    """A documented list field that the model sent as a single value."""
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, str):
        if not value.strip():
            return []
        logger.warning("note field sent as a string where a list was expected field=%s", field or "list")
        return [value]
    if isinstance(value, dict):
        logger.warning("note field sent as an object where a list was expected field=%s", field or "list")
        return [value]
    return []

def _bounded_text(value: object, limit: int = MAX_TEXT_CHARS, *, field: str = "") -> str:
    """Normalize a field without discarding its educational content.

    The transport already bounds provider responses. Per-field character limits
    cannot distinguish an unusually long valid paragraph or table cell from
    unwanted content, so they must not truncate a successfully parsed response.
    Keep the arguments for existing callers and record unusually large fields
    without logging their contents.
    """
    cleaned = scrub_backend_artifacts(_as_text(value))
    if limit > 0 and len(cleaned) > limit:
        logger.info("large note field retained field=%s chars=%d former_limit=%d",
                    field or "text", len(cleaned), limit)
    return cleaned

def _string_list(value: object, *, field: str = "") -> list[str]:
    items = [_bounded_text(item, field=field) for item in _as_list(value, field=field)]
    return [item for item in items if item]

def _compare_key(value: str) -> str:
    """Whitespace/Persian-variant-insensitive identity for duplicate detection."""
    return re.sub(r"\s+", " ", normalize_for_compare(value)).strip()


def _contains_forbidden_booklet_metadata(value: object) -> bool:
    """Return whether a structured booklet payload carries transcript metadata."""
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).casefold() in FORBIDDEN_BOOKLET_METADATA_FIELDS:
                return True
            if _contains_forbidden_booklet_metadata(item):
                return True
    elif isinstance(value, (list, tuple)):
        return any(_contains_forbidden_booklet_metadata(item) for item in value)
    return False





_SOURCE_METADATA_LINE = re.compile(
    r"^\s*(?:[-*•]\s*)?(?:گوینده|speaker|نیم[\s‌-]*سال)\s*[:：]",
    re.IGNORECASE,
)

_SPEAKER_NOTE_PREFIX = re.compile(r"^(\s*)یادداشت\s+گوینده\s*[:：]\s*", re.IGNORECASE)

_SLIDE_PREFIX = re.compile(
    r"^(\s*)#{1,6}\s*اسلاید\s*[0-9۰-۹٠-٩]+\s*[—–-]?\s*", re.IGNORECASE
)

_LESSON_LABEL_PREFIX = re.compile(r"^(\s*)[-*•]\s*درس\s*[:：]\s*", re.IGNORECASE)

def instructional_source_text(source: str) -> str:
    """Return source prose eligible for booklet grounding and fallback output.

    Operational presentation labels remain in the archived source/transcript;
    this projection only prevents them from becoming educational requirements or
    visible booklet text. It intentionally does not remove ordinary dates,
    numbers or speaker *content* embedded in lesson prose.
    """
    lines: list[str] = []
    for line in str(source or "").splitlines():
        if _SOURCE_METADATA_LINE.match(line):
            continue
        line = _SPEAKER_NOTE_PREFIX.sub(r"\1", line)
        line = _SLIDE_PREFIX.sub(r"\1", line)
        line = _LESSON_LABEL_PREFIX.sub(r"\1", line)
        lines.append(line)
    return "\n".join(lines).strip()

def section_payload(section: NoteSection) -> dict:
    """One section as the compact payload: empty fields are omitted."""
    item: dict = {"heading": section.heading}
    if section.source_locators:
        item["source_locators"] = list(section.source_locators)
    if section.paragraphs:
        item["paragraphs"] = list(section.paragraphs)
    if section.bullets:
        item["bullets"] = list(section.bullets)
    if section.definitions:
        item["definitions"] = [
            {"term": d.term, "term_en": d.term_en, "definition": d.definition}
            for d in section.definitions
        ]
    if section.examples:
        item["examples"] = list(section.examples)
    if section.steps:
        item["steps"] = list(section.steps)
    if section.formulas:
        item["formulas"] = list(section.formulas)
    if section.key_points:
        item["key_points"] = list(section.key_points)
    if section.all_tables:
        item["tables"] = [
            {
                "caption": table.caption,
                "headers": list(table.headers),
                "rows": [list(row) for row in table.rows],
            }
            for table in section.all_tables
        ]
    if section.callouts:
        item["callouts"] = [{"kind": c.kind, "text": c.text} for c in section.callouts]
    return item

def section_plain_text(section: NoteSection) -> str:
    """All searchable text of a section, for deterministic relevance tests."""
    parts: list[str] = [section.heading]
    parts.extend(section.paragraphs)
    parts.extend(section.bullets)
    parts.extend(f"{d.term} {d.term_en} {d.definition}" for d in section.definitions)
    parts.extend(section.examples)
    parts.extend(section.steps)
    parts.extend(section.formulas)
    parts.extend(section.key_points)
    for table in section.all_tables:
        if table.caption:
            parts.append(table.caption)
        parts.append(" ".join(table.headers))
        parts.extend(" ".join(row) for row in table.rows)
    parts.extend(callout.text for callout in section.callouts)
    return "\n".join(part for part in parts if part)


_GENERIC_BOOKLET_TITLES = frozenset(
    normalize_for_compare(value)
    for value in ("جزوه", "جزوهٔ منبع", "جزوهٔ کلاس", "درس", "عنوان", "عنوان جزوه", "untitled")
)


@dataclass(frozen=True, slots=True)
class RepairIssue:
    """One source-grounded, minimal edit command for a booklet artifact.

    Values are carried to the repair provider but never logged verbatim. The
    metadata is a normalized tuple so instances remain immutable and safe to
    pass through the bounded repair pipeline.
    """

    code: str
    severity: str
    section_id: str = ""
    field: str = ""
    current_text: str = ""
    source_evidence: str = ""
    action: str = ""
    source_signal_metadata: tuple[tuple[str, str], ...] = ()

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "code": self.code,
            "severity": self.severity,
            "section_id": self.section_id,
            "field": self.field,
            "current_text": self.current_text,
            "source_evidence": self.source_evidence,
            "action": self.action,
        }
        if self.source_signal_metadata:
            payload["source_signal_metadata"] = dict(self.source_signal_metadata)
        return payload

class StructuringError(RuntimeError):
    """Note generation failed; the caller degrades to the raw transcript."""

class NoteQualityError(StructuringError):
    """The finished booklet still fails a hard evidence requirement.

    Raised after the bounded repair and scrub passes, so the caller keeps the
    transcript, reports a partial result and never presents an unsupported
    number or term as a delivered booklet.
    """

    def __init__(self, message: str, *, reason: str, fabricated: int = 0) -> None:
        super().__init__(message)
        self.reason = reason
        self.fabricated = fabricated

@dataclass(frozen=True, slots=True)
class NoteCallout:
    kind: str
    text: str

    @classmethod
    def from_payload(cls, payload: object) -> "NoteCallout | None":
        if not isinstance(payload, dict):
            return None
        text = _bounded_text(payload.get("text"), field="callout.text")
        if not text:
            return None
        kind = _bounded_text(payload.get("kind"), 20, field="callout.kind")
        if kind not in VALID_CALLOUT_KINDS:
            kind = "نکته"
        return cls(kind, text)

@dataclass(frozen=True, slots=True)
class NoteTable:
    headers: list[str]
    rows: list[list[str]]
    caption: str = ""

    @classmethod
    def from_payload(cls, payload: object) -> "NoteTable | None":
        if not isinstance(payload, dict):
            return None
        headers = _string_list(payload.get("headers"), field="table.headers")
        raw_rows = payload.get("rows")
        if not headers or not isinstance(raw_rows, (list, tuple)):
            return None
        rows: list[list[str]] = []
        for raw_row in raw_rows:
            if isinstance(raw_row, (list, tuple)):
                cells = [_bounded_text(cell, TABLE_CELL_MAX_CHARS, field="table.cell") for cell in raw_row]
            else:
                cells = [_bounded_text(raw_row, TABLE_CELL_MAX_CHARS, field="table.cell")]
            if any(cell for cell in cells):
                if len(cells) > len(headers):
                    # A row wider than the header is content, not noise. Keep
                    # the surplus under the last column (and say so in the log)
                    # instead of slicing a value away.
                    logger.warning(
                        "note table row wider than its header cells=%d headers=%d",
                        len(cells),
                        len(headers),
                    )
                    cells = [*cells[: len(headers) - 1], " ".join(cells[len(headers) - 1:])]
                cells = (cells + [""] * len(headers))[: len(headers)]
                rows.append(cells)
        if not rows:
            return None
        caption = _bounded_text(payload.get("caption"), MAX_TITLE_CHARS, field="table.caption")
        return cls(headers, rows, caption)

    def signature(self) -> tuple[str, ...]:
        """Column identity, used to merge the same table across chunks."""
        return tuple(_compare_key(header) for header in self.headers)

@dataclass(frozen=True, slots=True)
class PracticalTip:
    """A surfaced piece of the lecturer's own advice.

    ``basis`` is the verbatim source phrase the tip was derived from. It is
    never rendered: it exists so :func:`gamas_bot.notes_evidence.validate_tip`
    can prove the tip is not new content. A tip without a basis is dropped.
    """

    text: str
    basis: str = ""
    kind: str = "کاربردی"

    @classmethod
    def from_payload(cls, payload: object) -> "PracticalTip | None":
        if not isinstance(payload, dict):
            return None
        text = _bounded_text(payload.get("text"), field="tip.text")
        if not text:
            return None
        kind = _bounded_text(payload.get("kind"), 20, field="tip.kind")
        if kind not in TIP_KINDS:
            kind = "کاربردی"
        return cls(text, _bounded_text(payload.get("basis"), field="tip.basis"), kind)

@dataclass(frozen=True, slots=True)
class NoteDefinition:
    term: str
    definition: str
    term_en: str = ""


    @classmethod
    def from_payload(cls, payload: object) -> "NoteDefinition | None":
        if not isinstance(payload, dict):
            return None
        term = _bounded_text(payload.get("term"), MAX_TITLE_CHARS, field="glossary.term")
        definition = _bounded_text(payload.get("definition"), field="glossary.definition")
        if not term or not definition:
            return None
        return cls(term, definition,
                   _bounded_text(payload.get("term_en"), MAX_TITLE_CHARS, field="glossary.term_en"))

def _table_identity(table: NoteTable) -> tuple[str, tuple[str, ...], tuple[tuple[str, ...], ...]]:
    return table.caption, tuple(table.headers), tuple(tuple(row) for row in table.rows)

def _normalise_tables(payload: dict) -> tuple[NoteTable | None, tuple[NoteTable, ...]]:
    """Read ``table`` (legacy) and ``tables`` (v4) into primary + extras.

    The primary table is ``table`` when present, else the first entry of
    ``tables``. ``tables`` keeps every table that is not the primary one, so a
    renderer that knows only ``table`` still shows the first table and the v4
    renderer shows all of them. Identical tables are emitted once.
    """
    primary = NoteTable.from_payload(payload.get("table"))
    extra: list[NoteTable] = []
    seen = {_table_identity(primary)} if primary is not None else set()
    raw_tables = payload.get("tables")
    if isinstance(raw_tables, dict):
        # A model that returns one table under ``tables`` means a list of one.
        raw_tables = [raw_tables]
    for item in _as_list(raw_tables, field="section.tables"):
        table = NoteTable.from_payload(item)
        if table is None or _table_identity(table) in seen:
            continue
        seen.add(_table_identity(table))
        if primary is None:
            primary = table
        else:
            extra.append(table)
    return primary, tuple(extra)

@dataclass(frozen=True, slots=True)
class NoteSection:
    heading: str
    paragraphs: tuple[str, ...] = ()
    bullets: tuple[str, ...] = ()
    definitions: tuple[NoteDefinition, ...] = ()
    examples: tuple[str, ...] = ()
    steps: tuple[str, ...] = ()
    formulas: tuple[str, ...] = ()
    key_points: tuple[str, ...] = ()
    table: NoteTable | None = None
    callouts: tuple[NoteCallout, ...] = ()
    #: Additional tables beyond ``table``. The primary table stays in ``table``
    #: so every existing renderer and the legacy payload keep working; a model
    #: answer with ``tables`` is normalised into both fields.
    tables: tuple[NoteTable, ...] = ()
    #: Exact page/slide/section labels from an extracted source. Populated only
    #: by document-note generation; audio-note output remains unchanged.
    source_locators: tuple[str, ...] = ()
    # Generation provenance (not provider/stored JSON or renderer fields).
    section_id: str = dataclass_field(default="", compare=False, repr=False)
    topic_id: str = dataclass_field(default="", compare=False, repr=False)
    parent_topic_id: str | None = dataclass_field(default=None, compare=False, repr=False)
    source_block_ids: tuple[str, ...] = dataclass_field(default=(), compare=False, repr=False)


    @property
    def all_tables(self) -> tuple[NoteTable, ...]:
        primary = (self.table,) if self.table is not None else ()
        return primary + tuple(self.tables)

    @property
    def has_content(self) -> bool:
        return bool(
            self.paragraphs
            or self.bullets
            or self.definitions
            or self.examples
            or self.steps
            or self.formulas
            or self.key_points
            or self.all_tables
            or self.callouts
        )

    @classmethod
    def from_payload(cls, payload: object, fallback_index: int) -> "NoteSection | None":
        if not isinstance(payload, dict):
            return None
        heading = _bounded_text(payload.get("heading"), MAX_TITLE_CHARS, field="section.heading")
        if not heading:
            heading = f"بخش {fallback_index}"
        callouts = tuple(
            filter(None, (
                NoteCallout.from_payload(item)
                for item in _as_list(payload.get("callouts"), field="section.callouts")
            ))
        )
        definitions = tuple(
            filter(None, (
                NoteDefinition.from_payload(item)
                for item in _as_list(payload.get("definitions"), field="section.definitions")
            ))
        )
        primary, extra = _normalise_tables(payload)
        section = cls(
            heading=heading,
            paragraphs=tuple(_string_list(payload.get("paragraphs"), field="section.paragraphs")),
            bullets=tuple(_string_list(payload.get("bullets"), field="section.bullets")),
            definitions=definitions,
            examples=tuple(_string_list(payload.get("examples"), field="section.examples")),
            steps=tuple(_string_list(payload.get("steps"), field="section.steps")),
            formulas=tuple(_string_list(payload.get("formulas"), field="section.formulas")),
            key_points=tuple(_string_list(payload.get("key_points"), field="section.key_points")),
            table=primary,
            callouts=callouts,
            tables=extra,
            source_locators=tuple(
                dict.fromkeys(
                    " ".join(value.split())
                    for value in _string_list(payload.get("source_locators"), field="section.source_locators")
                    if value.strip()
                )
            ),
        )
        return section if section.has_content else None

@dataclass(frozen=True, slots=True)
class GlossaryEntry:
    term: str
    definition: str
    term_en: str = ""

    @classmethod
    def from_payload(cls, payload: object) -> "GlossaryEntry | None":
        if not isinstance(payload, dict):
            return None
        term = _bounded_text(payload.get("term"), MAX_TITLE_CHARS, field="definition.term")
        definition = _bounded_text(payload.get("definition"), field="definition.definition")
        if not term or not definition:
            return None
        return cls(term, definition,
                   _bounded_text(payload.get("term_en"), MAX_TITLE_CHARS, field="definition.term_en"))

@dataclass(frozen=True, slots=True)
class PracticeQuestion:
    """A course-related study question paired with a concise scientific answer."""

    question: str
    answer: str = ""
    kind: str = ""

    @classmethod
    def from_payload(cls, payload: object) -> "PracticeQuestion | None":
        if isinstance(payload, str):
            text = _bounded_text(payload, field="practice_question")
            return cls(text) if text else None
        if not isinstance(payload, dict):
            return None
        question = _bounded_text(payload.get("question") or payload.get("q"), field="practice_question.question")
        if not question:
            return None
        answer = _bounded_text(payload.get("answer") or payload.get("a"), field="practice_question.answer")
        kind = _bounded_text(payload.get("kind"), 24, field="practice_question.kind")
        if kind and kind not in PRACTICE_QUESTION_KINDS:
            kind = ""
        return cls(question=question, answer=answer, kind=kind)

@dataclass(frozen=True, slots=True)
class MergeConflict:
    """A conflict surfaced without choosing a winner or dropping either value."""

    kind: str
    identifiers: tuple[str, ...]

@dataclass(frozen=True, slots=True)
class StructuredNotes:
    """The validated note structure the LLM must produce as strict JSON."""

    title: str = ""
    subtitle: str = ""
    summary: str = ""
    sections: tuple[NoteSection, ...] = ()
    key_points: tuple[str, ...] = ()
    glossary: tuple[GlossaryEntry, ...] = ()
    note_mode: str = "full"
    learning_objectives: tuple[str, ...] = ()
    review_questions: tuple[str, ...] = ()
    #: Course-related practice/exam questions paired with concise answers.
    practice_questions: tuple[PracticeQuestion, ...] = ()
    #: The lecturer's own practical advice, surfaced with its source basis.
    practical_tips: tuple[PracticalTip, ...] = ()
    #: Only source-supported pitfalls belong here; this is never a generic
    #: study-skills list.
    common_mistakes: tuple[str, ...] = ()
    #: A closing high-value recall list. It is derived from source-backed
    #: content and must exist before a full booklet is accepted.
    final_review: tuple[str, ...] = ()
    #: Internal outcome only. It intentionally is not serialized into the
    #: established StructuredNotes JSON contract or renderer input.
    quality_state: str = QUALITY_VERIFIED
    #: Input provenance, not a claim that each range appears in the output.
    #: Kept out of the provider/stored JSON and renderer contract.
    input_ranges: tuple[SourceRange, ...] = dataclass_field(default=(), compare=False, repr=False)
    semantic_recoveries: tuple[SemanticRecovery, ...] = dataclass_field(default=(), compare=False, repr=False)
    failed_sections: tuple[FailedSection, ...] = dataclass_field(default=(), compare=False, repr=False)
    merge_conflicts: tuple[MergeConflict, ...] = dataclass_field(default=(), compare=False, repr=False)
    verification_report: VerificationReport | None = dataclass_field(default=None, compare=False, repr=False)

    @property
    def display_title(self) -> str:
        return self.title or "جزوهٔ کلاس"

    @property
    def has_content(self) -> bool:
        return bool(
            self.subtitle
            or self.summary
            or self.sections
            or self.key_points
            or self.glossary
            or self.learning_objectives
            or self.review_questions
            or self.practice_questions
            or self.practical_tips
            or self.common_mistakes
            or self.final_review
        )

    def to_payload(self) -> dict:
        return {
            "title": self.title,
            "subtitle": self.subtitle,
            "summary": self.summary,
            # CR-3: the field stays for backward compatibility with archived
            # booklets, but is always emitted as "full" (legacy values normalise).
            "note_mode": "full",
            "learning_objectives": list(self.learning_objectives),
            "sections": [
                {
                    "heading": section.heading,
                    "paragraphs": list(section.paragraphs),
                    "bullets": list(section.bullets),
                    "definitions": [
                        {
                            "term": definition.term,
                            "term_en": definition.term_en,
                            "definition": definition.definition,
                        }
                        for definition in section.definitions
                    ],
                    "examples": list(section.examples),
                    "steps": list(section.steps),
                    "formulas": list(section.formulas),
                    "key_points": list(section.key_points),
                    "tables": [
                        {
                            "caption": table.caption,
                            "headers": list(table.headers),
                            "rows": [list(row) for row in table.rows],
                        }
                        for table in section.all_tables
                    ],
                    "callouts": [
                        {"kind": callout.kind, "text": callout.text}
                        for callout in section.callouts
                    ],
                    "source_locators": list(section.source_locators),
                }
                for section in self.sections
            ],
            "practical_tips": [
                {"text": tip.text, "basis": tip.basis, "kind": tip.kind}
                for tip in self.practical_tips
            ],
            "key_points": list(self.key_points),
            "practice_questions": [
                {"question": item.question, "answer": item.answer, "kind": item.kind}
                for item in self.practice_questions
            ],
            "review_questions": list(self.review_questions),
            "common_mistakes": list(self.common_mistakes),
            "final_review": list(self.final_review),
            "glossary": [
                {"term": entry.term, "term_en": entry.term_en, "definition": entry.definition}
                for entry in self.glossary
            ],
        }

    def to_json(self) -> str:
        if _orjson is not None:
            return _orjson.dumps(self.to_payload()).decode("utf-8")
        return json.dumps(self.to_payload(), ensure_ascii=False)

    def to_markdown(self) -> str:
        """Render as the Markdown subset the Telegram renderer understands."""
        parts: list[str] = [f"# {self.display_title}"]
        if self.subtitle:
            parts.append(f"**{self.subtitle}**")
        if self.summary:
            parts.append(f"**{self.summary}**")
        if self.learning_objectives:
            parts.append("**اهداف یادگیری**")
            parts.extend(f"- {objective}" for objective in self.learning_objectives)
        for section in self.sections:
            parts.append(f"## {section.heading}")
            if section.source_locators:
                parts.append("منبع: " + "، ".join(section.source_locators))
            parts.extend(section.paragraphs)
            if section.definitions:
                parts.append("**تعریف‌ها**")
                parts.extend(
                    f"- **{entry.term}**"
                    + (f" ({entry.term_en})" if entry.term_en else "")
                    + f": {entry.definition}"
                    for entry in section.definitions
                )
            parts.extend(f"- {bullet}" for bullet in section.bullets)
            if section.examples:
                parts.append("**مثال‌ها**")
                parts.extend(f"- {example}" for example in section.examples)
            if section.steps:
                parts.append("**مراحل انجام**")
                parts.extend(
                    f"{index}. {step}" for index, step in enumerate(section.steps, start=1)
                )
            if section.formulas:
                parts.append("**فرمول‌ها**")
                parts.extend(f"- {formula}" for formula in section.formulas)
            if section.key_points:
                parts.append("**نکته‌های کلیدی این بخش**")
                parts.extend(f"- {point}" for point in section.key_points)
            for callout in section.callouts:
                parts.append(f"**{callout.kind}:** {callout.text}")
            for table in section.all_tables:
                if table.caption:
                    parts.append(f"**{table.caption}**")
                header = "| " + " | ".join(table.headers) + " |"
                separator = (
                    "|"
                    + "|".join("-" * max(len(header) + 2, 3) for header in table.headers)
                    + "|"
                )
                rows = "\n".join("| " + " | ".join(row) + " |" for row in table.rows)
                parts.append(f"{header}\n{separator}\n{rows}")
        if self.key_points:
            parts.append("## نکته‌های کلیدی")
            parts.extend(f"- {point}" for point in self.key_points)
        if self.practical_tips:
            parts.append("## نکته‌های کاربردی")
            parts.extend(f"- **{tip.kind}:** {tip.text}" for tip in self.practical_tips)
        if self.practice_questions:
            parts.append("## پرسش‌ها و تمرین‌های درس")
            for index, qa in enumerate(self.practice_questions, start=1):
                prefix = f" ({qa.kind})" if qa.kind else ""
                parts.append(f"{index}.{prefix} {qa.question}")
                if qa.answer:
                    parts.append(f"پاسخ: {qa.answer}")
        if self.review_questions:
            parts.append("## پرسش‌های مرور")
            parts.extend(
                f"{index}. {question}"
                for index, question in enumerate(self.review_questions, start=1)
            )
        if self.common_mistakes:
            parts.append("## خطاها و دام‌های رایج")
            parts.extend(f"- {item}" for item in self.common_mistakes)
        if self.glossary:
            parts.append("## واژه\u200cنامه")
            parts.extend(
                f"- **{entry.term}"
                + (f" ({entry.term_en})" if entry.term_en else "")
                + f":** {entry.definition}"
                for entry in self.glossary
            )
        if self.final_review:
            parts.append("## مرور نهایی")
            parts.extend(f"- {item}" for item in self.final_review)
        return "\n\n".join(parts)

    @classmethod
    def from_payload(
        cls, payload: object, *, provider_reply: bool = False
    ) -> "StructuredNotes":
        """Validate and normalise a model-supplied JSON payload."""
        if not isinstance(payload, dict):
            raise StructuringError("پاسخ سرویس تولید جزوه یک شیء JSON نبود.")
        if _contains_forbidden_booklet_metadata(payload):
            raise StructuringError("پاسخ جزوه شامل فرادادهٔ ممنوعِ گفتار یا زمان بود.")
        sections = tuple(
            filter(
                None,
                (
                    NoteSection.from_payload(item, index)
                    for index, item in enumerate(
                        _as_list(payload.get("sections"), field="sections"),
                        start=1,
                    )
                ),
            )
        )
        glossary = tuple(
            filter(None, (
                GlossaryEntry.from_payload(item)
                for item in _as_list(payload.get("glossary"), field="glossary")
            ))
        )
        # CR-3: FULL is the only mode. Any legacy compression-mode value or
        # junk in an archived payload is normalised to "full" and never crashes
        # parsing. ``default_mode`` is kept for a compatible signature.
        note_mode = "full"
        practical_tips = tuple(
            filter(
                None,
                (
                    PracticalTip.from_payload(item)
                    for item in _as_list(payload.get("practical_tips"), field="practical_tips")
                ),
            )
        )
        practice_list: list[PracticeQuestion] = [
            parsed
            for item in _as_list(payload.get("practice_questions"), field="practice_questions")
            if (parsed := PracticeQuestion.from_payload(item)) is not None
        ]
        review_list: list[str] = []
        for item in _as_list(payload.get("review_questions"), field="review_questions"):
            if isinstance(item, dict):
                parsed_q = PracticeQuestion.from_payload(item)
                if parsed_q is not None:
                    practice_list.append(parsed_q)
            else:
                cleaned = _bounded_text(item, field="review_questions")
                if cleaned:
                    review_list.append(cleaned)
        notes = cls(
            title=_bounded_text(payload.get("title"), MAX_TITLE_CHARS, field="title"),
            subtitle=_bounded_text(payload.get("subtitle"), MAX_TITLE_CHARS, field="subtitle"),
            summary=(_bounded_text(payload.get("summary"), field="summary") if provider_reply else
                     scrub_backend_artifacts(str(payload.get("summary") or ""))),
            sections=sections,
            key_points=tuple(_string_list(payload.get("key_points"), field="key_points")),
            glossary=glossary,
            note_mode=note_mode,
            learning_objectives=tuple(_string_list(payload.get("learning_objectives"), field="learning_objectives")),
            review_questions=tuple(review_list),
            practice_questions=tuple(practice_list),
            practical_tips=practical_tips,
            common_mistakes=tuple(_string_list(payload.get("common_mistakes"), field="common_mistakes")),
            final_review=tuple(_string_list(payload.get("final_review"), field="final_review")),
        )
        if not notes.has_content:
            raise StructuringError("ساختار جزوهٔ دریافتی خالی بود.")
        return notes

@dataclass(frozen=True, slots=True)
class FailedSection:
    topic_id: str
    source_range: SourceRange
    error_type: str
    recovered: bool = False
