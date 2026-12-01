<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/readme-header.png" />
    <source media="(prefers-color-scheme: light)" srcset=".github/assets/readme-header-light.png" />
    <img src=".github/assets/readme-header-light.png" alt="Job Radar" width="350" />
  </picture>
</p>

Job Radar scans curated ATS boards, public remote-job APIs, hiring feeds, and an optional large job aggregator for roles that match your profile. It collects, hydrates, filters, and scores job listings against your profile using an LLM (Anthropic Claude or Google Gemini), then presents the results in a web dashboard with a built-in application tracker for managing the full journey from applied to outcome.

Try the live demo: [https://jdziergwa.github.io/job-radar/](https://jdziergwa.github.io/job-radar/)

<p align="center">
  <img src=".github/assets/dashboard.png" alt="Dashboard overview" width="48%" />
  <img src=".github/assets/job-details.png" alt="Job details view" width="48%" />
</p>

---

## ⚡ Features

-   **📡 Monitoring**: Scans curated ATS boards plus built-in providers like Remotive, Remote OK, Hacker News, Arbeitnow, We Work Remotely, Adzuna, and the aggregator.
-   **🧹 Filters**: Regex pre-filtering eliminates ~90% of noise before any scoring.
-   **📝 Hydration**: Fills in missing or sparse job descriptions before filtering and scoring.
-   **🧠 AI Scoring**: Analysis of job descriptions for Match, Seniority, and Tech Stack fit.
-   **🖥️ Dashboard**: Next.js interface to manage jobs and track trends.
-   **🗂️ Application Tracker**: Move jobs into a dedicated tracker, keep a timeline of completed and upcoming steps, save notes, and close out applications with explicit outcomes.
-   **📥 Application Imports**: Import already-applied jobs from ATS URLs or add them manually when they were not discovered by the pipeline.
-   **🛰️ Aggregator**: Optional broad remote-job scan alongside targeted direct sources.
-   **🎭 Profiles**: Support for multiple career profiles with separate CVs and keywords.
-   **🛠️ Import Tooling**: Generate mergeable `companies.yaml` fragments from external JSON datasets.

---

## 🚀 Quick Start

### Docker First

If you just want to try the app, you do not need a local Python or Node install:

```bash
docker compose up --build
```

-   **Backend**: [http://localhost:8000](http://localhost:8000)
-   **Frontend**: [http://localhost:3000](http://localhost:3000)

If you want AI scoring, create a `.env` file first so the API can see your LLM Provider key (Anthropic or Google Gemini):

Create an Anthropic API key in [Console Settings → API Keys](https://platform.claude.com/settings/keys) and add prepaid credits from the [Billing page](https://support.claude.com/en/articles/8977456-how-do-i-pay-for-my-api-usage). Then paste the key into `.env` as `ANTHROPIC_API_KEY`. Prefer Gemini? Create a key in [Google AI Studio](https://aistudio.google.com/apikey) and set `GOOGLE_API_KEY` instead (see [Environment Variables](#%EF%B8%8F-environment-variables-env)).

```bash
cp .env.example .env
# Edit .env and set ANTHROPIC_API_KEY=sk-ant-... (or GOOGLE_API_KEY=... for Gemini)
docker compose up --build
```

On Linux, if you want files in `data/` and `reports/` to stay owned by your host user instead of `root`, also add your UID/GID to `.env`:

```bash
echo "HOST_UID=$(id -u)" >> .env
echo "HOST_GID=$(id -g)" >> .env
docker compose up --build
```

On Windows, Docker Desktop is the recommended path. The compose setup enables polling-based file watching for both Next.js and FastAPI so hot reload is more reliable on bind mounts, especially when the repo lives outside WSL.

When running via Docker Compose, the API stores SQLite databases in a Docker named volume mounted at `/app/data` instead of the host `./data` directory. This keeps the code bind-mounted for hot reload, but avoids the severe SQLite write slowdown that can happen on macOS bind mounts. As a result, deleting `data/*.db` on the host does not reset the Docker-backed database; use `make clean-db` or `make clean-db-volume` instead.

This compose setup is for development. To run Job Radar on an always-on home server such as a Synology NAS, use the production image instead, which updates itself when you `make release`. See [Synology NAS](docs/DEPLOYMENT.md#synology-nas-docker-home-network-only).

### Local Development

### 1. Prerequisites

-   **Python 3.11+** (e.g., via [**uv**](https://docs.astral.sh/uv/getting-started/installation/) - recommended)
-   **Node.js 20+** (e.g., at [**nodejs.org**](https://nodejs.org/en/download/) or a version manager)
-   **An LLM API key**: Anthropic (at [console.anthropic.com](https://console.anthropic.com)) or Google Gemini (at [aistudio.google.com](https://aistudio.google.com/apikey))

### 2. One-Minute Installation

```bash
git clone https://github.com/jdziergwa/job-radar.git
cd job-radar

# Install dependencies (Python venv + Node modules)
make install

# Configure your environment
cp .env.example .env
# Edit .env and paste your ANTHROPIC_API_KEY=sk-ant-... (or GOOGLE_API_KEY=...)
```

### 3. Launch

```bash
make dev
```
-   **Backend**: [http://localhost:8000](http://localhost:8000) (FastAPI)
-   **Frontend**: [http://localhost:3000](http://localhost:3000) (Next.js)

---

### First Run

On first launch the setup wizard appears automatically. The guided flow uploads your CV, runs AI CV analysis, lets you review extracted facts, set location and preference constraints, and then generates both `profile_doc.md` and `search_config.yaml` before you save the profile and run your first scan.

Later, you can reopen the same guided workflow from **Settings → Guided Edit** to either:
- update saved preferences and regenerate the profile from structured state
- upload a new CV and rebuild the profile from the beginning

If you prefer direct editing, **Settings** still exposes the raw `profile_doc.md`, `search_config.yaml`, and `scoring_philosophy.md` files.

### Cost and Runtime Expectations

LLM costs vary by model and by how many jobs survive filtering. One first-run example from my earlier Claude Haiku 4.5 setup:

- One-time profile generation with Sonnet: about `$0.15`
- Scoring `880` jobs: about `$3.58`
- First broad run with all providers: roughly `1 hour` (scoring takes the longest because it is rate-limited by the LLM API)

One real incremental-run example after one day:

- New jobs found: `32`
- Scoring cost: about `$0.15`
- Incremental run with all providers: roughly `13 minutes`

Later runs are usually cheaper and faster because only new surviving jobs need scoring. Use the examples above as historical figures and measure your first run with Haiku 5.5 to estimate current costs.

If you want to try the pipeline cost-free first, use the web UI trigger with `Dry Run` to fetch and filter jobs without any AI scoring, so you can see how many jobs would reach scoring. The CLI supports the same flow with `--dry-run`, for example: `.venv/bin/python -m src.main --source aggregator local --dry-run -v`.

---

## ⚙️ Configuration

Job Radar is highly configurable to match your specific career goals.

### 🗝️ Environment Variables (`.env`)

| Variable | Required | Purpose |
|----------|----------|---------|
| `LLM_PROVIDER` | No | `anthropic` or `gemini`. If unset, auto-detected when exactly one key below is set; with both keys set the app errors until you choose. |
| `ANTHROPIC_API_KEY` | One of the two keys | Anthropic key, used when the LLM Provider is `anthropic`. |
| `GOOGLE_API_KEY` | One of the two keys | Google Gemini key, used when the LLM Provider is `gemini`. |
| `SCORING_MODEL` / `WIZARD_MODEL` / `STATS_MODEL` | No | Override the Model for job scoring, CV wizard analysis and stats insight. Must belong to the active LLM Provider: a foreign Model stops CLI runs before they fetch, while the API logs a warning at startup and shows the problem in Settings. Defaults: Anthropic `claude-haiku-5-5` / `claude-sonnet-5-5` / `claude-haiku-5-5`; Gemini `gemini-3.8-flash` for all three. |
| `JOB_RADAR_LOG_FILE` | No | Path of the rotating debug log (LLM calls and scoring; LLM responses are logged only as a short excerpt and their length). Defaults to `logs/job-radar.log` in the project; set it to an empty value to turn the file off. |
| `JOB_RADAR_SCHEDULER` | No | Set to `off` to turn off the API server's loop that starts weekly Scheduled Runs. Defaults to on. |
| `ADZUNA_APP_ID` | No | Required only if you enable the Adzuna provider. Create an account at [developer.adzuna.com](https://developer.adzuna.com/) to get it. Adzuna allows personal research use; see [their terms](https://developer.adzuna.com/docs/terms_of_service). |
| `ADZUNA_APP_KEY` | No | Required only if you enable the Adzuna provider. Adzuna issues this alongside your app ID. |
| `SERPAPI_API_KEY` | No | Required for the Web Search provider on its default Search Backend. Get one at [serpapi.com](https://serpapi.com/manage-api-key). Every Web Search page costs one SerpApi search. Without it, the Web Search card in the pipeline dialog is disabled. |
| `WEB_SEARCH_BACKEND` | No | `serpapi` (default) or `firecrawl`. Stay on SerpApi: Firecrawl search has a known issue (docs/PROVIDERS.md). |
| `WEB_SEARCH_LOG_RESULTS` | No | Set to `on` to log every Search Result Web Search gets (rank, title, link, snippet, and SerpApi's Google URL) to the debug log, to compare with your own Google searches. Off by default. |
| `FIRECRAWL_API_KEY` | No | Scrapes non-ATS posting pages (LinkedIn, Indeed, careers pages; one credit each). Also runs the search, but only when `WEB_SEARCH_BACKEND=firecrawl`. Get one at [firecrawl.dev](https://www.firecrawl.dev/). |

**Model precedence** (highest first): profile `search_config.yaml` `scoring.model` (scoring only) → Settings page override → env variable above → built-in default for the LLM Provider. API keys are read only from the environment and are never returned by the API.

### 📂 Profile Configuration (`profiles/{name}/`)

Each profile is a directory containing four main editable files:

1.  **`profile_doc.md`**: Your CV and scoring guide for the LLM. The more specific the better — include not just your skills but explicit "Critical Skill Gaps" and "What Lowers Fit" sections to prevent score inflation on bad matches. See `profiles/example/profile_doc.md` for the full structure.
2.  **`search_config.yaml`**:
    -   `keywords.title_patterns`: Split into `high_confidence` and `broad` tiers for precise filtering.
    -   `keywords.location_patterns` / `remote_patterns`: Primary location targets and a remote tier (governed by the `fallback_tier` field).
    -   `scoring`: Choose your model (e.g., `claude-haiku-5-5` or `gemini-3.8-flash`; it must belong to the active LLM Provider), set thresholds, and tune rate-limit behavior with `concurrency` and `min_request_interval_seconds` if your LLM Provider starts rejecting bursts.
3.  **`scoring_philosophy.md`**: The per-profile scoring rubric used by the LLM after pre-filtering. This is editable from **Settings**.
4.  **`companies.yaml`**: Specific companies to monitor directly via their ATS boards, grouped by platform (Greenhouse, Lever, Ashby, Workable, BambooHR).

The guided wizard also persists structured state alongside those files:
- `cv_analysis.json`: normalized CV extraction and derived signals
- `preferences.json`: saved wizard inputs used by guided edit and start-fresh flows

### 🔌 Providers

Registered providers currently include:

-   `aggregator`
-   `local`
-   `remotive`
-   `remoteok`
-   `hackernews`
-   `arbeitnow`
-   `weworkremotely`
-   `adzuna`
-   `himalayas`
-   `jobicy`
-   `web_search` (opt-in, see below)

CLI examples:

```bash
# Default broad run
.venv/bin/python -m src.main --source aggregator local

# Direct ATS scan in conservative mode
.venv/bin/python -m src.main --source local --slow --dry-run

# Single-provider validation
.venv/bin/python -m src.main --source arbeitnow --dry-run -v
```

#### 🗓️ Weekly Run

Turn on a **Schedule** for a Profile on the **Settings → Weekly run** tab: pick a weekday and a time, and the Profile's default Job Providers are collected, pre-filtered and scored every week, as if you had pressed Run. The time is read in your browser's timezone. Scheduled Runs only happen while the API server is running (`make dev`, `make start` or the compose `api` service); if it was off at the time, one catch-up Run starts once it is back. The scheduler assumes a single API process. Set `JOB_RADAR_SCHEDULER=off` to turn it off.

#### 🔎 Web Search

The `web_search` provider runs your own **Search Queries** through a **Search Backend**, [SerpApi](https://serpapi.com/) by default, the way you would search Google yourself. [Firecrawl](https://www.firecrawl.dev/) stays the scraper for non-ATS posting pages. A Search Query is a plain search string: open keywords (`"staff engineer" fintech Berlin`) find postings at companies you haven't listed, and `site:` restricts a query to one site (`site:jobs.ashbyhq.com "senior python" remote`).

Edit them on the **Settings → Web Search** tab, or add them to the profile's `search_config.yaml` directly (see `profiles/example/search_config.yaml`). The Settings tab writes the same `providers.web_search` block back to the file; saving there rewrites `search_config.yaml`, so comments in it are lost.

```yaml
providers:
  web_search:
    enabled: false              # true = pre-select it in the web pipeline dialog
    recency: week               # day | week | month
    max_results_per_query: 10
    max_results_per_run: 50
    max_scrapes_per_run: 10     # 0 = never scrape non-ATS pages
    max_listings_per_run: 5     # 0 = never expand listing pages
    queries:
      - 'site:jobs.ashbyhq.com "senior python" remote'
      - 'site:linkedin.com/jobs/view "staff engineer" Berlin'
      - '"staff engineer" fintech Berlin'
```

-   **Opt-in:** every run spends searches, so the CLI runs Web Search only when you name it (`--source web_search`), and the pipeline dialog pre-selects it only when `enabled: true`. It needs `SERPAPI_API_KEY`. Without the key the dialog shows the card disabled.
-   **Search Backend and cost:** `WEB_SEARCH_BACKEND` picks the service that answers your Search Queries: `serpapi` (default) or `firecrawl`. Every SerpApi page costs one SerpApi search, with 10 results per page, so a query at `max_results_per_query: 10` costs one search and one at 50 up to five. Paging stops early on a short page or when the run caps are full. Firecrawl search has a known `/goto` redirect issue; see [docs/PROVIDERS.md](docs/PROVIDERS.md).
-   **Caps:** `max_results_per_query` is the most links taken from the Search Backend for each query (SerpApi pages of 10, one search each). `max_results_per_run` caps how many ATS postings are fetched per run, across all queries. `max_scrapes_per_run` caps how many non-ATS pages are scraped per run (one Firecrawl scrape credit each); set it to `0` to turn scraping off. Postings already in your database (unless archived) are skipped without being fetched or scraped, so they don't use up either cap. `max_listings_per_run` caps how many company boards are expanded from listing pages per run; set it to `0` to turn expansion off. `recency` keeps only results from the past day, week (the default) or month.
-   **ATS postings:** results that link to a single posting on a supported ATS (Greenhouse, Lever, Ashby, Workable, SmartRecruiters, BambooHR, Workday) are fetched from the ATS with a full description, and merge with the same posting found by other providers.
-   **Other posting pages:** LinkedIn job pages, Indeed job pages and company careers pages are scraped through Firecrawl (needs `FIRECRAWL_API_KEY`, whichever Search Backend is active) and become jobs from the schema.org `JobPosting` data most of them embed for Google Jobs. They show up under their site (`linkedin`, `indeed`, or the careers site's domain) and don't merge with the same posting on its ATS. Search pages (LinkedIn job searches, Indeed `/jobs?q=`), blog, news and dated article pages, and social sites are skipped before scraping. Pages that block the scraper or carry no `JobPosting` are dropped but still cost a scrape credit. When Firecrawl rate-limits scraping (429, your plan's per-minute limit), the run pauses scrapes for a minute and tries again; if Firecrawl keeps refusing, scraping stops for that run while searches and ATS fetches carry on.
-   **Listing pages:** a result that lists a company's postings on a supported ATS (`jobs.ashbyhq.com/acme`, `boards.greenhouse.io/acme`) is expanded into that company's whole board, fetched from the ATS for free. A careers index such as `acme.com/careers` is checked for an embedded ATS board (one plain request, no credits) and expanded the same way when the board's name matches the site or the company is in `companies.yaml`; otherwise it's dropped. The pipeline's prefilter narrows a board's jobs before scoring. A company found this way that isn't in `companies.yaml` is logged, so you can add it there to track it with Targeted Boards. Job-board search pages and Workday listings aren't expanded.
-   **Run log:** each query logs its results, resolved (ATS), known (already stored), fetched, scraped, extracted, listings, listed and dropped counts plus `searches=` (search requests that came back with a page), and warns when a query returned results but none became a job. A closing line gives the total searches for the run.

```bash
.venv/bin/python -m src.main --source web_search --dry-run -v
```

To grow `companies.yaml` from an external JSON dataset:

```bash
.venv/bin/python scripts/import_companies.py --input companies.json
```

---

## 🛤️ The Pipeline

Job Radar uses a multi-stage pipeline to ensure efficiency and accuracy:

```mermaid
graph TD
    A[Collect] -->|Poll APIs| B[Deduplicate]
    B -->|Check SQLite| C[Hydrate]
    C -->|Fetch fuller descriptions| D[Pre-filter]
    D -->|Regex Check| E[Score]
    E -->|LLM| F[Report]
    F -->|UI / Reports| G[Opportunity]
    
    style E fill:#f96,stroke:#333,stroke-width:2px
```

1.  **Collect**: Fetches jobs from one or more providers such as `local`, `aggregator`, `remotive`, or `arbeitnow`.
2.  **Deduplicate**: Skips jobs you've already seen.
3.  **Hydrate**: Fetches fuller descriptions for jobs with missing or sparse text.
4.  **Pre-filter**: Matches against your `title_patterns` and `location_patterns`.
5.  **Score**: Sends survivors to the LLM to compute a fit score (0-100).
6.  **Report**: Persists results and updates the dashboard and reports.

---

## 🛠️ Make Commands

| Command | Action |
|---------|--------|
| `make install` | Setup Python venv and install all dependencies. |
| `make dev` | Start the full stack (API + Web) with hot reload. |
| `make lint` | Run the frontend linter and TypeScript typecheck. |
| `make build` | Build the frontend for production. |
| `make start` | Build the frontend, then start the FastAPI server. |
| `make types` | Regenerate TypeScript types from the API spec. |
| `make test` | Run the Python test suite. |
| `make test-cov` | Run the Python test suite with coverage for `src/` and `api/`. |
| `make demo-snapshot` | Export static demo files from the current contents of `data/demo.db` into `web/public/demo-data`. The snapshot now includes application tracker state, applications-page payloads, and demo stats anchored to the latest dataset date. Run `.venv/bin/python -m src.main --profile demo --source local` first if you want fresh demo data. |
| `make readme-header` | Regenerate the README header PNG from its HTML source. |
| `make clean-web`| Remove the frontend node_modules and .next cache. |
| `make clean-db`| Wipe local databases and, if Docker is running, remove `/app/data/*.db` inside the API container. |
| `make clean-db-volume`| Remove the Docker named volume used for API SQLite databases. |

---

## 🔒 Security & Privacy

- **Never commit `.env`** — it contains your LLM API key (`ANTHROPIC_API_KEY` or `GOOGLE_API_KEY`). The `.gitignore` already excludes it, but double-check before pushing. If you accidentally expose a key, revoke it immediately at [console.anthropic.com](https://console.anthropic.com).
- **All data stays local** — job listings, scores, and your `profile_doc.md` are stored only on your machine. Native runs use `data/{profile}.db`; Docker Compose runs keep SQLite databases in the Docker API volume mounted at `/app/data`. The only third-party processing is the LLM API calls (to Anthropic or Google, whichever you configure) used for CV analysis, profile generation, and job scoring, which send the relevant job and profile context needed for those prompts.

## 🙌 Acknowledgments

- Aggregator data derived from [job-board-aggregator](https://github.com/Feashliaa/job-board-aggregator), licensed under [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/).
- Remotive source data provided by [Remotive](https://remotive.com).
- Remote OK source data provided by [Remote OK](https://remoteok.com).
- Hacker News source data provided by [Hacker News](https://news.ycombinator.com) via [Algolia](https://hn.algolia.com).
- Arbeitnow source data provided by [Arbeitnow](https://www.arbeitnow.com).
- We Work Remotely source data provided by [We Work Remotely](https://weworkremotely.com).
- Adzuna source data provided by [Adzuna](https://www.adzuna.com).
- Himalayas source data provided by [Himalayas](https://himalayas.app).
- Jobicy source data provided by [Jobicy](https://jobicy.com).
- Company discovery imports and the example `companies.yaml` profile may include normalized ATS company data derived from [Remotebear](https://github.com/remotebear-io/remotebear), [Awesome Easy Apply](https://github.com/sample-resume/awesome-easy-apply), [remoteintech/remote-jobs](https://github.com/remoteintech/remote-jobs) (ISC), [italiaremote/awesome-italia-remote](https://github.com/italiaremote/awesome-italia-remote) (MIT), and [santifer/career-ops](https://github.com/santifer/career-ops) (MIT).

---

## ⚖️ Legal Notice

Job Radar uses a mix of direct ATS APIs, public job feeds, and optional third-party datasets. Use providers responsibly: respect rate limits, avoid aggressive scraping, and review each source's terms before enabling it in your workflow. `--slow` is available for more conservative ATS runs, and some providers such as Adzuna require their own API credentials.

---

## ❗ Troubleshooting

### ❌ `AI not configured` / API key not found
Ensure you have created a `.env` file in the root directory and that it contains `ANTHROPIC_API_KEY=your_key_here` or `GOOGLE_API_KEY=your_key_here`. If both keys are set, also set `LLM_PROVIDER=anthropic` or `LLM_PROVIDER=gemini`.

### ❌ `ModuleNotFoundError`
Run `make install` again to ensure your Python virtual environment is correctly set up.

---

## 📄 License

Licensed under [GNU AGPL v3.0](https://www.gnu.org/licenses/agpl-3.0.en.html). See [LICENSE](LICENSE). Contributions: see [CLA](CLA.md).
