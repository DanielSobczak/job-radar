"""Web Search Job Provider: runs the profile's Search Queries through Firecrawl search.

Only results that point at a single posting on a supported ATS become jobs. Each is
fetched through the single-job ATS fetchers, so it keeps its real ATS identity and
merges with the same posting found by other Job Providers.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import certifi
import httpx

from src.job_resolver import ResolvedJobRef, resolve_job_ref
from src.models import RawJob
from src.providers.ats_resolvers import SINGLE_JOB_FETCHERS, fetch_supported_job
from src.providers.utils import slugify

if TYPE_CHECKING:
    from src.providers import ProviderContext, ProgressCallback

logger = logging.getLogger(__name__)

FIRECRAWL_SEARCH_URL = "https://api.firecrawl.dev/v2/search"
FIRECRAWL_REQUEST_TIMEOUT = 30
FIRECRAWL_MAX_LIMIT = 100
FIRECRAWL_OUT_OF_CREDITS_STATUS = 402

RECENCY_TBS = {"day": "qdr:d", "week": "qdr:w", "month": "qdr:m"}
DEFAULT_RECENCY = "week"
DEFAULT_MAX_RESULTS_PER_QUERY = 10
DEFAULT_MAX_RESULTS_PER_RUN = 50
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


def _runtime_settings(config: dict[str, Any]) -> tuple[list[str], str, int, int]:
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
    return queries, recency, per_query, per_run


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


class WebSearchProvider:
    name = "web_search"
    display_name = "Web Search"
    description = "Runs your Search Queries through Firecrawl and fetches matching ATS postings. Requires FIRECRAWL_API_KEY."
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
        queries, recency, per_query, per_run = _runtime_settings(config)
        if not queries:
            logger.info("Web Search: no Search Queries in providers.web_search.queries; skipping")
            return []

        tbs = RECENCY_TBS[recency]
        seen: set[tuple[str, str, str]] = set()
        raw_jobs: list[RawJob] = []
        semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)

        try:
            async with httpx.AsyncClient(verify=certifi.where()) as client:
                for index, query in enumerate(queries, start=1):
                    if len(seen) >= per_run:
                        logger.info(
                            "Web Search: max_results_per_run (%d) reached; skipping %d remaining queries",
                            per_run,
                            len(queries) - index + 1,
                        )
                        break

                    try:
                        urls = await _search(client, api_key, query, tbs, per_query)
                    except _OutOfCredits:
                        logger.warning(
                            "Web Search: Firecrawl out of credits; skipping %d remaining queries",
                            len(queries) - index + 1,
                        )
                        break
                    except Exception as exc:
                        logger.warning("Web Search: query %r failed: %s", query, exc)
                        if progress_callback:
                            progress_callback(index, len(queries))
                        continue

                    resolved = [ref for ref in map(resolve_job_ref, urls) if _is_single_posting(ref)]
                    new_refs: list[ResolvedJobRef] = []
                    for ref in resolved:
                        key = (str(ref.platform), str(ref.company_slug), str(ref.job_id))
                        if key in seen or len(seen) >= per_run:
                            continue
                        seen.add(key)
                        new_refs.append(ref)

                    fetched = [
                        job
                        for job in await asyncio.gather(*(_fetch_one(client, semaphore, ref) for ref in new_refs))
                        if job is not None
                    ]
                    raw_jobs.extend(fetched)

                    logger.info(
                        "Web Search: query %r results=%d resolved=%d fetched=%d dropped=%d",
                        query,
                        len(urls),
                        len(resolved),
                        len(fetched),
                        len(urls) - len(resolved),
                    )
                    if urls and not resolved:
                        logger.warning(
                            "Web Search: query %r returned %d results but none resolved to a supported "
                            "ATS posting; it may target an unsupported site",
                            query,
                            len(urls),
                        )

                    if progress_callback:
                        progress_callback(index, len(queries))
        except Exception as exc:
            logger.warning("Web Search: unexpected failure: %s", exc)

        if progress_callback:
            progress_callback(len(queries), len(queries))

        logger.info("Web Search: fetched %d jobs from %d queries", len(raw_jobs), len(queries))
        return raw_jobs
