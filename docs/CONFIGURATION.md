# Configuration

Copy [`.env.example`](../.env.example) to `.env`; never commit credentials.
Process variables override the file. Restart after edits: settings load at
startup. Use `python -m gamas_bot --check` for offline configuration diagnostics.
See [Providers](PROVIDERS.md) for routing and [Operations](OPERATIONS.md) for
paths, retention and host sizing. The default database is `data/gamas_v3.db`;
set `DB_PATH` if an intentionally different database is required, and include
that path in backups.

## Public URL and the Mini App

Configure the Mini App launcher in BotFather's **Menu Button** settings, not
in the bot's inline keyboards.

| Setting | Meaning |
| --- | --- |
| `WEBAPP_URL` | Legacy deployment origin, accepted for compatibility. Setting it does not add a button to bot messages. |
| `BOT_USERNAME` | Bot username without the `@` (default `Gamas_bot`). The Mini App builds its invite, share, support and credit-purchase deep links from it. |

The Mini App is served by the same Passenger application at `/app`, so its
JSON calls are relative (`/api/v1/*`) and never carry a host or a credential.
Deployment steps are in [Mini App deployment](DEPLOY_MINIAPP.md).

## Subscription plans

`gamas_bot.billing.PAID_PLAN_SPECS` is the canonical six-plan catalog. Each
plan has explicit `PLAN_<hours>_ORIGINAL_PRICE_TOMAN` and
`PLAN_<hours>_PRICE_TOMAN` settings plus hours and 30-day validity; the latter
is the final price charged and frozen in the payment snapshot. Defaults are
listed in [Billing](BILLING.md). Prices are not calculated from the credit unit
or plan duration. No 50-hour plan code or configuration keys are defined;
that tier stays unavailable until both prices are confirmed. On full startup
sync, obsolete standard plans are marked inactive while custom plans, payments,
snapshots and balances are preserved; partial sync never retires unrelated
plans.

## Text-generation credentials

Only **Gemini**, **AvalAI** and **OpenRouter** are routable. Each needs its own
key (`GEMINI_API_KEY`, `AVALAI_API_KEY`, `OPENROUTER_API_KEY`); a missing key
skips that route. The models shipped with the code are Gemini
`gemini-3.5-flash-lite`, AvalAI `deepseek-v4.1-flash` and OpenRouter
`nvidia/nemotron-3.5-super-vl:free`. Override them with `GEMINI_MODEL`,
`AVALAI_MODEL` or `OPENROUTER_MODEL`; the two gateway bases are configurable too.
These defaults do not establish live availability or account entitlement.

The native Gemini 3.5 Flash-Lite GenerateContent request uses the documented
`contents`, `systemInstruction`, `generationConfig.maxOutputTokens` (clamped
to 65,536), `generationConfig.responseFormat.text` JSON MIME type/schema, and
`generationConfig.thinkingConfig.thinkingLevel` fields. The request omits
deprecated sampling parameters (`temperature`, `topP`, `topK`), `candidateCount`,
and prefilled `model` turns; local JSON and domain validation remain
authoritative if a provider rejects optional structured-output fields.
`NOTE_GEMINI_THINKING_LEVEL` accepts `minimal`, `low`, `medium` or `high`.
The legacy `NOTE_GEMINI_THINKING_BUDGET` variable is ignored with a names-only
deprecation warning if left in an old environment.

AvalAI (`deepseek-v4.1-flash`) sends OpenAI-compatible `/v1/chat/completions`
requests with `response_format` (`json_schema` with automatic downgrade to
`json_object` and prompt-only fallback), output clamping at 393,216 tokens,
and omits unverified reasoning-effort fields and `stream_options`.

OpenRouter (`nvidia/nemotron-3.5-super-vl:free`) sends OpenAI-compatible
`/api/v1/chat/completions` requests with output clamping at 131,072 tokens,
`json_object` on `:free` endpoints (avoiding 404 endpoint filtering),
`stream_options.include_usage`, optional `provider.sort="throughput"`, and
OpenRouter's unified `reasoning` object when `NOTE_REASONING_EFFORT` is set
(`{"enabled": false}` for `none`, or `{"effort": "<level>", "exclude": true}`).

`NOTE_PROVIDERS=avalai,gemini,openrouter` controls available providers, not an
escape from task policy: known tasks have fixed priorities and OpenRouter is
always last. `prefer_provider`/`NOTE_COMPILE_PROVIDER` cannot override them.
The v2 `NOTE_PROVIDER`/`NOTE_API_KEY`/`NOTE_BASE_URL`/`NOTE_MODEL` slot remains
compatible only as an approved provider. A recognized provider host is
classified as that provider, never duplicated; an explicit valid legacy slot
can append a provider omitted from `NOTE_PROVIDERS`. Clear that slot as well
when disabling a provider. Arbitrary generic text providers are not supported.
Removed credentials and unsupported slots are ignored from **both** `.env`
and the process environment, with names-only warnings rather than startup
failure. Their keys are never lent to an approved provider.

## Conservative operational defaults

| Setting | Default |
| --- | --- |
| `NOTE_CONTEXT_TOKENS` / `NOTE_CHUNK_CHARS` / `NOTE_PACK_TARGET_CHARS` / `NOTE_MAX_OUTPUT_TOKENS` | 262144 / 64000 / 20000 / 65536 |
| `NOTE_REQUEST_TIMEOUT_SECONDS` / `NOTE_TTFB_TIMEOUT_SECONDS` | 1200 / 60 |
| `NOTE_CONCURRENCY` | 3 |
| `LLM_PRIMARY_MAX_IN_FLIGHT` / `LLM_FALLBACK_MAX_IN_FLIGHT` | 3 / 1 |
| `AVALAI_RPM_LIMIT` / `AVALAI_TPM_LIMIT` / `AVALAI_MAX_IN_FLIGHT` | 35 / 750000 / 3 |
| `OPENROUTER_RPM_LIMIT` / `OPENROUTER_RPD_LIMIT` / `OPENROUTER_MAX_IN_FLIGHT` | 10 / 15 / 1 |
| `GEMINI_RPM_LIMIT` / `GEMINI_TPM_LIMIT` / `GEMINI_RPD_LIMIT` / `GEMINI_MAX_IN_FLIGHT` | 0 / 0 / 0 / 1 |
| `NOTE_STRUCTURED_OUTPUT` / `NOTE_STRICT_GROUNDING` / `NOTE_QUALITY_GATE` | 1 / false / repair |
| `NOTE_PDF_ENGINE` | typst |
| `NOTE_MAX_REPAIR_ATTEMPTS` / `NOTE_ENABLE_DETERMINISTIC_FALLBACK` | -1 / true |
| `NOTE_MAX_REPAIR_ROUNDS` | 1 (one verify/repair/verify cycle; max 8) |
| `NOTE_COMPILE` / `NOTE_PROGRESSIVE_BOOKLET` | false / false |
| `NOTE_LLM_PLANNER` | true |
| `NOTE_UNKNOWN_MODEL_CONTEXT_TOKENS` / `NOTE_UNKNOWN_MODEL_MAX_OUTPUT_TOKENS` | 32768 / 4096 |
| `NOTE_CAPACITY_SAFETY_TOKENS` | 512 |
| `NOTE_COMPILE_MAX_OUTPUT_TOKENS` / `NOTE_REPAIR_MAX_OUTPUT_TOKENS` | 0 / 0 (inherit the generation ceiling) |
| `NOTE_HEDGE_AFTER_SECONDS` | 0 (legacy knob; dispatch never hedges even if nonzero) |

Zero quota values mean no configured application cap, **not** unlimited
provider capacity. Set Gemini limits from the actual AI Studio project before
deployment. The effective concurrent limit is the smaller of the provider and
primary/fallback-role caps. `LLM_TOKEN_ESTIMATION_CHARS_PER_TOKEN=1.5` controls
conservative input estimation; the full requested output budget is reserved
as well. Do not inflate operating budgets to match reference model windows.
The booklet map uses plan topics as its primary units. It subdivides only
oversized units, preserving whole blocks and sentence boundaries where
possible. `NOTE_CHUNK_CHARS` is still an operator transport ceiling, not a
chunking target; set it to `0` to use only the provider-derived input ceiling.
The packing target and provider context/output budgets still apply. Input allowances subtract the system prompt, request framing,
wire schema, model/task output reserve, and safety margin. The native Gemini
route checks its prompt with Google's `countTokens`; private proxies and other
routes use the conservative configurable estimate. Unknown model IDs use the
configurable ceilings above, not the provider default model's advertised size.
`NOTE_COMPILE=true` opts into synthesis after deterministic merge and a local
preflight. The editorial request is only sent when deterministic checks find a
coverage gap, duplicate, conflicting merge, bad title or plan-order problem;
otherwise the merged draft stays untouched. It edits the merged draft, not the
raw source. Final verification and the bounded repair pass run on the retained
draft after synthesis.
`NOTE_COMPILE_MAX_CHARS=0` derives the synthesis request ceiling from the routed
context/output budgets; a positive ceiling can only lower it. Large drafts use
whole-section topic groups, chapter outlines and a final complete ID manifest.
The editor allows at most 24 calls per booklet (provider failover is separately
bounded). An unfit section or outline stays intact and an attempted but
incomplete synthesis is recorded as recovered. By default (`NOTE_STRICT_GROUNDING=false`),
the bot operates in direct scientific booklet mode — preserving academic Persian
rewriting, labeled non-factual clarification, English scientific terms, and
source-supported tables, emphasis, and Q&A. Section writers do not send the raw
text of other topics. The direct-mode writer rejects unsupported measurements
and checks scoped measurements and source references before delivery. Strict
mode (`NOTE_STRICT_GROUNDING=true`) also gates unsupported prose/terminology.
With `NOTE_QUALITY_GATE=repair`, strict mode may make at most two small
`BOOKLET_VERIFY` requests for unresolved claim-to-source comparisons. `warn`
turns off both semantic verification calls and node repairs, not deterministic
checks. Ambiguities left unresolved remain findings, not approvals.

`NOTE_MAX_REPAIR_ATTEMPTS` caps repairs across the booklet when positive;
the default `-1` visits every identified node once, while `0` disables repair.
Each node gets at most one request even when it has multiple issues, and a full
verification follows changed output. This can increase provider usage on large
or defective booklets. `NOTE_COMPLETENESS_FILL=true` (the default) enables the same
coverage repairs in direct mode; set it to `false` to disable them. It is not a
separate quota or full-booklet fill pass. Rejected
repairs leave verified material intact, and omitted facts are reported as a safe
partial result. With `NOTE_ENABLE_DETERMINISTIC_FALLBACK=true`, unusable nodes can
recover from their local source. `NOTE_PDF_ENGINE` chooses the primary graphical
PDF renderer (`typst` by default, with automatic ReportLab fallback).

`NOTE_MAX_REPAIR_ROUNDS` is the number of **verify/repair/verify cycles** the
booklet pipeline may run. Each cycle repairs every currently actionable gap —
it never handles only the first few. The default `1` is the historical
single-pass behaviour (one repair pass, then a final verification), so provider
usage is unchanged. Raise it (max `8`) when residual gaps are common; each
extra round costs provider calls. The hard safety limit is
`booklet_verification.MAX_REPAIR_ROUNDS`. If gaps remain after the rounds are
exhausted, the pipeline fails explicitly instead of delivering an apparently
complete booklet.

### Limit classes

Not every `*_CHARS` / `*_TOKENS` setting means the same thing. The canonical
taxonomy is documented in [BOOKLET_PIPELINE.md](BOOKLET_PIPELINE.md#4-the-limit-taxonomy)
and is readable at runtime:

```python
from gamas_bot.booklet.limits import classify_limit
classify_limit("note_chunk_chars")   # "REQUEST"
```

| Class | Meaning | May it truncate the canonical source? |
| --- | --- | --- |
| **SOURCE LIMIT** | a limit on the canonical source itself | **never** |
| **MODEL REQUEST LIMIT** | what one model request may carry | no — chunk instead |
| **MODEL OUTPUT LIMIT** | what one model response may produce | no |
| **INTERNAL PACKING LIMIT** | internal merge/split bookkeeping | no |
| **DELIVERY LIMIT** | artifacts handed to the user or storage | no |
| **UI LIMIT** | a presentation surface | no |

The canonical source has **no** character limit. `NOTE_CHUNK_CHARS` is a
MODEL REQUEST limit: it bounds one request, and a longer source is chunked
deterministically so every part is still processed.


`NOTE_LLM_PLANNER=true` (default) generates a validated global outline before
section writing. Source ranges are sent in full, split on provider overflow and
merged hierarchically. Every outline must cover its source range IDs exactly
once and in order; invalid output fails the stage. The canonical deterministic
plan remains the authority for source ranges, and writers receive original
source text plus relevant outline orientation. The outline is kept in the
caller-owned section checkpoint when checkpoints are used. `false` retains the
legacy deterministic-only path for compatibility; it does not provide the
global-outline stage. An outline is model output, not proof of semantic
completeness. A merge that cannot fit fails explicitly rather than truncating.

The Global Outline is an explicit pipeline stage with an authoritative
artifact and an explicit Coverage Map; see
[BOOKLET_PIPELINE.md §2.4](BOOKLET_PIPELINE.md#24-global-outline--an-explicit-authoritative-stage).

## Interactive HTML review sheet

The review sheet adds **no environment variables**. It reuses the note-provider
settings (`NOTE_*`, the provider chain and the allowlists), and its one planning
call follows the same timeouts and provider failover. Its 30-minute duration is
a default of the renderer and planner API, not a deployment setting.

## Learning validation

Generated quizzes require a nonempty source and valid `medium`/`hard`
difficulty by default, matching `QUIZ_SCHEMA` and the strict learning caller.
Persian/English aliases are normalized; wrong types, empty/missing tags and
unrecognized difficulty labels are rejected. Explicit `require_source=False`/`require_difficulty=False` are legacy-reader
options, not production generation defaults; they do not relax question/option
validation. Finite numeric locators remain compatible; NaN/Infinity do not.
