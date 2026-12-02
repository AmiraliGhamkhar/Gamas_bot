# Gamas Bot architecture

This document describes the current Python service, SQLite storage, Passenger
WSGI application and React Mini App. The implementation is authoritative; the
linked guides hold the detailed API, schema and booklet contracts.

## Runtime entry points

| Entry point | What it starts |
| --- | --- |
| `python -m gamas_bot` / `gamas-bot` | The long-running Telethon bot. It loads settings, validates them, configures logging, acquires the per-session instance lock, constructs `GamasBot`, and starts its workers. |
| `python -m gamas_bot --check` | Offline configuration, dependency, lock-status and media-worker checks; it does not contact Telegram or AI providers and does not open/migrate the database. |
| `scripts/ensure_running.py` | Start/status/stop/restart watchdog used by cron or Task Scheduler. It starts the bot as a child and uses the same configuration and session lock. |
| `passenger_wsgi.application` | WSGI application: `/app/*` serves the built SPA, `/api/*` serves the JSON API, and `/` plus `/health` query/start the bot watchdog. |

The bot and Passenger are separate processes. They share the configured SQLite
database and files under the private project data directory; Passenger does not
run the Telethon event loop. Deployment and health-check behavior are in
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## Components and responsibilities

- **Telegram orchestration — `gamas_bot/bot.py` and `bot_*.py`.** `GamasBot`
  wires upload handlers, mixins, collaborators, admission, wallet, support,
  learning, document/Office flows and admin workflows. `bot_jobs.py` coordinates
  queued media and presentation jobs; it does not own the booklet algorithm.
- **Admission and execution — `intake.py`, `jobs.py`, `capacity.py`,
  `progress.py`, `telegram_transfer.py`.** These classify uploads, enforce
  per-user/global limits, reserve resources, track job stages and bound Telegram
  file transfers. Job and billing state is stored through database repositories.
- **Media and speech — `media.py`, `media_worker.py`, `presentations.py`,
  `stt.py`.** Media decoding/encoding runs in a bounded child process using
  PyAV; the application does not require a system `ffmpeg` executable. The STT
  router speaks to configured speech services. PowerPoint narration is aligned
  with slide content by the presentation path.
- **Document ingestion — `doc_extract.py`, `document_model.py`,
  `semantic_segments.py`.** PDF/DOCX/PPTX text is extracted and normalized into
  source-aware blocks/ranges for downstream booklet and quiz workflows. It is
  not OCR: image-only/scanned pages are not read as text.
- **LLM transport — `llm.py`, `llm_profiles.py`, `llm_quota.py`,
  `protocols.py`.** One dispatcher applies task policy, provider capacity and
  quota accounting. Approved note routes are Gemini, AvalAI and OpenRouter;
  the latter two share an OpenAI-compatible request dialect. Ambiguous request
  outcomes stop automatic retry/failover to avoid duplicate generation.
- **Booklet generation — `booklet/`, `notes.py`, `notes_evidence.py`.**
  `booklet.pipeline.generate()` orchestrates planning, topic-level writing,
  merge and verification. `finalize()` is the render boundary. `bot_jobs.py`
  calls the pipeline through its injected collaborator, then stores validated
  Word/PDF/review-sheet artifacts and presents download actions. The exact
  stages and invariants live in [docs/BOOKLET_PIPELINE.md](docs/BOOKLET_PIPELINE.md).
- **Rendering — `document/`, `docx_export.py`, `notes_pdf.py`,
  `review_sheet_html.py`, `learning_html.py`, `office.py`, `pdf_export.py`.**
  These turn validated domain data into user-facing artifacts; they do not
  decide provider routing or billing.
- **Persistence — `db.py` plus `db_core.py` and `db_*` repositories.** One
  SQLite database uses WAL, numbered `migrations/v3/`, serialized write
  transactions and a query-only reporting connection. `db.py` is the facade;
  core connection/migration code and domain queries are split across facets.
- **Mini App API — `webapp_api.py`, `telegram_auth.py`, `study_storage.py`.**
  A standard-library WSGI handler validates Telegram `initData`, scopes reads
  and mutations to that user, and serves private assets. The route contract is
  in [API_CONTRACT.md](API_CONTRACT.md).
- **Mini App — `miniapp/`.** React/TypeScript/Vite builds a static bundle under
  `/app/`. `miniapp/src/App.tsx` owns local tab state (there is no URL router):
  it opens on **مرور**, then exposes **مرور · کتابخانه · اکسپلور · حساب من**
  in the bottom navigation. Tabs mount on first visit and remain hidden when
  inactive. A Study Pack's Review action switches to Review with that pack
  selected. Billing and referral actions live in the Account tab's wallet
  sheet; purchase actions deep-link to the bot rather than processing payments
  in the browser. Feature behavior is summarized in
  [docs/FEATURES.md](docs/FEATURES.md); visual rules
  are in [miniapp/DESIGN.md](miniapp/DESIGN.md).

### Mini App API and Telegram communication

`miniapp/src/api.ts` is the single fetch gateway. Production requests use
relative same-origin `/api/v1/*` paths and include the Telegram SDK's raw
`initData` in `X-Telegram-Init-Data`; the WSGI API verifies it server-side,
derives the user identity and enforces ownership. Client-side Telegram user
metadata is for display only, never authorization. Authenticated asset downloads
also use `fetch` with that header, then save the response as a browser `Blob`;
they are not unauthenticated direct links. The API contract documents the exact
account, library, Review, Explore and reward routes and payloads
([API_CONTRACT.md](API_CONTRACT.md)).

`miniapp/index.html` loads Telegram's Web App SDK from `telegram.org`; an
optional self-hosted `/app/telegram-web-app.js` copy is used if the remote script
fails. `miniapp/src/lib/telegram.ts` calls supported Web App lifecycle, theme,
link and haptic APIs defensively. Without usable Telegram `initData`, the app
never collects credentials: a normal browser is directed to open it in Telegram,
while an in-Telegram SDK-loading failure gets a retry message. In development,
Vite proxies `/api` from its server to `127.0.0.1:8000`; the browser still makes
relative requests. The development client may accept a signed `?initData=`
value, but the server still verifies its signature and production builds do not
use this override. Build and deployment steps are in
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md); frontend tests use mocked `fetch` and
are documented in [docs/TESTING.md](docs/TESTING.md).

## Main data flows

### Media submission

```text
Telegram upload
  → ownership/membership and resource admission
  → submission + credit hold (when the source is billable)
  → bounded download and PyAV media worker
  → configured STT route(s)
  → transcript persisted and measured-duration hold settled
  → optional notes/booklet generation and finalization
  → validated artifacts persisted; result message offers downloads
```

A later note/render/notification failure does not erase a stored transcript or
reverse a settled transcription charge. The job layer records partial/failure
state and leaves the available outputs retrievable.

Booklet recovery is deliberately stage-scoped: source-derived outline fallback,
source-copy section recovery, baseline-preserving editorial failure, and
bounded targeted repair are distinct outcomes. Only typed provider/transport
errors and stage-validated response failures can activate those recoveries;
unknown exceptions and cancellation propagate. `RECOVERED`/`DEGRADED` outputs
are never promoted to `VERIFIED`, incomplete source partitions fail closed,
and section checkpoints retain completed work for resume. Renderer errors are
reported as output failures (PDF's ReportLab path is the only renderer fallback).
See [the booklet failure policy](docs/BOOKLET_PIPELINE.md#9-failure-behaviour-and-recovery-policy)
and [operational triage](docs/OPERATIONS.md#booklet-failure-triage).

### Document and Office workflows

PDF/DOCX/PPTX uploads are extracted as text and associated with the owning
user's document/library records; no media transcription charge applies. The
user may request notes, quizzes or supported exports. Free Office accepts its
own text/file inputs and produces selected Word, Excel, PowerPoint or PDF
outputs. Its provider costs, if any, are operator costs rather than user credit.

### Study Packs, Review and Explore

The job/document workflows create or ensure one Study Pack per source. Study
Assets reference existing transcript, document-text or artifact storage rather
than copying the bytes. Private Review questions are attached to the quiz
session and, where resolvable, the source pack. Publishing a Review question
creates a separate moderated Explore-bank record; public Explore interactions
and reward points use separate tables/ledgers. The Mini App accesses these
features only through the authenticated API.

### Billing and rewards

Usage credit is an append-only, lot-aware seconds ledger. Reward points use a
separate ledger; a successful redemption transaction is the bridge that spends
points and creates a credit lot. Provider attempts, educational engagement and
local file exports do not directly rewrite either ledger. See
[DATABASE_DESIGN.md](DATABASE_DESIGN.md) and [docs/BILLING.md](docs/BILLING.md).

## Deployment boundary and authority

There is no message broker, external database, web framework or system media
binary in the supported deployment. Runtime dependencies are declared in
`pyproject.toml`; `requirements.txt` is generated from it. The bot, WSGI API,
Mini App, SQLite schema and operational behavior have separate detailed
contracts, linked above and from the [documentation index](docs/README.md).
