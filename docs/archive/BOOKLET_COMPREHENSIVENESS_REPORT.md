# Booklet comprehensiveness — why sections read as summaries, and what changed

> **Archived material — not current documentation.** This file records an earlier
> checkout or deployment procedure. Commands, settings, module names and
> behavior may be obsolete. Use the [current documentation index](../README.md)
> and [current deployment guide](../DEPLOYMENT.md) for live instructions.


Status: implemented on `arena/995e34c6-gamas-bot`. This note records the audit, the
exact prompt/contract changes, the generation-side behaviour that was *not* changed,
and the validation that was actually run. Everything below is repo state, not a plan.

## 1. Root causes

The pipeline processes every source character (range invariant, split-on-overflow,
per-unit writer, deterministic merge, verify + repair). The loss was not in
*coverage*, it was in the **writing contract**: several instructions asked the model
to be brief about content, and nothing in the same request asked for the educational
content that had to survive.

| # | Site | Instruction | Effect |
| --- | --- | --- | --- |
| 1 | `_prompt_block.py` clause ۶-۳ | «summary را در یک یا دو جمله نگه دارید» | A hard length cap on the request's headline artifact. Nothing scoped it to `summary`, so it read as the target length for the section. Strongest single cause. |
| 2 | `_prompt_block.py` اصل ۲ + ۲-۱ | «فشرده‌سازی در بیان…»، «فشرده‌سازی: در بیان، نه در محتوا» | Correct intent, wrong salience: the section heading and the operative verb were *compression*. The only counterweight was a general "don't delete important material". |
| 3 | `_prompt_block.py` ۱-۱ | «توضیح علمیِ مختصر و دقیق… بدون زیاده‌گویی» | Told the model to *expand* with a "concise" explanation, i.e. to expand up to the shortest acceptable form. |
| 4 | JSON shape comments | `summary: "خلاصهٔ جامع و کتابی"`, `formulas … توضیح کوتاه متغیرها`, `glossary … تعریف کوتاه و دقیق`, `review_questions "پرسش مروری کوتاه"` | Per-field brevity cues in the shape the model copies verbatim. |
| 5 | `COVERAGE_FILL_RULES` | «به صورت یک بخش کوتاه» | The repair pass for a *missing* unit was told to write it briefly — the one place where completeness matters most. |
| 6 | `SECTION_WRITER_RULES` | «فقط بُعدی را بنویس که متن همین بخش پشتیبانی می‌کند» | Only the negative half of the rule existed; nothing made an evidenced dimension mandatory. |
| 7 | `_EDIT_SYSTEM_PROMPT`, `COMPILE_SYSTEM_PROMPT` | "don't remove …" lists, no anti-condensation rule | A model asked to "edit structure" could still tighten prose; no statement that the output must not shrink beyond deduplication. |
| 8 | `booklet_outline._OUTLINE_SYSTEM` | `description: "محتوای لازم"` | The authoritative plan's content contract was a generic placeholder, so the writer's `expected_content` could say nothing. Declared-but-unproven dimensions were dropped silently by `outline_to_plan`. |
| 9 | `booklet_verification._correction` / `_REPAIR_PROMPT` | "Add only the missing evidence-backed content" | A missing unit could be repaired with a single line and still pass `_improves_node`. |

Not causes (verified): `_bounded_text` no longer truncates (`MAX_TEXT_CHARS` is a
logging threshold only); generation units are already bounded by
`note_chunk_chars` / `note_pack_target_chars` + `source.fit` + `MAX_CONTEXT_SPLITS`;
`output_tokens` are not the binding limit (`DEFAULT_NOTE_MAX_OUTPUT_TOKENS=65536`).

## 2. Prompts changed (all Persian, wording only — no new response fields)

* `_BOOKLET_AGENT_RULES` (`gamas_bot/_prompt_block.py`)
  * new preamble block **«قرارداد کامل‌بودن»**: which kinds of content must survive,
    that only verbatim repetition / filler may be removed, that no fixed
    source-to-output ratio exists, that a long section is split into continuous
    sub-sections, and that `must_preserve` / `dimensions_if_evidenced` in the request
    are a *minimum obligation*.
  * new clause **۱-۵** restating the booklet-vs-summary distinction per section.
  * **۱-۱** "توضیح علمیِ مختصر" → "توضیح علمیِ دقیق و کامل"; "زیاده‌گویی" →
    "تکرار یا زیاده‌گوییِ بی‌افزوده".
  * **اصل ۲** heading "فشرده‌سازی در بیان…" → "پرهیز از حشو و تکرار…"; **۲-۱**
    "فشرده‌سازی: در بیان، نه در محتوا" → "حذف حشو، نه حذف محتوا", plus an explicit
    statement that educational content is never shortened to make the output smaller.
  * **۶-۳**: the one-or-two-sentence cap removed and replaced by new **۶-۳-۱**, which
    scopes the 2–4 sentence limit to `summary` *only* and names the fields it must
    never touch (`paragraphs`, `bullets`, `definitions`, `examples`, `steps`,
    `formulas`, tables).
  * JSON shape comments: `summary`, `heading`, `formulas`, `review_questions`,
    `glossary` no longer ask for brevity.
  * `SECTION_WRITER_RULES`: an evidenced dimension "باید در بخش نوشته شود";
    "کوتاه‌کردنِ خروجی هرگز دلیلِ حذف نیست"; split-not-delete for oversized material.
  * `COVERAGE_FILL_RULES`: fill writes the unit as a "بخش کامل" with all of its
    educational information; only verbatim repetition may go.
  * `_EDIT_SYSTEM_PROMPT` / `COMPILE_SYSTEM_PROMPT`: the editorial pass is explicitly
    *not* summarisation and must not shrink the draft beyond removed repetition.
* `gamas_bot/booklet_outline.py::_OUTLINE_SYSTEM`: the outline is the per-section
  completeness contract; no topic may be dropped or merged away for brevity;
  `description` must list the concepts/dimensions of its source range instead of
  "محتوای لازم"; `required_dimensions` = dimensions the range actually evidences.
* `gamas_bot/booklet_verification.py`: `_REPAIR_PROMPT` is not a summary pass and must
  restore a missing topic in full; `_correction("missing_*")` now asks for the full
  evidence-backed content "not a one-line summary".

## 3. Generation logic changed

Only one code change, and it is a request-metadata change, not a new stage:

* `notes._section_prompt_metadata` now adds the plan's `required_dimensions` to
  `must_preserve["dimensions"]` (unioned across packed topics), so the writer receives
  the evidenced dimensions as an obligation next to `terms` and `numbers`. This is the
  scoped, inspectable counterpart of the prompt rule — no schema change, no new field
  on the wire, no extra request.

Deliberately **not** changed: provider routing, output-token budgets, chunk sizes,
`note_pack_target_chars`, the outline/plan/merge/verify/repair stages, the response
schema, and the range invariant. No compression ratio of any kind was introduced.

## 4. Before / after

Prompt (the decisive clause):

```text
# before
۶-۳) … glossary و learning_objectives را فقط از همین بخش استخراج کنید؛
     summary را در یک یا دو جمله نگه دارید؛ …

# after
۶-۳) … فقط از همین بخش استخراج کنید؛ در نبود پشتوانه، آرایه‌ها را خالی بگذارید …
۶-۳-۱) summary یک قلمِ جدا و فشرده از بدنهٔ بخش است: دو تا چهار جمله … این
     محدودیتِ طول فقط برای همین قلم است و هرگز به بدنهٔ بخش، paragraphs، bullets،
     definitions، examples، steps، formulas یا جداول تعمیم داده نمی‌شود؛ آن‌ها را
     کامل و بدون کوتاه‌سازی بنویسید.
```

Writer request (new key inside the existing metadata line):

```json
"must_preserve": {"terms": ["Metformin"], "numbers": ["500 mg"], "dimensions": ["definitions", "mechanism", "exam_pitfalls"]}
```

Observable effect, measured with the existing deterministic evidence layer
(`tests/test_booklet_comprehensiveness.py`), same two-topic source:

| Answer shape | term coverage | number coverage | detail dimension | semantic dimension |
| --- | --- | --- | --- | --- |
| summary-shaped ("موضوع مهمی است که بررسی می‌شود") | 0.0 | 0.0 | incomplete | incomplete |
| comprehensive (definition + mechanism + example + exception + values) | 1.0 | 1.0 | complete | complete |

Unit control (same test file): one 40-sentence topic is split into several bounded,
contiguous child requests whose ranges concatenate back to the exact source; a short
one-topic lesson stays one single-part request with the body sent once.

## 5. Files changed

* `gamas_bot/_prompt_block.py` — agent contract, section-writer rules, fill rules,
  editorial/compile prompts, JSON shape comments.
* `gamas_bot/booklet_outline.py` — `_OUTLINE_SYSTEM`.
* `gamas_bot/booklet_verification.py` — repair prompt and `_correction`.
* `gamas_bot/notes.py` — `_section_prompt_metadata` (dimensions obligation).
* `tests/test_booklet_comprehensiveness.py` — new regression suite (18 tests).
* `tests/test_notes.py` — two prompt-text assertions updated to the new clauses.
* `docs/BOOKLET_PIPELINE.md` §2.7 (+ test table), `docs/CHANGELOG.md`.

## 6. Tests executed

```bash
python -m pytest tests/test_booklet_comprehensiveness.py -q                 # 18 passed
python -m pytest tests/test_notes.py tests/test_content_loss_prevention.py \
                 tests/test_section_writer.py tests/test_booklet_outline.py \
                 tests/test_outline_authoritative.py -q                     # 179 passed, 1 pre-existing failure
python -m pytest tests/test_config_consistency.py tests/test_booklet_cost_efficiency.py \
                 tests/test_booklet_packing_and_resilience.py \
                 tests/test_provider_contracts_and_quality.py -q            # 72 passed
python -m pytest -q                                                        # 2505 passed, 15 pre-existing failures
ruff check gamas_bot/ tests/test_booklet_comprehensiveness.py              # clean
python -m mypy gamas_bot/_prompt_block.py gamas_bot/booklet_outline.py \
               gamas_bot/booklet_verification.py                          # 1 pre-existing error (notes.py:2035)
```

## 7. Remaining risks

* **Prompt-level, not a guarantee.** The contract is stronger and now reinforced by
  `must_preserve.dimensions`, but a model can still under-write a section. What
  catches it remains deterministic: `missing_dimension` / `missing_term` /
  `missing_number` findings, the repair pass (now told to restore in full) and the
  completeness dimensions. None of these is a proof of semantic completeness.
* **Longer booklets.** Removing the brevity cues legitimately increases output for
  dense sources. Cost is bounded by the existing packing/chunk budget, not by a new
  ratio; a very dense source can now take more output tokens per request than before.
* **Historical repair-round setting (superseded).** At the time of this report,
  repair used `note_max_repair_attempts` / `MAX_REPAIR_ROUNDS`. The current
  implementation removes those overlapping limits and uses only
  `NOTE_REPAIR_BUDGET` (hard-capped at eight calls per booklet); see the active
  [pipeline guide](../BOOKLET_PIPELINE.md#5-repair-budget-and-call-accounting).
  A section with multiple defects still receives one targeted request, and
  unresolved findings remain reported when the cap is reached.
* **Declared dimensions still need source support.** `outline_to_plan` keeps only
  dimensions whose mapped field is non-empty; a dimension the outline declares but the
  source does not evidence is intentionally *not* forced into the request.
* **Editorial pass remains opt-in and edit-only** (`NOTE_COMPILE=false` by default):
  the anti-condensation rule protects it when enabled, but it cannot recover content
  the writer never produced.
* 15 full-suite failures (Typst/PDF visual QA, rendering contract, narrow-window
  presentation) are pre-existing and reproduce with these changes stashed.
