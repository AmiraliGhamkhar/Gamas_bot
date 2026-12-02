# Operations

One instance per token/session. Paths below are defaults; add your own paths to
the backup commands if you changed them.

## Start and stop

**Windows PowerShell**

```powershell
.\.venv\Scripts\python.exe scripts\ensure_running.py start
.\.venv\Scripts\python.exe scripts\ensure_running.py status
.\.venv\Scripts\python.exe scripts\ensure_running.py stop
```

**cPanel**

```bash
python scripts/ensure_running.py start
python scripts/ensure_running.py status
python scripts/ensure_running.py stop
```

Foreground mode (`python -m gamas_bot`) stops with **Ctrl+C**; wait for the
shutdown to finish. Before maintenance, disable the cron job / scheduled task
(and any uptime monitor pointing at `passenger_wsgi.py`), otherwise the watchdog
restarts the bot within a minute. After fixing a startup error,
`ensure_running.py --force` bypasses the 45-second spawn throttle. Never delete
an active lock file and never kill processes by name on shared hosting.

## Logs

```powershell
Get-Content .\data\logs\bot.log -Tail 80 -Wait
Get-Content .\data\logs\launcher.err -Tail 40
```

```bash
tail -n 80 data/logs/bot.log
tail -n 80 data/logs/launcher.err
```

Foreground runs log to the console; the launcher's child always writes
`data/logs/bot.log`. Rotation: `LOG_MAX_BYTES=5242880` × `LOG_BACKUP_COUNT=5`.
Useful lines:

- `GMS-#####` — job reference to quote in support.
- `LLM request sending … requested_output_tokens=<n>` — the budget actually sent.
- `llm request stage=… kind=…` — one completion attempt or native token-count
  call, with retry index, duration, error and exact or estimated counts. These
  logs report usage, not invoiced cost or a user-credit debit.
- `note provider failed; trying the next one provider=… error=… detail=…` —
  failover with the HTTP status and a sanitized provider message.
- `every configured note provider failed task=… categories=… detail=…` — the
  whole eligible chain failed; `categories` are exception classes.
- `note acceptance rejected stage=… reason=unsupported_facts|unsupported_claims
  fabricated=<n>` — the final booklet gate refused delivery; the transcript
  stays available.
- `note delivered incomplete reason=missing_numbers|missing_terms …` — the
  booklet was accepted and delivered, but the job is reported `partial`.
- `booklet verification issues=… withheld=… semantic_calls=…` — final retained
  artifact and verification result; remaining issues can be delivered as partial.
- `STT provider … failing over provider=… category=… detail=…` — transcription
  failover with its category (`authorization`, `quota`, `request`,
  `transient`, `response`).

To print the effective note-generation providers and model IDs without keys or
network calls, run `python -m scripts.probe_note_providers --show-config` in the
project virtualenv. This reflects the environment visible to that command; for a
managed service, compare its environment overrides with the private `.env`.
Review `STT_PROVIDERS` and its model settings separately for transcription.
Logs never contain keys, prompts or transcript text. A job's live state moves
through media, transcription, note generation, `validating_notes`,
`compiling_notes` and delivery; the compile stage is only reported when the
editorial pass really runs. A partial result is reported as `partial` with an
`error_kind` (`notes_quality`, `notes_incomplete`, `notes_structure`,
`booklet_partial`, `notification`, `notes`, `pdf`, …) on the submission. Failed or
interrupted work with a saved non-empty transcript is recovered as `partial`;
billing settlement or a delivery timestamp alone does not prove transcript
persistence.
Environment changes need a restart.

## Backup and restore

Stop triggers and the bot, confirm `status` is `stopped`, then copy `.env` and the
**whole** `data/` directory (database, `-wal`/`-shm` sidecars, session, receipts,
logs). Copying only the `.db` file while it is live can lose WAL transactions.

**Windows PowerShell**

```powershell
$Backup = Join-Path $HOME ("Gamas-backups\" + (Get-Date -Format "yyyyMMdd-HHmmss"))
New-Item -ItemType Directory -Path $Backup -Force | Out-Null
Copy-Item .env -Destination $Backup
Copy-Item data -Destination $Backup -Recurse
```

**cPanel**

```bash
umask 077
BACKUP="$HOME/backups/gamas-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP"
cp -p .env "$BACKUP/"
cp -a data "$BACKUP/"
```

Keep backups encrypted and outside web roots, Cloud-sync folders and Git. Record
`git rev-parse HEAD` and the Python version with each backup.

**Restore:** stop triggers and the bot, move the current files aside, restore
matching code + `.env` + the complete data set, reinstall dependencies, run
`--check`, start, and read the log. Never mix a restored database with stale
`-wal`/`-shm` files, never run older code against a newer schema, and never
connect two copies of one Telegram session.

## Interactive HTML review sheets

Each verified booklet with enough review material can store one `review_html`
artifact next to its PDF and DOCX. The renderer makes no provider calls. HTML is
validated before storage: a hard error (for example an unexpected script, an
external resource or a Latin/Persian digit mismatch in a
timing attribute) blocks storage and the notice `🌐 جزوه مرور تعاملی HTML آماده
نشد` is shown while the PDF and DOCX stay delivered. Warnings are logged only.
Look for `review HTML generation failed` or `review sheet skipped` in the logs
to diagnose a missing sheet. Migration `033_review_html_artifacts.sql` rebuilds
the binary artifact table once at startup. It keeps every row, id and
delivery counter; the backup rule above applies before the first start of this
version.

## Updates

Back up `.env` and the complete `data/` directory first; use the
[backup procedure](#backup-and-restore). Stop the scheduled watchdog before
maintenance, then stop the bot and confirm it is stopped. Apply code and
requirements updates with `git pull --ff-only`; stop on local changes or merge
conflicts—never reset files to force an update. Run `python -m gamas_bot --check`
before restarting.

**cPanel** — disable the cron entry, then from the repository root:

```bash
python scripts/ensure_running.py stop
python scripts/ensure_running.py status   # must report stopped
. .venv/bin/activate
git pull --ff-only
python -m pip install -r requirements.txt
python -m gamas_bot --check
python scripts/ensure_running.py --force
python scripts/ensure_running.py status
```

Re-enable cron only after status reports `running` and the log is clean.

**Windows PowerShell** — unregister/disable the scheduled task before the update:

```powershell
.\.venv\Scripts\python.exe scripts\ensure_running.py stop
.\.venv\Scripts\python.exe scripts\ensure_running.py status
git pull --ff-only
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m gamas_bot --check
.\.venv\Scripts\python.exe scripts\ensure_running.py --force
```

Re-enable the task after confirming the bot is running. Migrations run at
startup; there is no separate migration command. Update code and data together:
a downgrade needs both.

Legacy v2 data import is exceptional: read
`python scripts/import_v2.py --help`, test on copies, never on live data.

## Retention

| Data | Default |
| --- | --- |
| Reviewed receipt images | 90 days (`RECEIPT_RETENTION_DAYS`) |
| Pending-review receipts, payments, ledger | kept |
| Transcript text | kept (`TRANSCRIPT_RETENTION_DAYS=0`) |
| Media-submission PDF, DOCX and review HTML | Stored in the SQLite database; include them in database backups |
| Job temporary files | cleaned after each job, stale work swept at startup |
| Uploaded-document text cache | kept (`DOCUMENT_RETENTION_DAYS=0`) |
| Quizzes, audits, released holds | kept within their retention settings |

Setting `DOCUMENT_RETENTION_DAYS`, `LEARNING_RETENTION_DAYS`,
`AUDIT_RETENTION_DAYS` or `HOLDS_RETENTION_DAYS` to a positive number enables a
daily batched sweep (500 rows per run) of unlinked/terminal rows only. Library
pruning does **not** erase the document text cache — plan a privacy policy for
it deliberately.

The database is also housekept automatically: a passive WAL checkpoint daily and
`PRAGMA optimize` weekly.

## Host sizing

| Resource | Default |
| --- | --- |
| Active / queued / per-user jobs | 3 / 8 / 2 |
| Downloads / media workers / uploads | 2 / 1 / 2 |
| STT slots (Speechmatics / Deepgram / OpenAI-compatible) | 2 / 4 / 2 |
| Note-map concurrency / primary / fallback LLM slots | 3 / 3 / 1 |
| Media upload / duration | 1 GiB / 2 h (default ceiling; preflight must admit it) |
| Temporary reserve | 64 MiB per admitted download, plus two working copies |
| Office builds | 2 |

The default two-download, 1 GiB profile needs 4.125 GiB of *free* temporary
space: `2 × ((2 × 1 GiB) + 64 MiB)`. `python -m scripts.cpanel_preflight` makes
this calculation from the effective environment and actual free space and fails
instead of starting an impossible profile. Independent stages overlap network
waits, so a single media worker is fine.
`NOTE_MAX_OUTPUT_TOKENS` is a per-request budget, not RAM. The shipped defaults
are 65,536 output tokens, a 262,144-token context, a 64,000-character chunk
ceiling, and a 20,000-character pack target; editorial compilation is off. Dispatch
sends requests serially and starts a fallback only after an unambiguous failure
and release of the previous lease. Explicit rate-limit rejections may receive
bounded retries; schema compatibility adjustments are also bounded.
Provider-specific caps and the shared quota ledger also apply (see
[Providers](PROVIDERS.md)).

### Booklet failure triage

Read the booklet outcome as a tuple, not a single boolean: `quality_state`,
`verification_report.passed`, `failed_sections`, the pipeline failure stage,
and whether an output artifact was actually built. `RECOVERED` means a
source-preserving fallback was used; it is not a model-generation success.
`DEGRADED` means unresolved evidence/completeness findings remain. An
exception is a failed job unless the caller explicitly handles the attached
checkpoint/partial artifact.

Provider outages and timeouts use bounded stage-specific recovery. An invalid
outline can be replaced by the deterministic source plan; a failed section can
be replaced by its exact source range when fallback is enabled; failed
editorial edits retain the deterministic merge. Repair never retries a target
more than once and reports budget exhaustion. A section-generation exception
carries a checkpoint and any completed partial sections for resume or review.
Unexpected exceptions and cancellation are not fallback triggers: investigate
the traceback rather than treating a source-only artifact as success. PDF may
use ReportLab after a Typst failure; DOCX failure or failure of both PDF paths
must remain an output failure, with no artifact link sent.

### Raising throughput on a bigger host

`scripts/cpanel_preflight` prints a RAM-based `MAX_ACTIVE_JOBS` recommendation
(6 when at least 2 GiB of memory is available, otherwise 3); the environment
variable always decides what the bot uses. Before raising it on a VPS, confirm
the recommendation and measure with `scripts/perf_bench.py` /
`scripts/concurrency_bench.py`. The cron watchdog defers a bot spawn while free
memory is below 64 MiB instead of starting into an OOM kill.

The daily jobs dashboard turns the submissions ledger into capacity numbers:

```bash
python scripts/job_report.py             # per-day counts, success rate, p50/p95
python scripts/job_report.py --days 14 --json
```

Two runtime toggles ship with the capacity work: `GAMAS_DB_REUSE` (default on —
one shared SQLite connection per API process) and `GAMAS_BUILD_POOL=1` (opt in
to a spawn process pool for selected CPU-heavy PDF rendering calls; it does not
move the whole booklet pipeline out of the bot process). The Mini App API serves
precompressed or on-the-fly gzip assets. `/api/v1/healthz` checks database
readiness; `/api/health` and `/api/v1/health` are shallow API liveness checks.
The Passenger `/health` route invokes the bot watchdog and may spawn the bot,
so use `/api/v1/healthz` for a passive uptime/readiness monitor.

Conservative 1 GiB cPanel profile (`.env`):

```dotenv
MAX_ACTIVE_JOBS=3
MAX_QUEUED_JOBS=6
MEDIA_WORKER_CONCURRENCY=1
MAX_CONCURRENT_DOWNLOADS=2
TELEGRAM_DOWNLOAD_CONNECTIONS=1
TEMP_MIN_FREE_BYTES=67108864
MAX_FILE_SIZE=134217728
DOC_MAX_BYTES=134217728
DOC_UNPACKED_MAX_BYTES=134217728
PRESENTATION_MAX_UNPACKED_BYTES=134217728
PRESENTATION_MAX_TEMP_BYTES=268435456
PRESENTATION_WAV_LIMIT_BYTES=134217728
NOTE_CONCURRENCY=3
LEARNING_CHUNK_CONCURRENCY=2
LEARNING_GLOBAL_CONCURRENCY=2
```

This profile needs 640 MiB of free temporary space for its two download slots;
run `python -m scripts.cpanel_preflight` with the final `.env` and require its
**Temp download capacity** check to pass. If the account gets throttled: check
CPU/RAM/process/disk quotas first, then lower jobs, media and note concurrency,
then file limits. Cron cannot bypass host quotas — move to a VPS if the host
kills permitted background work. Document parsing uses bounded threads, not a
memory sandbox: pathological files still cost CPU.

## Monitoring

- `python -m gamas_bot --check` — offline, safe to run while the bot serves.
- `python scripts/ensure_running.py status` — process state and PID.
- `GET /api/v1/healthz` on Passenger — passive database readiness (`200`/`503`).
- `GET /health` invokes the watchdog, reports `running`/`starting`/`error`, and
  may start a stopped bot. Do not treat it as a passive-only health probe.

Use a passive monitor against `/api/v1/healthz`; keep the cron/Task Scheduler
watchdog as the bot's restart mechanism.

## Benchmarks (isolated checkout only)

```bash
python -m scripts.concurrency_bench --help
python -m scripts.perf_bench --help
python -m scripts.admin_report_bench --help
python -m scripts.document_chunk_bench --help
```

Simulated latencies and 429s are inputs, not live measurements. Record settings,
Python version, workload and host quota with any number you publish; never promise
fixed throughput.
