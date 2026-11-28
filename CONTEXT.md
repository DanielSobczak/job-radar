# Job Radar

Finds job postings from many sources, scores them against a candidate profile using an AI model, and presents them on a board.

## Language

**Job Provider**:
A pluggable source of job postings, such as a job board or company careers API.
_Avoid_: Provider (unqualified), source, scraper

**LLM Provider**:
The vendor whose API serves the AI models, such as Anthropic or Google Gemini. One LLM Provider is active at a time.
_Avoid_: Provider (unqualified), vendor, backend, AI

**Model**:
A specific model offered by an LLM Provider, identified by its model name (e.g. `gemini-3.8-flash`).
_Avoid_: engine, LLM

**AI Task**:
A distinct job the app gives to an AI model: scoring, CV wizard analysis, or stats insight.
_Avoid_: feature, call

**Model Assignment**:
The binding of an AI Task to a Model of the active LLM Provider.
_Avoid_: model config, model setting

**Profile**:
One candidate's job search: their profile document, matching rules, company list, and the board of postings found for them. Each **Profile** is searched and scored on its own.
_Avoid_: user, account

**Search Query**:
A plain search string a **Profile** lists for finding postings on the open web, either open keywords or restricted to one site with `site:`.
_Avoid_: search term, keyword, search

**Search Backend**:
The service that runs a **Profile**'s **Search Queries** and returns result links, such as SerpApi or Firecrawl. One Search Backend is active at a time. Scraping the pages it finds is not part of it.
_Avoid_: search provider, search engine, search API

**Run**:
One pass over a **Profile** that collects postings from its **Job Providers**, pre-filters them, and scores the new candidates with the AI model.
_Avoid_: pipeline, scan, fetch, job (a job is a posting)

**Manual Run**:
A **Run** the user starts by hand, from the board or the CLI.
_Avoid_: on-demand run

**Schedule**:
A **Profile**'s opt-in setting that starts a **Run** automatically once a week, on a chosen weekday and time. A **Profile** has at most one **Schedule**.
_Avoid_: cron, timer, scheduled job

**Scheduled Run**:
A **Run** started by a **Profile**'s **Schedule**. It collects from the same **Job Providers** a **Manual Run** selects by default.
_Avoid_: automatic job, background job, cron run
