# Deployment Guide — Job Radar

---

## Local Development (Primary Use Case)

### Prerequisites
- Python 3.11+ (`brew install python` on macOS)
- Node.js 20+ (`brew install node`)
- An LLM API key: Anthropic (`ANTHROPIC_API_KEY`) or Google Gemini (`GOOGLE_API_KEY`)

### Setup (one-time)

```bash
git clone <repo>
cd job-radar

# 1. Set API key
cp .env.example .env
# Edit .env: ANTHROPIC_API_KEY=sk-ant-... (or GOOGLE_API_KEY=... for Gemini; see the variables table below)

# 2. Install dependencies
make install
```

### Daily usage

```bash
# Start web interface (both servers, hot reload)
make dev
# Browser: http://localhost:3000

# OR use the CLI as before (unchanged)
python src/main.py
```

### Stopping

`Ctrl+C` in the terminal running `make dev`. Both processes stop together.

---

## Demo Snapshot Behavior

The hosted demo is a static export, but it now includes application-tracker data in addition to board data.

Current behavior:
- `make demo-snapshot` exports tracker fields and tracker-aware stats from `data/demo.db` into `web/public/demo-data`
- the demo frontend serves `/api/applications`, `/api/applications/stats`, and `/api/jobs/{id}/timeline` from that snapshot
- “today” counters and relative dates are rebased from the latest demo dataset timestamp so the snapshot stays presentation-current

If you want mocked applications to persist across future snapshot rebuilds, seed them in `data/demo.db` before running `make demo-snapshot`. Manual edits to generated JSON files are overwritten the next time the snapshot is rebuilt.

---

## Scheduled Runs

A Profile can opt in to a weekly Schedule on **Settings → Weekly run**. Scheduled Runs are started by a loop inside the API server (it checks at startup and then every 60 seconds), so they only happen while the API server is running. If the server was down at the scheduled time, one catch-up Run starts after it is back. Set `JOB_RADAR_SCHEDULER=off` to turn the loop off. The scheduler assumes a single API process: do not run several API workers or servers against the same data directory.

## Local Production Mode

Single uvicorn process serves both the API and the Next.js static build. Useful for running as a background service.

```bash
# Build frontend (one-time, or after UI changes)
make build

# Start single server
make start
# Browser: http://localhost:8000
```

### Run as background service (macOS launchd)

Create `~/Library/LaunchAgents/com.jobradar.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.jobradar</string>
    <key>ProgramArguments</key>
    <array>
        <string>/path/to/job-radar/.venv/bin/uvicorn</string>
        <string>api.main:app</string>
        <string>--host</string>
        <string>127.0.0.1</string>
        <string>--port</string>
        <string>8000</string>
    </array>
    <key>WorkingDirectory</key>
    <string>/path/to/job-radar</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>ANTHROPIC_API_KEY</key>
        <string>sk-ant-...</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>/tmp/jobradar.log</string>
    <key>StandardErrorPath</key>
    <string>/tmp/jobradar.err</string>
</dict>
</plist>
```

```bash
launchctl load ~/Library/LaunchAgents/com.jobradar.plist
# Starts on boot, restarts on crash
# Logs: tail -f /tmp/jobradar.log
```

---

## Synology NAS (Docker, Home Network Only)

One container on the NAS runs the published production image (`Dockerfile`) and updates itself when you release. No SSH is needed. Menu names below are from DSM 7.2's Container Manager and Task Scheduler.

The app has no login, so keep it on the home network. Don't add router port forwarding, QuickConnect or a reverse proxy rule for it.

### How a release reaches the NAS

1. Run `make release V=0.2.0`. It works on any branch, needs a clean working tree, and tags the current commit `v0.2.0`, then pushes the tag to `RELEASE_REMOTE` (default `fork`).
2. `.github/workflows/release.yml` runs CI on that commit. If CI passes, it publishes `ghcr.io/<owner>/<repo>:v0.2.0` and `:latest` for `linux/amd64`.
3. Within 15 minutes, the NAS task pulls `latest` and recreates the container. A Scheduled Run cut off by the restart is caught up afterwards. A Manual Run has to be started again.

**Roll back:** go to GitHub → Actions → Release, open the older tag's run and choose **Re-run all jobs**. That moves `latest` back, and the NAS follows on its next check. To pin a version instead, set `JOB_RADAR_IMAGE=ghcr.io/<owner>/<repo>:v0.1.0` in the NAS `.env` and run the task.

### One-time setup on GitHub

The NAS pulls the image without logging in, so the image must be public. An image published from a public repo is usually public already. If the NAS task fails with `denied` or `unauthorized`, open the package (your GitHub profile → **Packages** → the repo's image → **Package settings**) and change its visibility to **Public**. The image holds only the code: no `.env`, keys, profiles or database.

### One-time setup on the NAS

1. **Package Center:** install **Container Manager**. It creates the `docker` shared folder.
2. **File Station:** create `docker/job-radar`, and inside it the folders `data`, `profiles`, `reports` and `logs`.
3. Upload `deploy/nas/docker-compose.yml` from this repo into `docker/job-radar`.
4. Make a `.env` from `.env.example` with your keys, and upload it into `docker/job-radar` as `.env`. Finder hides dotfiles; press Cmd+Shift+. to show them.
   - Leave `DATA_DIR`, `PROFILES_DIR` and `JOB_RADAR_SCHEDULER` unset. The image sets the paths, and this instance should run the Schedule.
5. **Control Panel → Task Scheduler → Create → Scheduled Task → User-defined script:**
   - **General:** task name `Update Job Radar`, user `root`.
   - **Schedule:** run daily, first run time `00:00`, every `15` minutes, last run time `23:45`.
   - **Task Settings:** turn on "Send run details by email" and "only when the script terminates abnormally". This needs Control Panel → Notification → Email to be set up. Then set the script:

     ```sh
     set -e
     cd /volume1/docker/job-radar
     if /usr/local/bin/docker compose version >/dev/null 2>&1; then
       compose="/usr/local/bin/docker compose"
     else
       compose="/usr/local/bin/docker-compose"
     fi
     $compose pull --quiet
     $compose up -d
     /usr/local/bin/docker image prune -f
     ```

6. Select the task and click **Run**. The first pull takes a minute or two. Afterwards, **Container Manager → Container** shows `job-radar` as healthy, and that's where its logs are.
7. Open `http://<nas-ip>:8000`. The setup wizard starts on the first visit. If the DSM firewall is on, allow TCP 8000 from your local subnet.
8. **Backups:** add a daily snapshot of the `docker` shared folder (Snapshot Replication), or a Hyper Backup task that includes `docker/job-radar`.

The task does nothing when `latest` hasn't changed. To deploy a release right away, select the task and click **Run**.

### Adding or changing a key on the NAS (Web Search on SerpApi)

The NAS has no SSH, so every step is in the DSM web UI. `deploy/nas/docker-compose.yml` loads the whole `.env` (`env_file: .env`), so a new variable needs no compose change.

1. **File Station:** open `docker/job-radar`, download `.env`, add `SERPAPI_API_KEY=<your key>` (leave `WEB_SEARCH_BACKEND` unset for SerpApi), and upload it back over the old file.
2. On the Mac, run `make release V=x.y.z` to ship the code that adds the SerpApi Search Backend. Within 15 minutes the `Update Job Radar` task recreates the container, which also re-reads `.env`.
3. To apply a later `.env` change without a release: **Container Manager → Container**, select `job-radar` and choose **Action → Restart** (or stop, then start it). The Task Scheduler task alone won't do it, because `docker compose up -d` leaves an unchanged container running.

Check it in **Container Manager → Container → job-radar → Log**, and in the pipeline dialog, where the Web Search card is no longer disabled. Every Web Search page spends one SerpApi search, and a Search Query can take several pages (10 results each, up to `max_results_per_query`). Firecrawl still scrapes non-ATS pages, so keep `FIRECRAWL_API_KEY` for that.

**Switching back to Firecrawl search:** set `WEB_SEARCH_BACKEND=firecrawl` in the NAS `.env`. It has a known `/goto` redirect issue; fix it first (see the Web Search section of `docs/PROVIDERS.md`).

**Logging Search Results:** add `WEB_SEARCH_LOG_RESULTS=on` to the NAS `.env` the same way. Every Web Search Run then writes its Search Results to `docker/job-radar/logs/job-radar.log`, which File Station can download. Each page's header line carries the Google URL SerpApi ran, so you can open the same search in a browser. Remove the line when you're done comparing.

### Development on the Mac

The NAS is the instance that runs the Schedule. Set `JOB_RADAR_SCHEDULER=off` in the Mac's `.env` so `make dev` doesn't start a second weekly Run, which would spend credits twice and send duplicate Telegram messages.

---

## Railway (Recommended for Online Deployment)

Railway detects Python automatically and supports persistent volumes for SQLite.

### Setup

1. Push code to GitHub (user data is gitignored — safe to push)
2. Create new Railway project → "Deploy from GitHub repo"
3. Add a persistent volume: Storage → Add Volume → mount at `/data`
4. Set environment variables:
   ```
   ANTHROPIC_API_KEY=sk-ant-...
   DATA_DIR=/data
   PROFILES_DIR=/profiles
   APP_PASSWORD=your-password   # enables basic auth on write endpoints
   ```

5. Create `railway.toml` in project root:

```toml
[build]
buildCommand = "pip install -r requirements.txt && cd web && npm install && npm run build"

[deploy]
startCommand = "uvicorn api.main:app --host 0.0.0.0 --port $PORT"
healthcheckPath = "/api/health"
healthcheckTimeout = 30
restartPolicyType = "on_failure"
```

6. Deploy — Railway builds and starts automatically

### First-run setup

Since `profiles/` is gitignored, no profile exists on a fresh deploy. Open the app in a browser and the setup wizard will appear automatically. The guided flow uploads your CV, generates `profile_doc.md` and `search_config.yaml`, and saves the profile directly onto the persistent volume. No SSH or manual file upload is required.

After onboarding, the same deployment also supports Settings-driven guided edit:
- `Edit Saved Preferences` reuses persisted wizard state to regenerate the profile from saved structured inputs
- `Start Fresh` uploads a new CV and rebuilds the profile from the beginning

For those guided edit flows to work across deploys, keep the profile directory persistent because the app stores `cv_analysis.json` and `preferences.json` alongside the profile files.

### Cost
Railway free tier: $5/month credit (enough for this app). Paid: ~$5-10/month for a small instance + persistent volume.

---

## Fly.io (Alternative)

More control, generous free tier, first-class persistent volumes.

### Setup

```bash
# Install Fly CLI
brew install flyctl
flyctl auth login

# Initialize
cd job-radar
flyctl launch --no-deploy
# Choose: app name, region (closest to you), no Postgres
```

Create `fly.toml`:

```toml
app = "job-radar-yourname"
primary_region = "fra"  # Frankfurt for EU

[build]
  ignorefile = ".flyignore"

[env]
  PORT = "8080"
  DATA_DIR = "/data"
  PROFILES_DIR = "/profiles"

[http_service]
  internal_port = 8080
  force_https = true
  auto_stop_machines = true
  auto_start_machines = true

[[mounts]]
  source = "job_radar_data"
  destination = "/data"

[[mounts]]
  source = "job_radar_profiles"
  destination = "/profiles"
```

Create `Dockerfile`:

```dockerfile
FROM python:3.12-slim

WORKDIR /app

# Install Node.js for building frontend
RUN apt-get update && apt-get install -y nodejs npm && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Build frontend
RUN cd web && npm install && npm run build

EXPOSE 8080

CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8080"]
```

```bash
# Create volumes
flyctl volumes create job_radar_data --size 1 --region fra
flyctl volumes create job_radar_profiles --size 1 --region fra

# Set secrets
flyctl secrets set ANTHROPIC_API_KEY=sk-ant-...
flyctl secrets set APP_PASSWORD=your-password

# Deploy
flyctl deploy
```

---

## Self-Hosted VPS (Full Control)

Recommended for: cheap hosting, complete control, no vendor lock-in.

### Setup (Ubuntu 22.04)

```bash
# On server
sudo apt update
sudo apt install python3.12 python3.12-venv nodejs npm nginx -y

# Clone repo
git clone https://github.com/yourname/job-radar.git
cd job-radar

# Install deps and build
make install
make build

# Create systemd service
sudo nano /etc/systemd/system/jobradar.service
```

```ini
[Unit]
Description=Job Radar API
After=network.target

[Service]
Type=simple
User=youruser
WorkingDirectory=/home/youruser/job-radar
Environment=ANTHROPIC_API_KEY=sk-ant-...
Environment=APP_PASSWORD=your-password
ExecStart=/home/youruser/job-radar/.venv/bin/uvicorn api.main:app --host 127.0.0.1 --port 8000
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable jobradar
sudo systemctl start jobradar
```

### Nginx Configuration

```nginx
server {
    listen 443 ssl;
    server_name jobradar.yourdomain.com;

    ssl_certificate     /etc/letsencrypt/live/jobradar.yourdomain.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/jobradar.yourdomain.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}

server {
    listen 80;
    server_name jobradar.yourdomain.com;
    return 301 https://$host$request_uri;
}
```

```bash
sudo certbot --nginx -d jobradar.yourdomain.com
sudo systemctl reload nginx
```

### Updates

```bash
cd job-radar
git pull
make build
sudo systemctl restart jobradar
```

---

## Authentication (for Online Deployment)

The Settings page exposes your CV summary and keyword configuration. When deployed online, protect it with HTTP Basic Auth.

Add to `api/main.py`:

```python
import os
import secrets
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

security = HTTPBasic()
APP_PASSWORD = os.getenv("APP_PASSWORD")

def require_auth(credentials: HTTPBasicCredentials = Depends(security)):
    if not APP_PASSWORD:
        return  # Auth disabled if APP_PASSWORD not set (local-only mode)
    correct_password = secrets.compare_digest(
        credentials.password.encode(),
        APP_PASSWORD.encode(),
    )
    if not correct_password:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            headers={"WWW-Authenticate": "Basic"},
        )

# Apply to write endpoints only
@router.put("/profile/{name}/yaml", dependencies=[Depends(require_auth)])
def update_yaml(...):
    ...
```

Browser will show a native Basic Auth prompt. For a single-user tool, this is sufficient.

---

## Environment Variables Reference

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `LLM_PROVIDER` | No | auto-detect | `anthropic` or `gemini`; required if both keys are set |
| `ANTHROPIC_API_KEY` | One key required | — | Anthropic API key (LLM Provider `anthropic`) |
| `GOOGLE_API_KEY` | One key required | — | Google Gemini API key (LLM Provider `gemini`) |
| `SCORING_MODEL` | No | per LLM Provider | Model for scoring; used when the profile YAML sets no `scoring.model` and no Settings override exists |
| `WIZARD_MODEL` | No | per LLM Provider | Model for CV wizard analysis |
| `STATS_MODEL` | No | per LLM Provider | Model for stats insight |
| `JOB_RADAR_LOG_FILE` | No | `logs/job-radar.log` | Debug log file path; set empty to disable. LLM responses are logged as excerpts only |
| `DATA_DIR` | No | `data` | Path to SQLite database directory |
| `PROFILES_DIR` | No | `profiles` | Path to profile configs directory |
| `APP_PASSWORD` | No | — | Enables HTTP Basic Auth if set |
| `TELEGRAM_BOT_TOKEN` | No | — | Telegram notifications (optional) |
| `TELEGRAM_CHAT_ID` | No | — | Telegram chat ID (optional) |
| `WEB_SEARCH_BACKEND` | No | `serpapi` | Search Backend for Web Search: `serpapi` or `firecrawl`. Firecrawl search has a known issue, see `docs/PROVIDERS.md` |
| `WEB_SEARCH_LOG_RESULTS` | No | off | Set to `on` (or `1`, `true`, `yes`) to log every Search Result to the debug log: rank, title, link, snippet, and SerpApi's Google URL |
| `SERPAPI_API_KEY` | No | — | Web Search key when the Search Backend is `serpapi`. Every Web Search page costs one SerpApi search |
| `FIRECRAWL_API_KEY` | No | — | Scrapes non-ATS posting pages (one credit each); runs the search only when `WEB_SEARCH_BACKEND=firecrawl` |
| `JOB_RADAR_SCHEDULER` | No | `on` | Set to `off` to stop the API server's Schedule loop, which starts Scheduled Runs (weekly Runs) |
| `NEXT_PUBLIC_API_URL` | No | see description | API base URL for the frontend, read at build time. Unset: `http://localhost:8000` under `next dev`, the page's own origin in a production build. Set it empty to force the page's own origin |

---

## Makefile Reference

```makefile
make install   # pip install + npm install (one-time setup)
make dev       # Start FastAPI :8000 + Next.js :3000 (development)
make types     # Regenerate web/src/lib/api/types.ts from OpenAPI spec
make build     # Build Next.js static export → web/out/
make start     # Single production process at :8000
make lint      # ESLint + TypeScript type check
make release V=x.y.z  # Tag the current commit vx.y.z and push it; publishes the image
```
