# API Contract — Job Radar

All endpoints are prefixed with `/api/`. The source of truth is the FastAPI OpenAPI schema plus the Pydantic models in `api/models.py`. Frontend types are generated into `web/src/lib/api/types.ts` with `make types`.

Base URL:
- Development: `http://localhost:8000`
- Production: same origin

## Core Types

```typescript
type ATSPlatform = 'greenhouse' | 'lever' | 'ashby' | 'workable'
type JobStatus = 'new' | 'scored' | 'dismissed' | 'archived'
type ApplyPriority = 'high' | 'medium' | 'low' | 'skip'
type ApplicationStatus =
  | 'applied'
  | 'screening'
  | 'interviewing'
  | 'offer'
  | 'accepted'
  | 'rejected_by_company'
  | 'rejected_by_user'
  | 'ghosted'

interface ScoreBreakdown {
  dimensions: {
    tech_stack_match: number
    seniority_match: number
    remote_location_fit: number
    growth_potential: number
  }
  key_matches: string[]
  red_flags: string[]
  fit_category?: string | null
  apply_priority: ApplyPriority
  provenance?: { llm_provider: string; model: string } | null // LLM Provider and Model that scored the job; null for jobs scored before provenance was recorded
}

interface JobResponse {
  id: number
  ats_platform: ATSPlatform
  company_slug: string
  company_name: string
  title: string
  location: string
  url: string
  posted_at?: string | null
  first_seen_at: string
  last_seen_at?: string | null
  fit_score?: number | null
  score_reasoning?: string | null
  score_breakdown?: ScoreBreakdown | null
  scored_at?: string | null
  status: JobStatus
  application_status?: ApplicationStatus | null
  applied_at?: string | null
  notes?: string | null
  next_stage_label?: string | null
  next_stage_date?: string | null
  next_stage_canonical_phase?: ApplicationStatus | null
  next_stage_note?: string | null
  source?: string | null
  dismissal_reason?: string | null
  match_tier?: string | null
  salary?: string | null
  salary_min?: number | null
  salary_max?: number | null
  salary_currency?: string | null
  is_sparse: boolean
  company_quality_signals: string[]
  workplace_type?: string | null
  raw_location?: string | null
  duplicate_count: number            // Duplicate Postings linked to this posting; 0 unless it is a Primary Posting
  primary_posting_id?: number | null // Primary Posting's id when this is a Duplicate Posting, otherwise null
}

interface DuplicateLocation {
  id: number
  title: string
  location: string // dropped title segment when the Duplicate Posting's title has one, otherwise its location field
  url: string
}

interface JobDetailResponse extends JobResponse {
  description?: string | null
  duplicates: DuplicateLocation[] // a Primary Posting's Duplicate Postings sorted by location; empty otherwise
}

interface JobListResponse {
  jobs: JobResponse[]
  total: number
  page: number
  pages: number
  per_page: number
}

interface StatsOverview {
  total_jobs: number
  new_today: number
  total_new_today: number
  high_priority_today: number
  new_this_week: number
  last_pipeline_run_at?: string | null
  scored: number
  pending: number
  applied: number
  dismissed: number
  archived: number
  score_distribution: Record<string, number>
  apply_priority_counts: Record<string, number>
}

interface ApplicationEventResponse {
  id: number
  job_id: number
  event_type: 'stage' | string
  lifecycle_state: 'completed' | 'scheduled'
  canonical_phase: ApplicationStatus
  stage_label: string
  occurred_at?: string | null
  scheduled_for?: string | null
  status: string
  note?: string | null
  created_at: string
}

interface TimelineResponse {
  events: ApplicationEventResponse[]
}

interface ApplicationJobResponse extends JobResponse {
  days_since_applied?: number | null
  latest_stage_label?: string | null
}

interface ApplicationListResponse {
  jobs: ApplicationJobResponse[]
  total: number
  page: number
  pages: number
  per_page: number
}

interface ApplicationStatsResponse {
  total: number
  active_count: number
  offers_count: number
  response_rate: number
  avg_time_to_response_days?: number | null
  status_counts: Record<string, number>
  weekly_velocity: { week: string; applications: number }[]
  funnel: {
    applied: number
    screening: number
    interviewing: number
    offer: number
    accepted: number
  }
  outcome_breakdown: Record<string, number>
  source_breakdown: Record<string, number>
  top_companies: {
    company_name: string
    applications: number
    furthest_stage: string
    avg_score?: number | null
  }[]
}

interface ImportJobResponse {
  job_id?: number | null
  fetched: boolean
  needs_manual_entry: boolean
  already_tracked: boolean
  job?: JobResponse | null
}
```

Key model split:
- `status` is the board-level state for discovery workflow: `new`, `scored`, `dismissed`, `archived`
- `application_status` is the tracker state for active applications and outcomes

## Jobs

### `GET /api/jobs`

Paginated job list for the board. Each job carries `duplicate_count` (computed in the same query) and `primary_posting_id`. Duplicate Postings are dismissed, so they only appear when `status` includes `dismissed` or is omitted.

Query parameters:

| Param | Type | Default | Notes |
|---|---|---:|---|
| `profile` | string | `default` | Profile name |
| `status` | string | all | Comma-separated board statuses: `new,scored,dismissed,archived` |
| `tracked_mode` | string | `all` | `all`, `only`, `exclude` |
| `min_score` | int | — | `0-100` |
| `max_score` | int | — | `0-100` |
| `priority` | string | — | `high`, `medium`, `low`, `skip` |
| `company` | string | — | Case-insensitive substring |
| `search` | string | — | Title/company search |
| `sort` | string | `score` | `score`, `date`, `company` |
| `order` | string | `desc` | `asc`, `desc` |
| `page` | int | `1` | Minimum `1` |
| `per_page` | int | `50` | Maximum `200` |
| `days` | int | — | First seen within last N days |
| `is_sparse` | bool | — | Filter sparse descriptions |
| `today_only` | bool | — | Restrict to items first seen today |

Response: `JobListResponse`

### `GET /api/jobs/{job_id}`

Single job with full description. For a Primary Posting, `duplicates` lists its Duplicate Postings (`{id, title, location, url}`, sorted by `location`) and `duplicate_count` is their number. For a Duplicate Posting, `primary_posting_id` is its Primary's id.

Response: `JobDetailResponse`

### `DELETE /api/jobs/{job_id}`

Hard-deletes a manually imported job. Only allowed when `source === "manual"`.

Response:

```json
{ "ok": true, "id": 42 }
```

### `PATCH /api/jobs/{job_id}/status`

Updates the board-level job state.

Body:

```json
{ "status": "dismissed" }
```

Allowed values: `new`, `scored`, `dismissed`, `archived`

### `POST /api/jobs/{job_id}/rescore`

Triggers rescoring for a single job.

Returns `503` with an `AI not configured: ...` detail, and starts nothing, when the active LLM Provider's key or scoring Model isn't set up.

Response:

```json
{ "run_id": "..." }
```

### `GET /api/jobs/rescore/preview`

Previews how many jobs a scoped rescore would target.

`failed_recent` selects jobs whose latest scoring attempt failed during the lookback window. It also recognizes legacy failures stored as zero-fit scores on recently discovered jobs.

Query params:

| Param | Values | Default |
| --- | --- | --- |
| `scope` | `failed_recent`, `unscored_new`, `recent_scored`, `all` | `failed_recent` |
| `days` | `1-365` | `7` |

Response:

```json
{
  "scope": "failed_recent",
  "days": 7,
  "count": 12,
  "sample_jobs": [{ "id": 42, "title": "Backend Engineer", "company_name": "Example" }]
}
```

### `POST /api/jobs/rescore`

Triggers scoped bulk rescoring.

Returns `503` with an `AI not configured: ...` detail, and starts nothing, when the active LLM Provider's key or scoring Model isn't set up.

Request:

```json
{ "scope": "failed_recent", "days": 7 }
```

Response:

```json
{ "run_id": "..." }
```

## Application Tracker

### `GET /api/applications`

Paginated tracked-application list for `/applications`.

Query parameters:

| Param | Type | Default | Notes |
|---|---|---:|---|
| `profile` | string | `default` | Profile name |
| `status` | string | all | Comma-separated application statuses |
| `search` | string | — | Searches title, company, notes |
| `sort` | string | `next_stage_date` | `next_stage_date`, `applied_date`, `company`, `status` |
| `order` | string | `asc` | `asc`, `desc` |
| `page` | int | `1` | Minimum `1` |
| `per_page` | int | `50` | Maximum `200` |

Response: `ApplicationListResponse`

### `GET /api/applications/stats`

Tracker analytics for the applications page.

Response: `ApplicationStatsResponse`

### `PATCH /api/jobs/{job_id}/application-status`

Moves a job into the tracker or advances/closes the tracked application.

Body:

```json
{
  "application_status": "screening",
  "note": "Recruiter phone screen confirmed",
  "occurred_at": "2026-04-22"
}
```

The backend enforces allowed transitions. Invalid transitions return `422`.

### `PATCH /api/jobs/{job_id}/applied-at`

Sets or edits the application date for a tracked job.

Body:

```json
{ "applied_at": "2026-04-15" }
```

### `PATCH /api/jobs/{job_id}/response-date`

Creates or updates the first response milestone.

Body:

```json
{ "response_date": "2026-04-18" }
```

Response: `ApplicationEventResponse`

### `DELETE /api/jobs/{job_id}/application-status`

Removes the job from the tracker and clears derived tracker state.

Response: `JobResponse`

### `PATCH /api/jobs/{job_id}/notes`

Stores tracker notes shown in the job detail notes panel.

Body:

```json
{ "notes": "Prep notes, recruiter context, follow-ups" }
```

### `PATCH /api/jobs/{job_id}/next-stage`

Creates or updates the upcoming scheduled stage.

Body:

```json
{
  "canonical_phase": "interviewing",
  "stage_label": "Technical interview",
  "scheduled_for": "2026-04-25",
  "note": "Panel with EM + senior IC",
  "mark_responded": true,
  "response_date": "2026-04-22"
}
```

If `mark_responded` is true, `response_date` is required.

### `GET /api/jobs/{job_id}/timeline`

Returns the full application timeline, including completed and scheduled events.

Response: `TimelineResponse`

### `POST /api/jobs/{job_id}/timeline`

Adds a completed timeline step.

Body:

```json
{
  "canonical_phase": "interviewing",
  "stage_label": "Take-home task",
  "occurred_at": "2026-04-20",
  "note": "Submitted same day"
}
```

The first completed event for a tracked job must be `applied`.

### `PATCH /api/jobs/{job_id}/timeline/{event_id}`

Edits a timeline event. Depending on event type and lifecycle state, callers can update:
- `canonical_phase`
- `stage_label`
- `occurred_at`
- `scheduled_for`
- `created_at`
- `note`

Response: `ApplicationEventResponse`

### `DELETE /api/jobs/{job_id}/timeline/{event_id}`

Deletes a timeline event. The backend blocks destructive edits that would leave a tracked job without any completed events or without any `applied` event.

Response: `TimelineResponse`

### `POST /api/applications/import`

Imports an application from a job URL. If Job Radar can identify and fetch the job, it either re-tracks an existing row or creates tracker state for it.

Body:

```json
{
  "url": "https://boards.greenhouse.io/acme/jobs/123",
  "applied_at": "2026-04-14",
  "notes": "Applied via referral",
  "track_company_in_pipeline": true
}
```

Response: `ImportJobResponse`

### `POST /api/applications/import/manual`

Manual fallback when URL import cannot fully resolve a job.

Body:

```json
{
  "company_name": "Acme",
  "title": "Senior QA Engineer",
  "location": "Remote EU",
  "url": "https://example.com/jobs/123",
  "applied_at": "2026-04-14",
  "description": "Copied from the job post",
  "notes": "Applied manually",
  "track_company_in_pipeline": false
}
```

Response: `ImportJobResponse`

## Stats

### `GET /api/stats`

Dashboard aggregate counters.

Response: `StatsOverview`

### `GET /api/stats/trends`

Time-series and chart payloads for the stats page.

Query parameters:

| Param | Type | Default |
|---|---|---:|
| `profile` | string | `default` |
| `days` | int | `30` |

### `GET /api/stats/dismissed`

Dismissal reason breakdown.

### `GET /api/stats/market`

Structured market intelligence payload.

### `GET /api/stats/insights`

Cached narrative market insights. Returns `503` with an `AI not configured: ...` detail when no API key is set, the LLM Provider's SDK isn't installed, or the stats Model is foreign. Returns `502` with `{LLM Provider} Rate Limit exceeded` when the LLM Provider rate-limits the request, and `502` with `{LLM Provider} API Error: ...` for any other LLM Provider error (rate limits stay `502`, not `429`).

Query parameters:

| Param | Type | Default | Notes |
|---|---|---:|---|
| `profile` | string | `default` | Profile name |
| `days` | int | `30` | Analysis window |
| `force` | bool | `false` | Regenerates via the active LLM Provider when true |

## AI Configuration

### `GET /api/ai-config`

The active LLM Provider and the Model for each AI Task. Never includes an API key. Always returns `200`; a missing or ambiguous key is reported in the body so the UI can show an "AI not configured" state.

Query parameters:

| Param | Type | Default | Notes |
|---|---|---:|---|
| `profile` | string | `default` | Profile name |

```ts
interface AiConfig {
  configured: boolean
  provider: string | null               // "anthropic" | "gemini"
  provider_display_name: string | null  // e.g. "Gemini"
  models: { scoring: string; wizard: string; stats: string } | null
  overrides: Record<string, string>     // Settings Model overrides by AI Task, e.g. { "scoring": "gemini-custom" }
  model_errors: Record<string, string>  // AI Task -> why its Model can't be used (empty when fine); the AI Task is unavailable, the others are not
  scoring_from_profile: boolean         // true when the profile YAML sets scoring.model, so models.scoring is that Model
  error: string | null                  // why AI is not configured as a whole: no or ambiguous key, unknown LLM_PROVIDER, SDK not installed
}
```

`models` is the Model each AI Task resolves to for the requested `profile`. Scoring precedence is the profile's `search_config.yaml` `scoring.model`, then the Settings override, then `SCORING_MODEL`, then the LLM Provider default; `scoring_from_profile` is `true` when the profile's Model is the one reported. Profiles generated by the CV wizard and the shipped example and demo profiles set no `scoring.model`. If the profile's `scoring.model` doesn't belong to the active LLM Provider, the response is still `200` with `configured: true`, and `model_errors` has a `scoring` entry such as `Model 'claude-haiku-5-5' (from profile YAML `scoring.model`) does not belong to LLM Provider 'gemini'.` `models.scoring` still shows that configured Model so Settings can display it, and only scoring is unavailable: the wizard and stats insight keep working. The same applies to a foreign `SCORING_MODEL`, `WIZARD_MODEL`, `STATS_MODEL` or Settings override for its own AI Task. `configured: false` with an `error` is reserved for problems that affect every AI Task `overrides` lists only the Settings overrides and is returned even when AI is not configured, so a stale override can still be cleared.

### `PUT /api/ai-config/models/{task}`

Sets or clears the Settings Model override for one AI Task. `task` is `scoring`, `wizard` or `stats`. API keys can't be set here.

Query parameters:

| Param | Type | Default | Notes |
|---|---|---:|---|
| `profile` | string | `default` | Profile name |

Body:

```json
{ "model": "gemini-3.8-flash" }
```

An empty or `null` `model` clears the override. Returns the updated `AiConfig`.

Errors:

- `422` when the Model doesn't belong to the active LLM Provider (`detail` names both), or when the LLM Provider can't be resolved, such as both keys set without `LLM_PROVIDER`
  (a missing SDK is reported the same way, naming the pip package to install)

The wizard's `POST /api/wizard/analyze-cv` returns `503` with an `AI not configured: ...` detail when the key is missing or the SDK isn't installed, `502` with `{LLM Provider} Rate Limit exceeded` on a rate limit, and `502` with `{LLM Provider} API Error: ...` for other LLM Provider errors.

## Pipeline

### `GET /api/pipeline/providers`

Returns available job source providers for the run dialog.

Query: `profile` (default `default`). Each provider has `unavailable_reason` (a short hint such as `"Set SERPAPI_API_KEY"`, or `null`) and `selected_by_default` (from the profile's `search_config.yaml`; Web Search is `true` only when `providers.web_search.enabled` is `true`). Web Search's `description` and `unavailable_reason` follow the active Search Backend, chosen by the `WEB_SEARCH_BACKEND` env var (`serpapi` by default, or `firecrawl`): the description names the service, and the reason is `"Set SERPAPI_API_KEY"` or `"Set FIRECRAWL_API_KEY"` for that backend's missing key. For an unsupported value the description is neutral and the reason is `"Unsupported WEB_SEARCH_BACKEND '<value>' (serpapi, firecrawl)"`.

### `POST /api/pipeline/run`

Starts the pipeline.

A run that will score (`dry_run: false`) returns `503` with an `AI not configured: ...` detail, and starts nothing, when the active LLM Provider's key or scoring Model isn't set up. A dry run (fetch only) needs no key and is still accepted.

Body:

```json
{
  "profile": "default",
  "sources": ["aggregator", "local"],
  "dry_run": false
}
```

### `GET /api/pipeline/status/{run_id}`

Polling endpoint for run progress. When a Run finishes, `stats` holds the counts the Run reported: `new_jobs`, `scored` and, after a scoring Run, `good_matches` (the number of scored jobs at or above the minimum score).

### `POST /api/pipeline/cancel/{run_id}`

Cancels a running pipeline.

### `GET /api/pipeline/active`

Returns active run state for the current profile.

### `GET /api/pipeline/aggregator/status`

Returns the freshness state of the aggregator snapshot.

## Profile, Wizard, Companies

### Profile endpoints

- `POST /api/profile/{name}`
- `GET /api/profiles`
- `GET|PUT /api/profile/{name}/yaml`
- `GET|PUT /api/profile/{name}/doc`
- `GET|PUT /api/profile/{name}/scoring-philosophy`
- `GET|PUT /api/profile/{name}/web-search`
- `GET|PUT /api/profile/{name}/schedule`

`/web-search` reads and writes the `providers.web_search` block of `search_config.yaml`: `enabled`, `recency` (`day` | `week` | `month`), `max_results_per_query` (1 to 100), `max_results_per_run` (at least 1), `max_scrapes_per_run` (0 or more), `max_listings_per_run` (0 or more) and `queries` (blank strings are dropped). `GET` fills missing fields with the provider's defaults. `PUT` keeps every other key in the file, including unknown keys under `web_search`, and rewrites the file with `yaml.dump`, so comments are lost. Both return the effective settings plus three read-only fields: `unavailable_reason` (e.g. `"Set SERPAPI_API_KEY"`, or `null`), `search_backend` (the active Search Backend's display name, `"SerpApi"` or `"Firecrawl"`, or `null` when `WEB_SEARCH_BACKEND` is unsupported) and `scraping_unavailable_reason` (`"Set FIRECRAWL_API_KEY"` when page scraping is off, else `null`). The `PUT` body doesn't take these fields; the Search Backend is deployment config and can't be written through the API. No API key is ever exposed. They return 404 for an unknown profile or one without a `search_config.yaml`, and 422 for invalid fields or when `search_config.yaml` is not valid YAML (the file is left untouched).

`/schedule` reads and writes the Profile's weekly Schedule, which is stored in the Profile's database, not in `search_config.yaml`, so saving the CV wizard never changes it. `PUT` takes `{ enabled: boolean, weekday: "monday" | ... | "sunday", time: "HH:MM", timezone: string }` (24-hour time; `timezone` is an IANA name such as `Europe/Warsaw`; the Settings page sends the browser's). Both return `{ enabled, weekday, time, timezone, next_run_at, last_run }`. A Profile that was never saved reads as disabled, `monday`, `07:00`, `timezone: null`, `next_run_at: null`. `next_run_at` is ISO 8601 with an offset and is null while disabled; when a missed slot is waiting to be caught up it is that slot's time, which may be in the past. While a Scheduled Run is under way in this server process it is the slot after the running one. Turning the Schedule on, or changing its weekday, time or timezone, ignores earlier slots; saving identical values keeps a pending catch-up. `last_run` is the outcome of the last Scheduled Run that finished, or `null` before any has: `{ started_at, finished_at, status: "done" | "error" | "cancelled", new_jobs, scored, good_matches, error }` (times are ISO 8601 with an offset; the counts are integers or `null` when unknown; `error` is the failure reason or `null`). A Scheduled Run that cannot launch (AI not configured, or no default Job Providers) is recorded as an `error` outcome with the reason. A Run cut off by a server shutdown records nothing, so the previous outcome stays until its catch-up Run finishes. The outcome is stored in the Profile's database and survives restarts. They return 404 for an unknown profile and 422 for an unknown weekday, a malformed time or a timezone that cannot be resolved.

### Wizard endpoints

- `POST /api/wizard/analyze-cv`
- `POST /api/wizard/generate-profile`
- `POST /api/wizard/refine-profile`
- `POST /api/wizard/save-profile`
- `GET /api/wizard/state`
- `GET /api/wizard/template`

### Company tracking endpoints

- `GET /api/companies/{profile}`
- `POST /api/companies/{profile}`
- `PATCH /api/companies/{profile}/{platform}/{slug}`
- `DELETE /api/companies/{profile}/{platform}/{slug}`

## Notes

- `JobResponse` now carries both board-level data and derived tracker fields.
- Tracker timeline events are the history model; job-level tracker fields are projections used for list and detail views.
- Demo mode implements `/api/applications`, `/api/applications/stats`, `/api/jobs/{id}/timeline`, and rebased `/api/stats` behavior through `web/src/lib/api/demo-fetch.ts`.
