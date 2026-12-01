"""Signal extraction primitives for booklet evidence verification.

This module is the lowest layer of the evidence stack. It turns a text into
the finite set of *hard facts* a note may neither invent nor lose:

* numbers together with their unit,
* full dates,
* Latin terms,
* URLs.

It also owns the normalisation helpers (digit folding, canonical value/date/
unit parsing) and the content-word helpers that the higher verification layers
build on. Nothing here knows about booklets, plans or providers -- it is pure
text analysis.

Verification responsibilities built on top of this module live in
:mod:`gamas_bot.booklet.evidence.source_evidence`,
:mod:`gamas_bot.booklet.evidence.terminology`,
:mod:`gamas_bot.booklet.evidence.numeric`,
:mod:`gamas_bot.booklet.evidence.coverage`,
:mod:`gamas_bot.booklet.evidence.semantic` and
:mod:`gamas_bot.booklet.evidence.quality`.
"""
from __future__ import annotations

import re

from dataclasses import asdict, dataclass, is_dataclass
from typing import Iterable, Iterator, Sequence

from ...textnorm import normalize_digits, normalize_for_compare, normalize_persian

UNIT_ALIASES: dict[str, tuple[str, ...]] = {
    "mg": ("mg", "میلی‌گرم", "میلی گرم", "میلیگرم", "میلی‌گرمی"),
    "mcg": ("mcg", "µg", "μg", "میکروگرم", "میکرو گرم"),
    "g": ("g", "gr", "گرم"),
    "kg": ("kg", "کیلوگرم", "کیلو گرم"),
    "ml": ("ml", "mL", "میلی‌لیتر", "میلی لیتر", "سی‌سی", "سی سی"),
    "l": ("l", "L", "لیتر"),
    "dl": ("dl", "dL", "دسی‌لیتر", "دسی لیتر"),
    "mg/dl": ("mg/dL", "mg/dl", "میلی‌گرم بر دسی‌لیتر", "میلی گرم بر دسی لیتر"),
    "g/dl": ("g/dL", "g/dl", "گرم بر دسی‌لیتر", "گرم بر دسی لیتر"),
    "ml/min": ("ml/min", "mL/min", "میلی‌لیتر بر دقیقه", "میلی لیتر بر دقیقه"),
    "mmol/l": ("mmol/L", "mmol/l", "میلی‌مول بر لیتر", "میلی مول بر لیتر"),
    "mmhg": ("mmHg", "mm Hg", "میلی‌متر جیوه", "میلی متر جیوه"),
    "bpm": ("bpm", "بار در دقیقه", "ضربه در دقیقه"),
    "%": ("%", "٪", "درصد"),
    "°c": ("°C", "°c", "درجهٔ سانتی‌گراد", "درجه سانتی‌گراد", "درجه"),
    "m2": ("m²", "m2", "متر مربع"),
    "cm": ("cm", "سانتی‌متر", "سانتی متر"),
    "mm": ("mm", "میلی‌متر", "میلی متر"),
    "s": ("s", "sec", "ثانیه"),
    "min": ("min", "دقیقه"),
    "h": ("h", "hr", "ساعت"),
    "kb": ("KB", "kb", "کیلوبایت"),
    "mb": ("MB", "mb", "مگابایت"),
    "gb": ("GB", "gb", "گیگابایت"),
    "ms": ("ms", "میلی‌ثانیه", "میلی ثانیه"),
    "day": ("day", "روز", "روزه"),
    "week": ("week", "هفته", "هفتگی"),
    "month": ("month", "ماه", "ماهه"),
    "year": ("year", "yr", "سال", "ساله"),
    "count": ("count", "نفر", "مورد", "بار"),
}

_UNIT_TOKENS: frozenset[str] = frozenset(
    alias.casefold() for aliases in UNIT_ALIASES.values() for alias in aliases
)

_UNIT_SPELLINGS: dict[str, str] = {
    alias.casefold(): canonical
    for canonical, aliases in UNIT_ALIASES.items()
    for alias in aliases
}

def _unit_pattern(tokens: Iterable[str] = _UNIT_TOKENS) -> str:
    """One alternation of unit aliases, longest first, whitespace-tolerant."""
    parts: list[str] = []
    for alias in sorted(tokens, key=len, reverse=True):
        pieces = [re.escape(piece) for piece in alias.split()]
        parts.append(r"[\s\u200c]*".join(pieces))
    return "|".join(parts)

_UNIT_ALTERNATION = _unit_pattern()

_NUMBER = r"\d+(?:[.,]\d+)?(?:\s*/\s*\d+(?:[.,]\d+)?)?"

_NUMBER_UNIT = re.compile(
    rf"(?<![A-Za-z0-9])(?P<num>{_NUMBER})\s*(?:(?P<unit>{_UNIT_ALTERNATION}))?(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_URL = re.compile(r"https?://[^\s<>\"'«»]+", re.IGNORECASE)

_LATIN_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_+#.\-]*")

_LATIN_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "been", "but", "by", "can",
        "do", "does", "for", "from", "had", "has", "have", "if", "in", "into",
        "is", "it", "its", "may", "not", "of", "on", "or", "that", "the",
        "their", "then", "there", "these", "they", "this", "to", "was", "were",
        "will", "with", "you", "your",
    }
)

_STRUCTURAL_NUMBER = re.compile(
    r"(?:[Ss]lide|[Pp]age|[Ff]igure|[Tt]able|[Ee]xample|[Ss]tep|[Pp]art|[Cc]hapter|[Ss]ection|"
    r"اسلاید|صفحه(?:ٔ|\s+ی)?|برگ|بخش|گام|مرحله|جدول|شکل|تصویر|نمودار|فصل|درس|جلسه|تمرین|"
    r"پرسش|سوال|سؤال|پاسخ|مثال|بند|ماده(?:ٔ|\s+ی)?|قضیه(?:ٔ|\s+ی)?|ردیف|قسمت|مبحث|معادله(?:ٔ|\s+ی)?)"
    r"\s*[‌ ]?\s*[0-9۰-۹٠-٩]+"
    r"(?:\s*(?:از|از کل)\s*[0-9۰-۹٠-٩]+)?"
    r"(?:\s*\(\s*[0-9۰-۹٠-٩]+\s*/\s*[0-9۰-۹٠-٩]+\s*\))?"
)

_CHUNK_MARKER = re.compile(r"\[[^\]\n]{0,120}?(?:بخش|part)[^\]\n]{0,120}\]", re.IGNORECASE)

_DATE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?P<date>\d{4}[/-]\d{1,2}[/-]\d{1,2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})"
    r"(?![A-Za-z0-9])"
)

_MARKDOWN_HEADING = re.compile(r"^#{1,6}\s*", re.MULTILINE)

_LIST_ORDINAL = re.compile(r"^\s*(?:\d+[.)]|[-*•])\s+", re.MULTILINE)

_EQUIVALENCE_PAREN = re.compile(r"[\u0600-\u06FF\w][^\n()]{0,40}?\(([^()\n]{1,80})\)")

_NUMBER_FIXUPS = str.maketrans({"٫": ".", "٬": "", "／": "/"})

_NUMBER_SPAN_FIXUPS = str.maketrans({"٫": ".", "٬": ",", "／": "/"})

_MAX_EQUIVALENT_WORDS = 5

STANDARD_EQUIVALENTS: dict[str, tuple[str, ...]] = {
    "python": ("پایتون",),
    "java": ("جاوا",),
    "javascript": ("جاوااسکریپت", "جاوا اسکریپت"),
    "linux": ("لینوکس",),
    "windows": ("ویندوز",),
    "git": ("گیت",),
    "sql": ("اس‌کیوال", "اس کیوال", "سی‌کوئل"),
    "algorithm": ("الگوریتم",),
    "database": ("دیتابیس", "پایگاه داده"),
    # Avoid broad Persian words such as «شما» / «اصلی» as aliases: they occur
    # in ordinary prose and would incorrectly ground an unrelated term.
    "schema": ("اسکیما",),
    "relation": ("رابطه‌ای",),
    "tuple": ("چندتایی", "تاپل"),
    "attribute": ("صفت", "ویژگی"),
    "index": ("ایندکس", "نمایه"),
    "primary": ("کلید اصلی",),
    "foreign": ("کلید خارجی",),
    "wimp": ("ویمپ",),
    "fitts": ("فیتس",),
    "nielsen": ("نیلسن",),
    "metformin": ("متفورمین",),
    "dapagliflozin": ("داپاگلیفلوزین",),
    "hba1c": ("اچ‌بی‌ای‌وان‌سی", "هموگلوبین گلیکوزیله"),
    "egfr": ("ای‌جی‌اف‌آر", "نرخ فیلتراسیون گلومرولی"),
    # Common, unambiguous spoken forms of abbreviations in Persian lectures.
    "api": ("ای‌پی‌آی", "رابط برنامه‌نویسی کاربردی"),
    "cpu": ("سی‌پی‌یو", "پردازندهٔ مرکزی"),
    "gpu": ("جی‌پی‌یو", "پردازندهٔ گرافیکی"),
    "covid-19": ("کووید-۱۹", "کووید ۱۹"),
}

def _comparison_phrase(text: str) -> str:
    """Normalize punctuation and spacing for terminology alias comparison."""
    folded = normalize_for_compare(text or "")
    folded = re.sub(r"[^\w]+", " ", folded, flags=re.UNICODE)
    return re.sub(r"\s+", " ", folded).strip()

_NORMALIZED_STANDARD_EQUIVALENTS: tuple[tuple[str, tuple[str, ...]], ...] = tuple(
    (token, tuple(_comparison_phrase(item) for item in spellings))
    for token, spellings in STANDARD_EQUIVALENTS.items()
)

_NUMBER_WORD_VALUES: dict[str, int] = {
    "صفر": 0,
    "یک": 1, "يك": 1, "یه": 1, "یك": 1,
    "دو": 2, "سه": 3, "چهار": 4, "پنج": 5, "شش": 6, "شیش": 6,
    "هفت": 7, "هشت": 8, "نه": 9, "ده": 10,
    "یازده": 11, "دوازده": 12, "سیزده": 13, "چهارده": 14, "پانزده": 15,
    "شانزده": 16, "هفده": 17, "هجده": 18, "نوزده": 19,
    "بیست": 20, "سی": 30, "چهل": 40, "پنجاه": 50, "شصت": 60,
    "هفتاد": 70, "هشتاد": 80, "نود": 90,
    "صد": 100, "یکصد": 100, "دویست": 200, "سیصد": 300,
    "چهارصد": 400, "پانصد": 500, "ششصد": 600, "هفتصد": 700,
    "هشتصد": 800, "نهصد": 900,
    "هزار": 1_000, "میلیون": 1_000_000, "میلیارد": 1_000_000_000,
}

_NUMBER_WORD_ATOM = "|".join(
    re.escape(word) for word in sorted(_NUMBER_WORD_VALUES, key=len, reverse=True)
)

_NUMBER_WORD_UNIT_TOKENS = frozenset(
    alias for alias in _UNIT_TOKENS if _UNIT_SPELLINGS.get(alias) != "year"
)

_NUMBER_WORD_UNIT_ALTERNATION = _unit_pattern(_NUMBER_WORD_UNIT_TOKENS)

_NUMBER_WORD_UNIT = re.compile(
    rf"(?<![\w])(?P<num>(?:{_NUMBER_WORD_ATOM})"
    rf"(?:(?:[\s\u200c]*و[\s\u200c]*|[\s\u200c]+)(?:{_NUMBER_WORD_ATOM})){{0,5}})"
    rf"[\s\u200c]*(?P<unit>{_NUMBER_WORD_UNIT_ALTERNATION})(?![\w])",
    re.UNICODE | re.IGNORECASE,
)

_NUMBER_WORD_TOKEN = re.compile(rf"(?<![\w])(?:{_NUMBER_WORD_ATOM})(?![\w])", re.UNICODE)

_NUMBER_WORD_PHRASE = re.compile(
    rf"(?<![\w])(?:{_NUMBER_WORD_ATOM})"
    rf"(?:(?:[\s\u200c]*و[\s\u200c]*|[\s\u200c]+)(?:{_NUMBER_WORD_ATOM})){{0,5}}(?![\w])",
    re.UNICODE,
)

_NORMALIZED_NUMBER_WORD_VALUES = {
    normalize_for_compare(word): value for word, value in _NUMBER_WORD_VALUES.items()
}

_HORIZONTAL_SPACES = re.compile(r"[ \t]+")

_UNIT_SPACE_COLLAPSE = re.compile(r"[\s\u200c]+")

_CONTENT_WORD_TOKEN = re.compile(r"[0-9a-z][0-9a-z_+#.\-]*|[\u0600-\u06FF]{3,}")

@dataclass(frozen=True, slots=True)
class Signal:
    """One hard fact of the source: a number, a term or a URL.

    ``value`` is canonical: digits folded, decimal point normalised, Latin
    case folded. ``unit`` is canonical or empty. Two signals are the same fact
    when their values match and their units are compatible (one side may omit
    the unit — ``48`` and ``48 ml`` refer to the same value).
    """

    kind: str  # "number" | "term" | "url"
    value: str
    unit: str = ""

    @property
    def label(self) -> str:
        if self.kind != "number" or not self.unit:
            return self.value
        return f"{self.value} {self.unit}"

@dataclass(frozen=True, slots=True)
class SignalOccurrence:
    """A normalized signal and its exact span in the original text."""

    signal: Signal
    start: int
    end: int

def units_compatible(first: str, second: str) -> bool:
    """Whether two canonical units describe the same measurement.

    Equal units match; a missing unit matches anything (the note may write the
    unit in words); and a compound unit is compatible with its leading or
    trailing component, so ``48 ml بر دقیقه`` matches ``48 ml/min``. ``mmHg``
    and ``mm`` are deliberately *not* compatible.
    """
    if not first or not second or first == second:
        return True
    if first.startswith(second + "/") or second.startswith(first + "/"):
        return True
    if first.endswith("/" + second) or second.endswith("/" + first):
        return True
    return False

@dataclass(frozen=True, slots=True)
class TableVerdict:
    """The outcome of checking one proposed table against the source."""

    accepted: bool
    numeric_total: int = 0
    numeric_failed: tuple[str, ...] = ()
    text_total: int = 0
    text_failed: tuple[str, ...] = ()
    reason: str = ""

    @property
    def failed_cells(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self.numeric_failed + self.text_failed))

def _fold(text: str) -> str:
    """Digits, decimal separators and whitespace, without touching letters."""
    folded = normalize_persian(text or "", digits=True)
    folded = folded.translate(_NUMBER_FIXUPS)
    return _HORIZONTAL_SPACES.sub(" ", folded)

def _canonical_value(raw: str) -> str:
    """Canonical numeric text: ``۱۲٫۵``/``12,5`` -> ``12.5``; ``1,000`` -> ``1000``."""
    value = raw.replace(" ", "")
    if "," in value and "." not in value:
        head, _, tail = value.rpartition(",")
        # ``1,000`` is a thousands separator; ``6,5`` is a decimal comma.
        value = head + ("" if len(tail) == 3 and head else ".") + tail
    value = value.replace(",", ".")
    if value.endswith("0") and "." in value:
        value = value.rstrip("0").rstrip(".")
    return value

def _canonical_date(raw: str) -> str:
    """One canonical date value: ``۱۴۰۲/۵/۱۲`` -> ``1402-05-12``."""
    parts = [part for part in re.split(r"[/-]", raw) if part]
    return "-".join(part.zfill(2) if len(part) <= 2 else part for part in parts)

def _canonical_unit(raw: str) -> str:
    if not raw:
        return ""
    key = _UNIT_SPACE_COLLAPSE.sub(" ", raw.strip().casefold())
    canonical = _UNIT_SPELLINGS.get(key, key)
    # Count words are quantity markers, not measurement units; retain the
    # longstanding `Signal(number, value)` shape for values such as «۱٬۰۰۰ نفر».
    return "" if canonical == "count" else canonical

def _parse_number_words(raw: str) -> int | None:
    """Parse a bounded Persian number phrase such as «هفتاد و پنج».

    The caller only invokes this for a phrase immediately followed by an
    explicit unit, so ordinary «یک» in prose is not elevated into a numeric
    assertion. Unknown/mixed phrases fail closed instead of guessing.
    """
    words = [
        _NORMALIZED_NUMBER_WORD_VALUES.get(normalize_for_compare(match.group(0)))
        for match in _NUMBER_WORD_TOKEN.finditer(raw)
    ]
    if not words or any(value is None for value in words):
        return None
    total = 0
    current = 0
    for value in words:
        assert value is not None
        if value < 100:
            current += value
        elif value < 1_000:
            current = (current or 1) * value
        else:
            total += (current or 1) * value
            current = 0
    return total + current

def extract_number_word_values(text: str) -> frozenset[str]:
    """Return canonical numeric strings for Persian number words in *text*."""
    if not text:
        return frozenset()
    values: set[str] = set()
    for match in _NUMBER_WORD_PHRASE.finditer(text):
        parsed = _parse_number_words(match.group(0))
        if parsed is not None:
            values.add(str(parsed))
    return frozenset(values)

def mask_structural(text: str) -> str:
    """Remove numbering that is layout, not content.

    Slide/figure/step numbers, chunk markers (``[بخش ۱ از ۳ …]``), Markdown
    heading marks and list ordinals are removed before signals are extracted.
    A presentation's ``### اسلاید ۳`` heading must not become the number ``3``,
    while the *semester* ``۱۴۰۵`` beside it is content and stays.
    """
    if not text:
        return ""
    masked = _MARKDOWN_HEADING.sub(" ", text)
    masked = _CHUNK_MARKER.sub(" ", masked)
    masked = _STRUCTURAL_NUMBER.sub(" ", masked)
    masked = _LIST_ORDINAL.sub(" ", masked)
    return masked

def _iter_urls(text: str) -> Iterator[tuple[int, int, str]]:
    for match in _URL.finditer(text):
        raw = match.group(0).rstrip(".,;،؛:!?؟»)]}")
        yield match.start(), match.start() + len(raw), raw

def _blanked(source: str, ranges: Sequence[tuple[int, int]]) -> str:
    """Replace spans by spaces, keeping offsets and newlines intact."""
    if not ranges:
        return source
    chars = list(source)
    for start, end in ranges:
        for index in range(max(0, start), min(len(chars), end)):
            if chars[index] != "\n":
                chars[index] = " "
    return "".join(chars)

def extract_signals(text: str, *, mask: bool = True) -> frozenset[Signal]:
    """Every hard fact in ``text``, as a set.

    Order matters: URLs are removed first (a path segment is not a number),
    then Latin terms (so ``HbA1c``'s digit is not a number), then numbers with
    their optional unit. Unit words themselves are not term signals.
    """
    if not text:
        return frozenset()
    # Fold digits and decimal separators *before* the structural masks and the
    # number regex: ``۱۲٫۵`` is one number, and ``۱٬۰۰۰`` is a thousand.
    folded = _fold(text)
    working = mask_structural(folded) if mask else folded
    signals: set[Signal] = set()

    # 1. URLs are atomic.
    url_spans: list[tuple[int, int]] = []
    for start, end, raw in _iter_urls(working):
        signals.add(Signal("url", raw.casefold()))
        url_spans.append((start, end))
    without_urls = _blanked(working, url_spans)

    # 2. Dates, before the number scanner can split them into components.
    date_spans: list[tuple[int, int]] = []
    for match in _DATE.finditer(without_urls):
        signals.add(Signal("number", _canonical_date(match.group("date"))))
        date_spans.append((match.start(), match.end()))
    without_dates = _blanked(without_urls, date_spans)

    # 3. Latin terms, including the ones that carry a digit.
    term_spans: list[tuple[int, int]] = []
    for match in _LATIN_TOKEN.finditer(without_dates):
        token = match.group(0).strip(".-+")
        if not token:
            continue
        folded = token.casefold()
        if folded in _UNIT_TOKENS or folded in _LATIN_STOPWORDS:
            continue
        if len(folded) < 2:
            continue
        signals.add(Signal("term", folded))
        term_spans.append((match.start(), match.start() + len(token)))
    without_terms = _blanked(without_dates, term_spans)

    # 4. Numeric digits with their optional unit.
    for match in _NUMBER_UNIT.finditer(without_terms):
        value = _canonical_value(normalize_digits(match.group("num")))
        if not value:
            continue
        unit = _canonical_unit(match.group("unit") or "")
        signals.add(Signal("number", value, unit))

    # 5. Persian number words only when they immediately qualify a known unit
    # or quantity marker (e.g. «پنجاه میلی‌گرم», «سه روز»). The exact value is
    # normalized, so it remains a hard signal and an unsupported value is still
    # detected even when the two sides use different number representations.
    for match in _NUMBER_WORD_UNIT.finditer(without_terms):
        number_value = _parse_number_words(match.group("num"))
        if number_value is None:
            continue
        unit = _canonical_unit(match.group("unit") or "")
        signals.add(Signal("number", str(number_value), unit))
    return frozenset(signals)

def _offset_preserving_structural_mask(text: str) -> str:
    """Mask layout numbers without changing offsets needed by local scrubbing."""
    normalized = normalize_digits(normalize_persian(text or "")).translate(_NUMBER_SPAN_FIXUPS)
    ranges = [
        match.span()
        for pattern in (_MARKDOWN_HEADING, _CHUNK_MARKER, _STRUCTURAL_NUMBER, _LIST_ORDINAL)
        for match in pattern.finditer(normalized)
    ]
    return _blanked(normalized, ranges)

def extract_number_occurrences(
    text: str, *, mask: bool = True
) -> tuple[SignalOccurrence, ...]:
    """Return exact numeric spans, including date and number-word forms.

    Matching uses the same canonical values and units as :func:`extract_signals`.
    The normalized text is length-preserving (character folding only), so spans
    map back to the original string and a scrubber can edit only the unsupported
    claim rather than deleting its whole sentence.
    """
    if not text:
        return ()
    working = (
        _offset_preserving_structural_mask(text)
        if mask
        else normalize_digits(normalize_persian(text)).translate(_NUMBER_SPAN_FIXUPS)
    )
    ranges: list[tuple[int, int]] = []
    for match in _URL.finditer(working):
        ranges.append(match.span())
    without_urls = _blanked(working, ranges)

    occurrences: list[SignalOccurrence] = []
    date_ranges: list[tuple[int, int]] = []
    for match in _DATE.finditer(without_urls):
        occurrences.append(
            SignalOccurrence(
                Signal("number", _canonical_date(match.group("date"))),
                match.start(), match.end(),
            )
        )
        date_ranges.append(match.span())
    without_dates = _blanked(without_urls, date_ranges)
    term_ranges: list[tuple[int, int]] = []
    for match in _LATIN_TOKEN.finditer(without_dates):
        token = match.group(0).strip(".-+")
        folded_token = token.casefold()
        if folded_token in _UNIT_TOKENS or folded_token in _LATIN_STOPWORDS:
            continue
        if len(folded_token) >= 2:
            term_ranges.append((match.start(), match.start() + len(token)))
    without_terms = _blanked(without_dates, term_ranges)

    for match in _NUMBER_UNIT.finditer(without_terms):
        value = _canonical_value(match.group("num"))
        unit = _canonical_unit(match.group("unit") or "")
        occurrences.append(
            SignalOccurrence(Signal("number", value, unit), match.start(), match.end())
        )
    for match in _NUMBER_WORD_UNIT.finditer(without_terms):
        number_value = _parse_number_words(match.group("num"))
        if number_value is None:
            continue
        unit = _canonical_unit(match.group("unit") or "")
        occurrences.append(
            SignalOccurrence(
                Signal("number", str(number_value), unit), match.start(), match.end()
            )
        )
    return tuple(sorted(occurrences, key=lambda item: (item.start, item.end)))

def extract_term_occurrences(text: str) -> tuple[SignalOccurrence, ...]:
    """Return the exact URL/Latin-term spans used by the signal audit.

    Offsets are measured in the original text. Persian letter normalization
    replaces characters one-for-one, so it does not shift the spans; URLs remain
    atomic and are not rescanned as terms.
    """
    if not text:
        return ()
    working = normalize_persian(text)
    url_occurrences: list[SignalOccurrence] = []
    url_ranges: list[tuple[int, int]] = []
    for start, end, raw in _iter_urls(working):
        url_occurrences.append(SignalOccurrence(Signal("url", raw.casefold()), start, end))
        url_ranges.append((start, end))
    without_urls = _blanked(working, url_ranges)
    occurrences = list(url_occurrences)
    for match in _LATIN_TOKEN.finditer(without_urls):
        token = match.group(0).strip(".-+")
        folded = token.casefold()
        if len(folded) < 2 or folded in _UNIT_TOKENS or folded in _LATIN_STOPWORDS:
            continue
        occurrences.append(
            SignalOccurrence(Signal("term", folded), match.start(), match.start() + len(token))
        )
    return tuple(sorted(occurrences, key=lambda item: (item.start, item.end)))

def _payload_strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if key in _METADATA_KEYS:
                continue
            yield from _payload_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _payload_strings(item)

def _payload_of(notes: object) -> object:
    """The note payload without non-prose metadata.

    ``note_mode`` and ``source_locators`` are producer/citation metadata rather
    than prose assertions, and a bare dataclass section (e.g. ``NoteSection``)
    is wrapped under ``sections`` so both text extraction and equivalence-slot
    checks inspect it identically to a full ``StructuredNotes`` payload.
    """
    if hasattr(notes, "to_payload"):
        payload: object = notes.to_payload()
    elif is_dataclass(notes) and not isinstance(notes, type):
        raw_dc = asdict(notes)
        payload = {"sections": [raw_dc]} if "sections" not in raw_dc and "heading" in raw_dc else raw_dc
    else:
        payload = notes
    if isinstance(payload, dict) and any(k in payload for k in _METADATA_KEYS):
        payload = {key: value for key, value in payload.items() if key not in _METADATA_KEYS}
    return payload

def _notes_text(notes: object) -> str:
    """All user-visible text of a note model, in one corpus."""
    return "\n".join(_payload_strings(_payload_of(notes)))

def _is_equivalence_paren(content: str) -> bool:
    """A parenthetical is an equivalence position only when it is term-like."""
    stripped = content.strip()
    if not stripped or any(char.isdigit() for char in stripped):
        return False
    return len(stripped.split()) <= _MAX_EQUIVALENT_WORDS

def _table_cells(table: object) -> Iterator[str]:
    for header in getattr(table, "headers", ()) or ():
        yield str(header)
    for row in getattr(table, "rows", ()) or ():
        for cell in row:
            yield str(cell)

def _collect_tokens(text: object, allowed: set[str]) -> None:
    for token in _LATIN_TOKEN.findall(str(text or "")):
        allowed.add(token.casefold())

def _collect_table(table: object, allowed: set[str]) -> None:
    if isinstance(table, dict):
        for header in table.get("headers") or ():
            _collect_tokens(header, allowed)
        for row in table.get("rows") or ():
            for cell in row if isinstance(row, (list, tuple)) else (row,):
                _collect_tokens(cell, allowed)
        return
    for cell in _table_cells(table):
        _collect_tokens(cell, allowed)

def _phrase_contains(text: str, phrase: str) -> bool:
    """Boundary-aware phrase matching after Persian/punctuation normalization."""
    if not text or not phrase:
        return False
    return bool(re.search(rf"(?<![\w]){re.escape(phrase)}(?![\w])", text, re.UNICODE))

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?؟…])\s+|\n{2,}")

_PERSIAN_STOPWORDS = frozenset(
    {
        "و", "در", "به", "از", "با", "بر", "برای", "که", "این", "آن", "های",
        "ها", "یک", "یا", "تا", "را", "هم", "می", "شود", "است", "بود", "شد",
        "شده", "می‌شود", "میشود", "می‌شوند", "میشوند", "می‌کند", "میکند",
        "می‌کنند", "میکنند", "کرد", "کند", "دارد", "داریم", "بین", "روی", "اگر",
        "اما", "نیز", "هر", "چه", "چون", "زیرا", "بنابراین", "پس", "ما", "شما",
        "آنها", "وی", "او", "من", "خود", "دیگر", "بسیار", "خیلی", "طور",
    }
)

_NORMALIZED_PERSIAN_STOPWORDS = frozenset(
    normalize_for_compare(word) for word in _PERSIAN_STOPWORDS
)

_PERSIAN_PLURAL_SUFFIXES = ("هایشان", "هایمان", "هایتان", "هایی", "های", "ها")

def _stem_content_word(word: str) -> str:
    """Fold common Persian plurals and English plural endings conservatively."""
    if any(0x0600 <= ord(char) <= 0x06FF for char in word):
        for suffix in _PERSIAN_PLURAL_SUFFIXES:
            if word.endswith(suffix) and len(word) > len(suffix) + 2:
                return word[:-len(suffix)]
        return word
    if len(word) > 5:
        if word.endswith("ies"):
            return word[:-3] + "y"
        if word.endswith("s") and not word.endswith(("ss", "us", "is")):
            return word[:-1]
    return word

def content_words(text: str) -> frozenset[str]:
    """Meaning-bearing words after Unicode, spacing and light inflection folding."""
    folded = normalize_for_compare(text or "")
    # Use an explicit unit boundary for number words, then compare the same
    # canonical number as a digit-form note. Other number words remain ordinary
    # prose so «یک» is not treated as an assertion by itself.
    for match in tuple(_NUMBER_WORD_UNIT.finditer(folded)):
        number = _parse_number_words(match.group("num"))
        if number is not None:
            folded = folded.replace(match.group(0), f" {number} ", 1)
    words = (_stem_content_word(word) for word in _CONTENT_WORD_TOKEN.findall(folded))
    return frozenset(
        word
        for word in words
        if word
        and word not in _NORMALIZED_PERSIAN_STOPWORDS
        and word not in _LATIN_STOPWORDS
    )

def split_sentences(text: str) -> tuple[str, ...]:
    """Deterministic sentence split for Persian prose and transcripts."""
    if not text:
        return ()
    parts = [part.strip() for part in _SENTENCE_SPLIT.split(text) if part and part.strip()]
    return tuple(part for part in parts if len(part) >= 12)

def _numbers(signals: Iterable[Signal]) -> tuple[Signal, ...]:
    return tuple(signal for signal in signals if signal.kind == "number")

def _terms(signals: Iterable[Signal]) -> tuple[Signal, ...]:
    return tuple(signal for signal in signals if signal.kind in ("term", "url"))

def _build_signal_lookup(signals: Iterable[Signal]) -> dict[tuple[str, str], tuple[Signal, ...]]:
    """Index signals by ``(kind, value)`` for O(1) compatibility lookups."""
    grouped: dict[tuple[str, str], list[Signal]] = {}
    for signal in signals:
        grouped.setdefault((signal.kind, signal.value), []).append(signal)
    return {key: tuple(items) for key, items in grouped.items()}

def _covers_lookup(
    signal: Signal, lookup: dict[tuple[str, str], tuple[Signal, ...]]
) -> bool:
    bucket = lookup.get((signal.kind, signal.value))
    if not bucket:
        return False
    if signal.kind != "number":
        return True
    return any(units_compatible(signal.unit, candidate.unit) for candidate in bucket)

_METADATA_KEYS: frozenset[str] = frozenset({"note_mode", "source_locators"})
