# Deployment

Gamas Bot deploys as one long-running Telegram client process plus one Passenger
WSGI app (Mini App + API) on the same host. Supported platforms: **shared Linux
hosting (cPanel)** and **Windows (PowerShell)**. There is no separate Node.js
production server, no web framework, and no external database.

## Platform requirements

- Python 3.11–3.13
- Terminal/SSH, cron or Task Scheduler, background processes, outbound TCP 443
  to Telegram and the AI providers
- `ffmpeg` available for media normalization

Install outside every web root (`public_html`, `www`, `htdocs`, `httpdocs`).
Keep `.env` at `chmod 600` and `data/` at `chmod 700`.

Minimum `.env` values: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_API_ID`,
`TELEGRAM_API_HASH`, numeric `ADMIN_IDS`, one STT key. Full list:
[Configuration](CONFIGURATION.md). Restart after every `.env` change.

## cPanel deployment

### Install

```bash
cd "$HOME"
git clone https://github.com/AmiraliGhamkhar/Gamas_bot.git gamas_bot
cd "$HOME/gamas_bot"
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
nano .env
```

Use the interpreter that cPanel → Setup Python App shows if `python3.11` is
missing (for example
`/home/USER/virtualenv/gamas_bot/3.11/bin/python`), or one from
`ls /opt/alt/python*/bin/python3*`.

### Validate

```bash
python -m scripts.cpanel_preflight
python -m gamas_bot --check
python -m gamas_bot
```

`cpanel_preflight` checks Python version, packages, permissions, free disk,
web-root placement, the instance lock and Telegram reachability, and prints
`PASS`/`WARN`/`FAIL`. Fix every `FAIL`. Then send `/start` and a short voice
note; check the transcript button on the final results screen. Stop with
**Ctrl+C** and wait for `stopped` before enabling cron.

For a small (1 GiB) cPanel account, use a reduced profile before preflight
(two concurrent 1 GiB downloads need ~4.125 GiB of free temporary space):

```dotenv
MAX_FILE_SIZE=134217728
DOC_MAX_BYTES=134217728
DOC_UNPACKED_MAX_BYTES=134217728
MAX_CONCURRENT_DOWNLOADS=2
TEMP_MIN_FREE_BYTES=67108864
```

### Cron watchdog (once per minute)

cPanel → Cron Jobs → Add New Cron Job, common settings **Once Per Minute**.
Command field, replacing `USER`:

```bash
/home/USER/gamas_bot/.venv/bin/python /home/USER/gamas_bot/scripts/ensure_running.py >/dev/null 2>&1
```

Equivalent crontab line:

```cron
* * * * * /home/USER/gamas_bot/.venv/bin/python /home/USER/gamas_bot/scripts/ensure_running.py >/dev/null 2>&1
```

The watchdog refuses a second instance, throttles failed restarts (45 s), and
defers the spawn while free memory is below 64 MiB. Use the absolute
interpreter path: cron has no activated virtualenv and no `PATH` from your
shell.

### cPanel Python App (Mini App + API + bot watchdog)

The repository ships a single Passenger WSGI application in
`passenger_wsgi.py` (entry point `application`). The same app serves:

- `GET /app/` — the built Telegram Mini App SPA from `miniapp/dist/`
- `/api/v1/*` — the Mini App JSON API (authenticated with Telegram
  `X-Telegram-Init-Data`)
- `GET /api/v1/health` — `{"status":"ok"}` (HTTP 200)
- `GET /api/v1/healthz` — deep check for uptime monitors
- `GET /` and `GET /health` — bot watchdog status (`running`/`starting`/`error`)

**cPanel “Setup Python App” configuration**

| Field | Value |
| --- | --- |
| Python version | 3.11–3.13 |
| Application root | `/home/USER/gamas_bot` (repository root, outside `public_html`) |
| Application URL | the domain/subdomain serving Gamas |
| Application startup file | `passenger_wsgi.py` |
| Application Entry point | `application` |

Install dependencies in the app virtualenv, then restart the Python App from
cPanel after every code, dependency, `.env`, or `miniapp/dist/` change.

The cron watchdog from the previous section is still required to keep the
long-running Telegram bot process alive.

### Mini App build and upload

```bash
cd miniapp
npm ci
npm run build
npm test
```

Build output: `miniapp/dist/` containing `index.html` and hashed files under
`assets/`. Vite base is `/app/`.

**Self-host the Telegram WebApp SDK (recommended).** `index.html` loads
`https://telegram.org/js/telegram-web-app.js` and falls back to a self-hosted
copy at `/app/telegram-web-app.js` when that host is unreachable. Provide the
fallback **before** building — it must be the official file:

```bash
curl -fsSL https://telegram.org/js/telegram-web-app.js \
  -o miniapp/public/telegram-web-app.js
```

Upload the **contents** of the built `miniapp/dist/` directory to
`/home/USER/gamas_bot/miniapp/dist/`. Do not place the dist inside
`public_html` as a separate static site.

### Status, stop and logs

```bash
python scripts/ensure_running.py status     # running (pid=…) | stopped | misconfigured
python scripts/ensure_running.py stop
python scripts/ensure_running.py restart
tail -n 80 data/logs/bot.log
tail -n 80 data/logs/launcher.err
```

Before maintenance, disable the cron job. After fixing a startup error,
`ensure_running.py --force` bypasses the spawn throttle. Never delete
`data/gamas.lock` while a process is alive and never use `pkill python` on
shared hosting.

### Update safely

```bash
cd "$HOME/gamas_bot"
# 1. disable the cron job in cPanel
python scripts/ensure_running.py stop
python scripts/ensure_running.py status          # must print: stopped
# 2. back up .env and data/ (see Operations)
. .venv/bin/activate
git pull --ff-only
python -m pip install -r requirements.txt
python -m gamas_bot --check
python scripts/ensure_running.py --force
```

Re-enable cron only after `status` reports `running` and the log is clean.
Migrations run at startup; there is no migration command. Never run older code
against a migrated database — roll back code **and** data together.

### Permissions and disk

```bash
chmod 600 .env
chmod 700 data
du -sh data            # database, session, receipts, logs
df -h "$HOME"
```

## Windows deployment (PowerShell)

### Install

```powershell
git clone https://github.com/AmiraliGhamkhar/Gamas_bot.git
Set-Location Gamas_bot
py -3.12 -m venv .venv
.\\.venv\\Scripts\\python.exe -m pip install --upgrade pip
.\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env
```

Install somewhere private, for example `C:\gamas\Gamas_bot` — not inside a
OneDrive/Dropbox folder or any folder shared with other accounts.

### Fill `.env`

```dotenv
TELEGRAM_BOT_TOKEN=123456:ABC...
TELEGRAM_API_ID=1234567
TELEGRAM_API_HASH=0123456789abcdef0123456789abcdef
ADMIN_IDS=111111111
SPEECHMATICS_API_KEY=...
```

`ADMIN_IDS` is numeric Telegram user IDs, not usernames. One STT key is enough.

### Check, then run

```powershell
.\\.venv\\Scripts\\python.exe -m gamas_bot --check
.\\.venv\\Scripts\\python.exe -m gamas_bot
```

`--check` is offline: it verifies packages, configuration, paths and the
effective provider order, but not live keys. Fix every `FAIL`, review every
`WARN`. Then send `/start` and a short voice note. Stop with **Ctrl+C** and
wait for shutdown.

### Run in the background

```powershell
.\\.venv\\Scripts\\python.exe scripts\\ensure_running.py start
.\\.venv\\Scripts\\python.exe scripts\\ensure_running.py status
.\\.venv\\Scripts\\python.exe scripts\\ensure_running.py stop
.\\.venv\\Scripts\\python.exe scripts\\ensure_running.py restart
```

### Keep it running after a reboot (Task Scheduler)

```powershell
$py     = "$PWD\.venv\Scripts\python.exe"
$script = "$PWD\scripts\ensure_running.py"
schtasks /Create /SC MINUTE /MO 1 /TN "GamasBot" /TR "`"$py`" `"$script`"" /F
Start-ScheduledTask -TaskName "GamasBot"
```

Remove before maintenance with
`Unregister-ScheduledTask -TaskName "GamasBot" -Confirm:$false`.

### Update

```powershell
.\\.venv\\Scripts\\python.exe scripts\\ensure_running.py stop
# back up .env and data\ first (see Operations)
git pull --ff-only
.\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt
.\\.venv\\Scripts\\python.exe -m gamas_bot --check
.\\.venv\\Scripts\\python.exe scripts\\ensure_running.py --force
```

Stop on Git conflicts or local changes; never reset files to force an update.

## Telegram BotFather configuration (Mini App)

1. Open `@BotFather` → `/mybots` → select your bot.
2. **Bot Settings** → **Menu Button** (or **Configure Mini App** / **Main Mini App**).
3. Set Menu Button URL to: `https://<host>/app/`
4. If configuring a Main Mini App, use the same URL.

## Health-check URLs

| URL | Expected response | Purpose |
| --- | --- | --- |
| `https://<host>/api/v1/health` | HTTP 200, `{"status":"ok"}` | Mini App API health |
| `https://<host>/app/` | HTTP 200, Mini App HTML | SPA entry |
| `https://<host>/health` | HTTP 200/503, watchdog status JSON | Bot watchdog status (monitor only) |

## Smoke test checklist

1. `GET /api/v1/health` returns HTTP 200 and `{"status":"ok"}`.
2. `GET /app/` loads the Mini App.
3. Open the Mini App from the Telegram menu button. The app opens on **مرور**.
4. **حساب من** shows identity/balance; **کیف پول** shows plans/rewards/payments/referrals.
5. **کتابخانه** lists Study Packs and downloads an asset.
6. **مرور** groups questions by Study Pack and records answers.
7. **یک‌سؤال** loads a card, submits an answer, shows awarded points.
8. Tabs are exactly **مرور · کتابخانه · یک‌سؤال · حساب من**.
9. Unauthenticated protected API requests return 401.
10. Existing bot workflows (uploads, payments, admin, referrals) still work.

## Backup and restore

Stop triggers and the bot, confirm `status` is `stopped`, then copy `.env` and
the **whole** `data/` directory (database, `-wal`/`-shm` sidecars, session,
receipts, logs). Copying only the `.db` file while it is live can lose WAL
transactions.

**cPanel**

```bash
umask 077
BACKUP="$HOME/backups/gamas-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP"
cp -p .env "$BACKUP/"
cp -a data "$BACKUP/"
```

**Windows PowerShell**

```powershell
$Backup = Join-Path $HOME ("Gamas-backups\" + (Get-Date -Format "yyyyMMdd-HHmmss"))
New-Item -ItemType Directory -Path $Backup -Force | Out-Null
Copy-Item .env -Destination $Backup
Copy-Item data -Destination $Backup -Recurse
```

Keep backups encrypted and outside web roots, Cloud-sync folders and Git.
Record `git rev-parse HEAD` and the Python version with each backup.

**Restore:** stop triggers and the bot, move the current files aside, restore
matching code + `.env` + the complete data set, reinstall dependencies, run
`--check`, start, and read the log. Never mix a restored database with stale
`-wal`/`-shm` files, never run older code against a newer schema, and never
connect two copies of one Telegram session.

## Related

- [Operations](OPERATIONS.md) — runtime, logs, monitoring, host sizing.
- [Troubleshooting](TROUBLESHOOTING.md) — symptom → fix reference.
- [Configuration](CONFIGURATION.md) — full settings reference.
- [Providers](PROVIDERS.md) — model routes and budgets.
