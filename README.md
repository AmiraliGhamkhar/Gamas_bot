# Gamas Bot

Gamas Bot is a Persian-first Telegram study assistant. It transcribes supported
audio/video and PowerPoint presentations, extracts text from study documents,
and turns source material into study notes, quizzes and Office files. A React
Mini App provides a user's library, private question review, a public Explore
feed and account views.

## Inputs and outputs

- **Audio and video:** Telegram voice messages and audio/video files supported
  by the intake layer (including AAC, FLAC, M4A, MP3, OGG/Opus, WAV, MP4, MKV,
  MOV, WebM and other listed containers). PyAV decodes media in a bounded worker;
  no system `ffmpeg` executable is required.
- **Study documents:** PDF, DOCX and PPTX text extraction. Legacy PowerPoint
  `.ppt`, `.pps` and `.pot` files are converted before extraction. Scanned or
  image-only PDFs are not OCRed.
- **Text/Office input:** pasted text and `.txt`, `.md`, `.markdown`, `.csv` or
  `.tsv` files in the Free Office workflow. PowerPoint presentations can also
  enter the narration/transcription workflow.

Depending on the input and successful processing stages, Telegram can deliver
transcript/key-point text, source-grounded booklet PDF and editable Word
(DOCX), an optional standalone interactive HTML review sheet, and quizzes from
the submitted material. Free Office can produce DOCX, XLSX, PPTX or PDF. A
transcript is retained when optional note generation or rendering fails; see
[Features](docs/FEATURES.md) for the user-facing workflow details.

## Backend architecture

The Telegram bot is an asynchronous Telethon process. Uploads pass through
ownership and resource checks into bounded jobs; media decoding/encoding runs
in a child worker, while STT and LLM calls use configured provider routes.
SQLite (WAL mode, accessed through async repositories and versioned migrations)
stores users, submissions, transcripts, Study Packs, assets, quizzes and
billing/reward records.

The booklet pipeline is a separate package, not the job queue itself. It builds
and validates a source-derived plan, segments and budgets requests for the
selected providers, generates sections, merges them deterministically, checks
coverage and evidence, applies bounded targeted repair when needed, then
finalizes and renders validated artifacts. Incomplete safe results are reported
as partial instead of being described as complete. See the canonical
[booklet pipeline guide](docs/BOOKLET_PIPELINE.md).

## Telegram Mini App

The Mini App is a React/TypeScript application built with Vite as a static SPA
under `/app/`. Passenger serves it alongside the same-origin JSON API; the API
validates Telegram `initData`, enforces user ownership and serves private assets.
The visible tabs are **مرور · کتابخانه · اکسپلور · حساب من**. Purchases continue
in the bot; the Mini App does not process payments in the browser. See
[Architecture](ARCHITECTURE.md), the [API contract](API_CONTRACT.md) and
[Mini App design](miniapp/DESIGN.md).

## Providers

Text generation supports **Gemini**, **AvalAI** and **OpenRouter**. Speech
recognition is a separate route chain supporting **Speechmatics**, **Deepgram**
and an explicitly configured OpenAI-compatible transcription endpoint. Exact
variable names, defaults and provider order are in [`.env.example`](.env.example);
routing, quotas and fallback behavior are in [Providers](docs/PROVIDERS.md).

## Install and run locally

Python **3.11 or later** is required. From the repository root:

```bash
python -m venv .venv
source .venv/bin/activate             # PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install -e '.[dev]'
cp .env.example .env                  # PowerShell: Copy-Item .env.example .env
```

Edit `.env` with the Telegram bot token, Telegram API ID/hash, numeric admin
IDs and at least one STT provider key. Add a supported LLM provider key to
enable provider-generated notes. Keep `.env` private and do not commit it.
`--check` validates configuration and local dependencies without contacting
Telegram or AI providers; then start the bot:

```bash
python -m gamas_bot --check
python -m gamas_bot
```

The bot entry point is `gamas_bot/__main__.py`; the development workflow and
maintainer conventions are in [Development](docs/DEVELOPMENT.md) and
[AGENTS.md](AGENTS.md).

## Testing and validation

Run the Python suites from the repository root:

```bash
python -m pytest -q
python -m unittest discover -s tests -q
python -m gamas_bot.media_worker check
```

Run the Mini App checks from `miniapp/`:

```bash
npm ci
npm test
npm run build
```

`--check` is offline; the local suites do not establish live provider
availability. See [Testing](docs/TESTING.md) for CI gates, focused suites and
migration checks.

## Deployment

The bot and the Passenger WSGI application are separate processes and can share
the same host and SQLite data directory. The bot is supervised by cron or
Windows Task Scheduler. Passenger serves the Mini App and API; production Mini
App deployment requires building and placing `miniapp/dist/` in the repository
before restarting the WSGI app. The deployment guide covers cPanel/Passenger
and Windows bot setup; routine updates, backups, monitoring and host sizing are
in [Operations](docs/OPERATIONS.md).

## Documentation

Start at the [documentation index](docs/README.md). Key references:

- [Architecture and data flow](ARCHITECTURE.md) · [Database design](DATABASE_DESIGN.md)
- [Configuration](docs/CONFIGURATION.md) · [Deployment](docs/DEPLOYMENT.md)
- [API contract](API_CONTRACT.md) · [Security](docs/SECURITY.md)
- [Features](docs/FEATURES.md) · [Billing](docs/BILLING.md) · [Admin](docs/ADMIN.md)
