# Deployment

Gamas Bot deploys as one long-running Telegram client process plus one Passenger
WSGI app (Mini App + API) on the same host. Supported platforms: **shared Linux
hosting (cPanel)** and **Windows (PowerShell)**. There is no separate Node.js
production server, no web framework, and no external database.

## Platform requirements

- Python 3.11–3.13
- Terminal/SSH, cron or Task Scheduler, background processes, outbound TCP 443
  to Telegram and the AI providers
- PyAV wheels/install support for the selected Python/platform (media decode/encode runs in the bundled Python worker; no system `ffmpeg` executable is required)

Install outside every web root (`public_html`, `www`, `htdocs`, `httpdocs`).
Keep `.env` at `chmod 600` and `data/` at `chmod 700`.

Set `TELEGRAM_BOT_TOKEN`, `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, numeric
`ADMIN_IDS`, and at least one STT key. The complete variable inventory is
[`.env.example`](../.env.example); see [Configuration](CONFIGURATION.md) for the
setup map. Restart after every `.env` change.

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

For low-memory profiles, apply the tested settings in [Operations](OPERATIONS.md#host-sizing) before preflight.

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
`passenger_wsgi.py` (entry point `application`). It serves the built Mini App at
`/app/` and the same-origin API at `/api/v1/*`. The API route and health-response
contracts are in [API Contract](../API_CONTRACT.md); the root watchdog route and
passive monitoring guidance are in [Operations](OPERATIONS.md#monitoring).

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

Build the production bundle from `miniapp/` with `npm ci && npm run build`.
The independent frontend test gate is documented in [Testing](TESTING.md#offline-gates).

Build output: `miniapp/dist/` containing `index.html` and hashed files under
`assets/`. Vite base is `/app/`.

**Self-host the Telegram WebApp SDK (recommended).** `index.html` loads
`https://telegram.org/js/telegram-web-app.js` and falls back to a self-hosted
copy at `/app/telegram-web-app.js` when that host is unreachable. Provide the
fallback **before** building — it must be the official file:

```bash
mkdir -p miniapp/public
curl -fsSL https://telegram.org/js/telegram-web-app.js \
  -o miniapp/public/telegram-web-app.js
```

Upload the **contents** of the built `miniapp/dist/` directory to
`/home/USER/gamas_bot/miniapp/dist/`. Do not place the dist inside
`public_html` as a separate static site.

For updates and rollback, use [Operations](OPERATIONS.md#updates).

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

Edit `.env` using [Configuration](CONFIGURATION.md) and `.env.example` as the
settings reference. `ADMIN_IDS` must contain numeric Telegram user IDs, not
usernames.

### Check, then run

```powershell
.\\.venv\\Scripts\\python.exe -m gamas_bot --check
.\\.venv\\Scripts\\python.exe -m gamas_bot
```

`--check` is offline: it verifies packages, configuration, paths and the
effective provider order, but not live keys. Fix every `FAIL`, review every
`WARN`. Then send `/start` and a short voice note. Stop with **Ctrl+C** and
wait for shutdown.

### Keep it running after a reboot (Task Scheduler)

```powershell
$py     = "$PWD\.venv\Scripts\python.exe"
$script = "$PWD\scripts\ensure_running.py"
schtasks /Create /SC MINUTE /MO 1 /TN "GamasBot" /TR "`"$py`" `"$script`"" /F
Start-ScheduledTask -TaskName "GamasBot"
```

Remove before maintenance with
`Unregister-ScheduledTask -TaskName "GamasBot" -Confirm:$false`.

For safe updates and rollback, use [Operations](OPERATIONS.md#updates).

## Telegram BotFather configuration (Mini App)

1. Open `@BotFather` → `/mybots` → select your bot.
2. **Bot Settings** → **Menu Button** (or **Configure Mini App** / **Main Mini App**).
3. Set Menu Button URL to: `https://<host>/app/`
4. If configuring a Main Mini App, use the same URL.

For API health routes and responses, see [API contract](../API_CONTRACT.md#health).
For passive monitoring, see [Operations](OPERATIONS.md#monitoring).

## Smoke test checklist

1. `python -m gamas_bot --check` passes and the bot starts without startup errors.
2. `/start` responds and a supported short audio upload completes transcription.
3. The Mini App opens at `/app/`; protected API requests require authentication.
4. A user can review a Study Pack and submit an Explore answer.
5. Payment, admin and referral workflows remain available.

For supported features and tab behavior, see [Features](FEATURES.md).

## Related

- [Operations](OPERATIONS.md) — start/stop, updates, backups and restore, logs,
  monitoring, retention and host sizing.
- [Troubleshooting](TROUBLESHOOTING.md) — symptom → fix reference.
- [Configuration](CONFIGURATION.md) and [`.env.example`](../.env.example) — setup map and variable inventory.
- [Providers](PROVIDERS.md) — model routes, quotas and fallback behavior.
