"""Web Search Job Provider: runs the profile's Search Queries through Firecrawl search.

Results that point at a single posting on a supported ATS are fetched through the
single-job ATS fetchers, so they keep their real ATS identity and merge with the same
posting found by other Job Providers. Other single-posting pages (LinkedIn, Indeed,
company careers pages) are scraped through Firecrawl and become jobs from their
schema.org JobPosting data, under their site's identity.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import certifi
import httpx

from src.job_resolver import ResolvedJobRef, resolve_job_ref
from src.models import RawJob
from src.providers.ats_resolvers import SINGLE_JOB_FETCHERS, fetch_supported_job
from src.providers.utils import slugify
from src.providers.web_posting import PostingPage, posting_page, raw_job_from_page

if TYPE_CHECKING:
    from src.providers import ProviderContext, ProgressCallback

logger = logging.getLogger(__name__)

FIRECRAWL_SEARCH_URL = "https://api.firecrawl.dev/v2/search"
FIRECRAWL_SCRAPE_URL = "https://api.firecrawl.dev/v2/scrape"
FIRECRAWL_REQUEST_TIMEOUT = 30
FIRECRAWL_MAX_LIMIT = 100
FIRECRAWL_OUT_OF_CREDITS_STATUS = 402

RECENCY_TBS = {"day": "qdr:d", "week": "qdr:w", "month": "qdr:m"}
DEFAULT_RECENCY = "week"
DEFAULT_MAX_RESULTS_PER_QUERY = 10
DEFAULT_MAX_RESULTS_PER_RUN = 50
DEFAULT_MAX_SCRAPES_PER_RUN = 10
FETCH_CONCURRENCY = 5


class _OutOfCredits(Exception):
    pass


def _settings(config: dict[str, Any]) -> dict[str, Any]:
    providers = config.get("providers") if isinstance(config.get("providers"), dict) else {}
    settings = providers.get("web_search")
    return settings if isinstance(settings, dict) else {}


def _positive_int(value: Any, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _non_negative_int(value: Any, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number >= 0 else default


@dataclass(frozen=True)
class RuntimeSettings:
    queries: list[str]
    recency: str
    per_query: int
    per_run: int
    scrapes_per_run: int


def runtime_settings(config: dict[str, Any]) -> RuntimeSettings:
    settings = _settings(config)

    raw_queries = settings.get("queries")
    queries = [str(q).strip() for q in raw_queries if str(q).strip()] if isinstance(raw_queries, list) else []

    recency = str(settings.get("recency", DEFAULT_RECENCY)).strip().lower()
    if recency not in RECENCY_TBS:
        logger.warning("Web Search: unknown recency %r; using %r", recency, DEFAULT_RECENCY)
        recency = DEFAULT_RECENCY

    per_query = min(
        _positive_int(settings.get("max_results_per_query"), DEFAULT_MAX_RESULTS_PER_QUERY),
        FIRECRAWL_MAX_LIMIT,
    )
    per_run = _positive_int(settings.get("max_results_per_run"), DEFAULT_MAX_RESULTS_PER_RUN)
    # 0 is valid here: it turns scraping of non-ATS pages off.
    scrapes_per_run = _non_negative_int(settings.get("max_scrapes_per_run"), DEFAULT_MAX_SCRAPES_PER_RUN)
    return RuntimeSettings(queries, recency, per_query, per_run, scrapes_per_run)


def _is_single_posting(ref: ResolvedJobRef) -> bool:
    if ref.platform not in SINGLE_JOB_FETCHERS or not ref.company_slug or not ref.job_id:
        return False
    # Listing pages (e.g. jobs.ashbyhq.com/Acme) resolve with the company slug as the job id.
    if slugify(ref.job_id) == ref.company_slug:
        return False
    # Workday postings live under /job/; BambooHR posting ids are numeric (/careers is the index).
    if ref.platform == "workday":
        return "/job/" in urlparse(ref.url).path
    if ref.platform == "bamboohr":
        return ref.job_id.isdigit()
    return True


def _result_urls(payload: Any) -> list[str]:
    data = payload.get("data") if isinstance(payload, dict) else None
    items = data.get("web") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    return [str(item["url"]) for item in items if isinstance(item, dict) and item.get("url")]


async def _search(
    client: httpx.AsyncClient,
    api_key: str,
    query: str,
    tbs: str,
    limit: int,
) -> list[str]:
    """Return result URLs for one Search Query. Raises _OutOfCredits or httpx errors."""
    response = await client.post(
        FIRECRAWL_SEARCH_URL,
        headers={"Authorization": f"Bearer {api_key}"},
        json={"query": query, "limit": limit, "tbs": tbs},
        timeout=FIRECRAWL_REQUEST_TIMEOUT,
    )
    if response.status_code == FIRECRAWL_OUT_OF_CREDITS_STATUS:
        raise _OutOfCredits()
    response.raise_for_status()
    return _result_urls(response.json())


async def _fetch_one(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    ref: ResolvedJobRef,
) -> RawJob | None:
    async with semaphore:
        try:
            return await fetch_supported_job(client, ref)
        except Exception as exc:
            logger.warning("Web Search: fetch failed for %s: %s", ref.url, exc)
            return None


async def _scrape(client: httpx.AsyncClient, api_key: str, url: str) -> str:
    """Return the page's raw HTML ("" when the site answered with an error). Raises _OutOfCredits or httpx errors."""
    response = await client.post(
        FIRECRAWL_SCRAPE_URL,
        headers={"Authorization": f"Bearer {api_key}"},
        json={"url": url, "formats": ["rawHtml"]},
        timeout=FIRECRAWL_REQUEST_TIMEOUT,
    )
    if response.status_code == FIRECRAWL_OUT_OF_CREDITS_STATUS:
        raise _OutOfCredits()
    response.raise_for_status()
    payload = response.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return ""
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    status = metadata.get("statusCode")
    if isinstance(status, int) and status >= 400:
        return ""
    html = data.get("rawHtml")
    return html if isinstance(html, str) else ""


async def _scrape_one(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    api_key: str,
    page: PostingPage,
) -> RawJob | None:
    """Scrape one posting page. Only _OutOfCredits escapes; any other failure drops the page."""
    async with semaphore:
        try:
            html = await _scrape(client, api_key, page.url)
        except _OutOfCredits:
            raise
        except Exception as exc:
            logger.warning("Web Search: scrape failed for %s: %s", page.url, exc)
            return None
    job = raw_job_from_page(page, html)
    if job is None:
        logger.info("Web Search: no JobPosting data on %s; dropped", page.url)
    return job


class WebSearchProvider:
    name = "web_search"
    display_name = "Web Search"
    description = (
        "Runs your Search Queries through Firecrawl, fetches matching ATS postings and scrapes "
        "other posting pages. Requires FIRECRAWL_API_KEY."
    )
    shows_aggregator_badge = False

    def unavailable_reason(self) -> str | None:
        return None if os.getenv("FIRECRAWL_API_KEY") else "Set FIRECRAWL_API_KEY"

    def selected_by_default(self, config: dict[str, Any]) -> bool:
        # Opt-in: every run spends Firecrawl credits.
        return _settings(config).get("enabled") is True

    async def fetch_jobs(
        self,
        ctx: ProviderContext,
        progress_callback: ProgressCallback = None,
    ) -> list[RawJob]:
        api_key = os.getenv("FIRECRAWL_API_KEY")
        if not api_key:
            logger.info("Web Search: FIRECRAWL_API_KEY not configured; skipping")
            return []

        config = ctx.config if isinstance(ctx.config, dict) else {}
        settings = runtime_settings(config)
        queries = settings.queries
        if not queries:
            logger.info("Web Search: no Search Queries in providers.web_search.queries; skipping")
            return []

        tbs = RECENCY_TBS[settings.recency]
        seen_refs: set[tuple[str, str, str]] = set()
        seen_pages: set[tuple[str, str]] = set()
        raw_jobs: list[RawJob] = []
        semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)

        def caps_reached() -> bool:
            return len(seen_refs) >= settings.per_run and len(seen_pages) >= settings.scrapes_per_run

        try:
            async with httpx.AsyncClient(verify=certifi.where()) as client:
                for index, query in enumerate(queries, start=1):
                    remaining = len(queries) - index + 1
                    if caps_reached():
                        logger.info(
                            "Web Search: max_results_per_run (%d) and max_scrapes_per_run (%d) reached; "
                            "skipping %d remaining queries",
                            settings.per_run,
                            settings.scrapes_per_run,
                            remaining,
                        )
                        break

                    try:
                        urls = await _search(client, api_key, query, tbs, settings.per_query)
                    except _OutOfCredits:
                        logger.warning(
                            "Web Search: Firecrawl out of credits; skipping %d remaining queries", remaining
                        )
                        break
                    except Exception as exc:
                        logger.warning("Web Search: query %r failed: %s", query, exc)
                        if progress_callback:
                            progress_callback(index, len(queries))
                        continue

                    refs = [resolve_job_ref(url) for url in urls]
                    resolved = [ref for ref in refs if _is_single_posting(ref)]
                    pages = [page for page in (posting_page(ref.url) for ref in refs if not ref.platform) if page]

                    # Counts only postings turned away by a full cap: duplicates and pages
                    # skipped because scraping is off (max_scrapes_per_run: 0) don't count.
                    cap_rejected = False

                    new_refs: list[ResolvedJobRef] = []
                    for ref in resolved:
                        key = (str(ref.platform), str(ref.company_slug), str(ref.job_id))
                        if key in seen_refs:
                            continue
                        if len(seen_refs) >= settings.per_run:
                            cap_rejected = True
                            continue
                        seen_refs.add(key)
                        new_refs.append(ref)

                    new_pages: list[PostingPage] = []
                    for page in pages if settings.scrapes_per_run else []:
                        if page.key in seen_pages:
                            continue
                        if len(seen_pages) >= settings.scrapes_per_run:
                            cap_rejected = True
                            continue
                        seen_pages.add(page.key)
                        new_pages.append(page)

                    # A query whose new postings all hit a full cap means later queries would only
                    # spend search credits too (e.g. ATS-only queries once max_results_per_run is full).
                    saturated = cap_rejected and not new_refs and not new_pages

                    fetched = [
                        job
                        for job in await asyncio.gather(*(_fetch_one(client, semaphore, ref) for ref in new_refs))
                        if job is not None
                    ]
                    scrape_results = await asyncio.gather(
                        *(_scrape_one(client, semaphore, api_key, page) for page in new_pages),
                        return_exceptions=True,
                    )
                    extracted = [job for job in scrape_results if isinstance(job, RawJob)]
                    out_of_credits = any(isinstance(result, _OutOfCredits) for result in scrape_results)
                    raw_jobs.extend(fetched)
                    raw_jobs.extend(extracted)

                    logger.info(
                        "Web Search: query %r results=%d resolved=%d fetched=%d scraped=%d extracted=%d dropped=%d",
                        query,
                        len(urls),
                        len(resolved),
                        len(fetched),
                        len(new_pages),
                        len(extracted),
                        len(urls) - len(resolved) - len(pages),
                    )
                    if urls and not resolved and not extracted:
                        logger.warning(
                            "Web Search: query %r returned %d results but none resolved to a supported "
                            "ATS posting or a page with JobPosting data; it may target an unsupported site",
                            query,
                            len(urls),
                        )

                    if progress_callback:
                        progress_callback(index, len(queries))

                    if out_of_credits:
                        logger.warning(
                            "Web Search: Firecrawl out of credits; skipping %d remaining queries", remaining - 1
                        )
                        break
                    if saturated and index < len(queries):
                        logger.info(
                            "Web Search: query %r found only postings over the run caps; skipping %d remaining queries",
                            query,
                            remaining - 1,
                        )
                        break
        except Exception as exc:
            logger.warning("Web Search: unexpected failure: %s", exc)

        if progress_callback:
            progress_callback(len(queries), len(queries))

        logger.info("Web Search: fetched %d jobs from %d queries", len(raw_jobs), len(queries))
        return raw_jobs
