# Job Providers — Extension Guide

Job Radar collects jobs through pluggable **Job Providers** (in this document, "provider" always means Job Provider; for the service that serves the AI models, see **LLM Provider** in the README). The orchestrator in `src/main.py` stays source-agnostic: it loads one or more providers from `PROVIDER_REGISTRY`, calls `fetch_jobs()`, then runs the shared dedupe, hydration, pre-filter, scoring, and reporting stages.

To add a new source:
1. Implement the `JobProvider` protocol in a new module under `src/providers/`.
2. Register an instance in `src/providers/__init__.py`.

That is enough for the CLI, web UI, and `GET /api/pipeline/providers` to discover it.

---

## Core Abstractions (`src/providers/__init__.py`)

### `ProviderContext`

Passed to every `fetch_jobs()` call:

```python
@dataclass
class ProviderContext:
    companies: dict[str, list[dict[str, Any]]]  # from companies.yaml
    profile_dir: Path                            # profiles/<name>/
    config: dict[str, Any]                       # search_config.yaml + runtime overrides
    is_known_job: Callable[[str, str, str | None], bool] | None = None  # store lookup
```

Notes:
- `config` comes from `search_config.yaml`.
- `is_known_job(ats_platform, job_id, company_slug)` answers whether the store already holds a posting (pass `None` as `company_slug` to match any company). Archived jobs without an application count as not known, because seeing them again revives them. The pipeline passes `Store.is_known_job`; it is `None` when there is no store, so treat a missing lookup as "not known". Only `web_search` uses it today, to keep known postings out of its caps.
- The CLI injects runtime flags into `config["runtime"]`. Today that includes `slow_mode`, which providers such as `local` and `adzuna` use to reduce request rate.

### `ProviderInfo`

Metadata exposed through `GET /api/pipeline/providers`:

```python
@dataclass
class ProviderInfo:
    name: str
    display_name: str
    description: str
    shows_aggregator_badge: bool = False
    unavailable_reason: Optional[str] = None  # e.g. "Set SERPAPI_API_KEY"
    selected_by_default: bool = True          # pre-selected in the pipeline dialog
```

A provider can optionally define `unavailable_reason()` (return a short hint when it can't run, e.g. a missing API key; the pipeline dialog shows its card disabled with that hint and never selects it) and `selected_by_default(config)` (return `False` to leave it unselected in the pipeline dialog unless the profile opts in).

### `JobProvider`

```python
@runtime_checkable
class JobProvider(Protocol):
    name: str
    display_name: str
    description: str
    shows_aggregator_badge: bool

    async def fetch_jobs(
        self,
        ctx: ProviderContext,
        progress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> list[RawJob]:
        ...
```

Provider contract:
- Return `list[RawJob]`.
- Never raise for normal fetch failures; log and return `[]`.
- Do not pre-filter, score, or persist.
- Call `progress_callback(current, total)` when it provides meaningful UI progress.
- Populate the best description you have, but do not own downstream hydration.

---

## Built-in Providers

Current registry order:

| Provider | `name` | Source type |
|----------|--------|-------------|
| `AggregatorProvider` | `aggregator` | Hosted remote-job aggregator dataset |
| `LocalATSProvider` | `local` | Direct ATS APIs for curated companies |
| `RemotiveProvider` | `remotive` | Public Remotive API |
| `RemoteOKProvider` | `remoteok` | Public Remote OK feed |
| `HackerNewsProvider` | `hackernews` | HN "Who is hiring?" comments via Algolia |
| `ArbeitnowProvider` | `arbeitnow` | Arbeitnow API |
| `WeWorkRemotelyProvider` | `weworkremotely` | We Work Remotely feed |
| `AdzunaProvider` | `adzuna` | Adzuna API (requires keys) |
| `HimalayasProvider` | `himalayas` | Himalayas public API |
| `JobicyProvider` | `jobicy` | Jobicy public API |
| `WebSearchProvider` | `web_search` | Search Queries run through the active Search Backend, SerpApi or Firecrawl (opt-in, requires key) |

Providers appear in the web UI in this registration order.

### Web Search (`web_search`)

Runs the candidate's **Search Queries** through a **Search Backend** (`src/providers/search_backends.py`) and turns the results into jobs. `WEB_SEARCH_BACKEND` picks it: `serpapi` (default; `GET https://serpapi.com/search`, key `SERPAPI_API_KEY`) or `firecrawl` (`POST /v2/search`, key `FIRECRAWL_API_KEY`). A backend hands back a query's **Search Results** (link, title, snippet, rank) one page at a time, so the provider handles a page before paying for the next. **Cost:** every SerpApi page is one SerpApi search with 10 results, so `max_results_per_query: 10` is one search per query and 50 is up to five; paging stops early on a short page or when the run caps are full. **Firecrawl stays the scraper:** search results are never scraped inline; non-ATS posting pages are scraped one by one with `POST /v2/scrape`, whichever Search Backend is active, and need `FIRECRAWL_API_KEY`. **Known issue, Firecrawl search:** since about Nov 2026 it has returned `/goto` redirect results instead of posting links on the NAS (not reproduced or captured). Reproduce it with one live search (`WEB_SEARCH_LOG_RESULTS=on` logs the links it returns) and fix it before switching `WEB_SEARCH_BACKEND` back to `firecrawl`. Configured in `search_config.yaml`, either directly or from the Settings page's Web Search tab (`GET|PUT /api/profile/{name}/web-search`):

```yaml
providers:
  web_search:
    enabled: false              # pre-select in the pipeline dialog
    recency: week               # day | week | month -> tbs qdr:d / qdr:w / qdr:m
    max_results_per_query: 10   # links per query; SerpApi pages of 10, one search each (max 100)
    max_results_per_run: 50     # ATS postings fetched per run, across all queries
    max_scrapes_per_run: 10     # non-ATS pages scraped per run; 0 turns scraping off
    max_listings_per_run: 5     # company boards expanded from listing pages per run; 0 turns it off
    queries:
      - 'site:jobs.ashbyhq.com "senior python" remote'
      - '"staff engineer" fintech Berlin'
```

- **Opt-in:** it runs only when named in `--source`, and the pipeline dialog pre-selects it only when `enabled: true`. It needs the active Search Backend's key (`SERPAPI_API_KEY` by default, `FIRECRAWL_API_KEY` for `firecrawl`; env only). Without it, `fetch_jobs()` logs once and returns `[]`, and `unavailable_reason()` returns "Set SERPAPI_API_KEY" (or "Set FIRECRAWL_API_KEY"). An unsupported `WEB_SEARCH_BACKEND` value makes the provider unavailable with a message naming the allowed values. Without `FIRECRAWL_API_KEY`, search still works but non-ATS pages are not scraped.
- **Result to job:** each result URL goes through `resolve_job_ref`, which maps apply-page variants (`…/apply`, `…/application`, Workday `…/apply/applyManually`) and SmartRecruiters `{id}-{title-slug}` paths to the posting itself. Only single postings on a platform in `SINGLE_JOB_FETCHERS` are kept. Kept refs are deduplicated across queries on `(platform, company_slug, job_id)`, capped at `max_results_per_run`, and fetched with `fetch_supported_job`, so every job keeps its real ATS identity and merges with the same posting found by other providers.
- **Non-ATS posting pages** (`src/providers/web_posting.py`): URLs that don't resolve to an ATS go through `posting_page()`, which keeps single postings and skips listing, search and social pages before any credit is spent. Kept pages are keyed by site identity: `ats_platform` is `linkedin`, `indeed` or the page's registrable domain; `job_id` is the LinkedIn `/jobs/view/…<id>`, the Indeed `jk`, or a 16-char hash of the URL without tracking params. Pages are deduplicated across queries on that key, capped at `max_scrapes_per_run`, and scraped with `formats: ["rawHtml"]` (default proxy). The schema.org `JobPosting` JSON-LD supplies title, company (`company_slug = slugify(hiringOrganization.name)`), description, location, `datePosted` and salary. A page without one is dropped. These jobs don't merge with the same posting on its ATS.
- **Listing pages:** a result on an ATS company board that isn't a single posting (e.g. `jobs.ashbyhq.com/<company>`, `<company>.bamboohr.com/careers`) is expanded into the company's whole board through the bulk fetchers in `local_ats.FETCHERS` (`collect_all`). A non-ATS careers index (`is_careers_index()`, e.g. `acme.com/careers`) goes through `ats_detect.detect_ats` (one plain GET with redirects, cached per URL for the run) and is expanded the same way when it embeds or redirects to a supported board. Boards are deduplicated on `(platform, company_slug)` and capped at `max_listings_per_run`. The board is fetched with the company's `companies.yaml` entry when it has one; otherwise its name is humanized from the slug and the run logs a hint to add it. Nothing is written to `companies.yaml`. A job already returned in the run (as a single posting or from another board) is not returned again; a single posting whose identity came from an earlier board is not fetched again. Because `ats_detect` takes the first ATS link on the page, a detected board is expanded only when its slug matches the site's name (`board_matches_site()`: `acme.com` → `acme`, `acmeinc`) or it is in `companies.yaml`, so a job aggregator's `/jobs` page doesn't expand another company's board.
- **Dropped:** Workday listing pages (no bulk fetcher), careers indexes with no detectable ATS, job-board search pages, and anything else that isn't a single posting.
- **Postings already stored:** before an ATS posting or a posting page takes a `max_results_per_run` or `max_scrapes_per_run` slot, the provider asks `ctx.is_known_job` (the pipeline passes `Store.is_known_job`) whether the store already holds it. ATS postings match on `(platform, company_slug, job_id)`; posting pages match on `(site, posting_id)` under any company, because their `company_slug` only exists after scraping. Known postings are skipped, so later queries' new postings get the slots and known pages cost no scrape credit. Archived jobs without an application don't count as known, so seeing one again still revives it. A skipped posting's `last_seen_at` isn't refreshed by the run. Expanded boards are fetched in full as before.
- **Logging and failures:** one log line per query (results, resolved, known, fetched, scraped, extracted, listings, listed, dropped, plus `searches=`, the number of search requests that came back with a page), an info line when a cap turned some of its postings away, and a warning when a query had results but none is on a supported site: no ATS posting, no already-stored posting, and no page or board that became a job in this run (whichever query found it first). A failing query or scrape is skipped. Searching stops early only once all three run caps are full. The Search Backend running out (a SerpApi 429 or a Firecrawl search 402) stops the remaining queries and keeps the jobs found so far; the log says how many queries never got a search. A Firecrawl scrape 402 turns off only scraping for the rest of the run: searches and ATS fetches carry on. A Firecrawl scrape 429 (the plan's per-minute scrape limit is spent; 10 a minute on the Free plan) holds every scrape back for Firecrawl's `Retry-After`, or a minute when it gives none, then tries the page again; pages that hit the limit during a hold share it. A page still refused after two retries, or a `Retry-After` over two minutes, turns scraping off the same way as a 402. A closing line reports the Search Backend, jobs, queries and total searches (`Web Search (SerpApi): fetched N jobs from M queries, K searches`).
- **Search Result log:** with `WEB_SEARCH_LOG_RESULTS=on` (env only; also `1`, `true`, `yes`), each page that comes back is logged at INFO before it's handled: a header (`Web Search results: SerpApi query='…' recency=week page=1 (10 results) google_url=…`), then one line per Search Result (`Web Search result: query='…' #1 'title' | link | 'snippet'`). Ranks count across a query's pages. `google_url` is the Google search SerpApi ran (Firecrawl has none). A page with no results still gets its header, a page cut short by `max_results_per_query` says how many it cut (`(5 results; max_results_per_query cut 5)`), and a failed request gets no header. Off by default. It's for comparing results with your own Google searches; it doesn't say what Web Search did with each result.

---

## Writing a New Provider

### Minimal example

```python
from __future__ import annotations

from datetime import datetime, timezone

import httpx

from src.models import RawJob
from src.providers import ProviderContext, slugify


class ExampleProvider:
    name = "example"
    display_name = "Example Jobs"
    description = "Fetches jobs from Example's public API."
    shows_aggregator_badge = False

    async def fetch_jobs(self, ctx: ProviderContext, progress_callback=None) -> list[RawJob]:
        jobs: list[RawJob] = []
        now = datetime.now(timezone.utc).isoformat()
        config = ctx.config.get("example", {}) if isinstance(ctx.config, dict) else {}
        query = config.get("query", "")

        async with httpx.AsyncClient() as client:
            response = await client.get("https://api.example.com/jobs", params={"q": query})
            response.raise_for_status()
            payload = response.json()

        for item in payload.get("results", []):
            jobs.append(
                RawJob(
                    ats_platform="example",
                    company_slug=slugify(item.get("company", "example")),
                    company_name=item.get("company", "Example"),
                    job_id=str(item["id"]),
                    title=item.get("title", ""),
                    location=item.get("location", ""),
                    url=item.get("url", ""),
                    description=item.get("description", ""),
                    posted_at=item.get("posted_at"),
                    fetched_at=now,
                )
            )

        if progress_callback:
            progress_callback(len(jobs), len(jobs))

        return jobs
```

Register it in `src/providers/__init__.py`:

```python
from src.providers.example import ExampleProvider

register(ExampleProvider())
```

The provider will then work in:
- `python -m src.main --source example`
- `GET /api/pipeline/providers`
- the pipeline trigger dialog in the web UI

### Provider-specific config

Read provider config from `ctx.config`. Document the expected keys against `search_config.yaml`, for example:

```yaml
example:
  query: "qa automation"
  location: "Germany"
  limit: 50
```

### Provider metadata

If your provider exposes upstream freshness or version metadata, store it on the provider instance after `fetch_jobs()`. The orchestrator will persist values such as `last_updated` when present.

---

## Description Hydration

Providers are not responsible for full description hydration. Return the best description you have and let the shared hydration layer handle the rest.

Important current behavior:
- Jobs with missing descriptions are hydrated downstream.
- Jobs with **sparse** descriptions are also hydrated downstream.
- Short source text can be merged into the hydrated description instead of being discarded.

This logic lives in `src/description_hydration.py` and is applied by the pipeline after collection.

Practical guidance:
- Always return the canonical posting URL in `url`.
- Return `description=""` when the source truly has no usable text.
- Do not try to reimplement HTML or JSON-LD fallback scraping in the provider itself.

---

## Registry API

```python
from src.providers import PROVIDER_REGISTRY, get_all_info, register

provider = PROVIDER_REGISTRY["local"]
infos = get_all_info()
register(MyProvider())
```

---

## API Endpoint

`GET /api/pipeline/providers?profile=<name>` returns all registered providers in registration order. `selected_by_default` follows that profile's `search_config.yaml` (default profile: `default`):

```json
[
  {
    "name": "aggregator",
    "display_name": "Global Aggregator",
    "description": "Broad market remote scan",
    "shows_aggregator_badge": true,
    "unavailable_reason": null,
    "selected_by_default": true
  },
  {
    "name": "local",
    "display_name": "Tracked Companies",
    "description": "Direct ATS fetch from companies.yaml",
    "shows_aggregator_badge": false,
    "unavailable_reason": null,
    "selected_by_default": true
  }
]
```

---

## Implementation Checklist

- [ ] Create a provider module under `src/providers/`
- [ ] Expose `name`, `display_name`, `description`, and `shows_aggregator_badge`
- [ ] Implement `fetch_jobs()` as `async` and return `list[RawJob]`
- [ ] Handle normal upstream failures without crashing the run; log and return `[]` or a partial list
- [ ] Call `progress_callback(current, total)` when the source can report meaningful progress
- [ ] Set `ats_platform` to a stable source identifier on every `RawJob`
- [ ] Set `job_id` to a stable unique ID within that platform
- [ ] Set `url` to the canonical posting URL so downstream hydration has a reliable target
- [ ] Return the best available description text, or `""` if the source truly does not provide usable content
- [ ] Register the provider in `src/providers/__init__.py`
- [ ] Add parser or normalization tests with mocked payloads, not live network calls
- [ ] Verify the provider works in `python -m src.main --source <name> --dry-run`
- [ ] Document any required environment variables or config keys
