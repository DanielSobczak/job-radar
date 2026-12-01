"""Web Search Job Provider: runs the profile's Search Queries through the active Search Backend.

Results that point at a single posting on a supported ATS are fetched through the
single-job ATS fetchers, so they keep their real ATS identity and merge with the same
posting found by other Job Providers. Other single-posting pages (LinkedIn, Indeed,
company careers pages) are scraped through Firecrawl (whichever Search Backend is
active) and become jobs from their
schema.org JobPosting data, under their site's identity. Listing pages on an ATS
company board, and careers indexes whose ATS can be detected, are expanded into the
company's whole board through the bulk ATS fetchers.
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

from src.ats_detect import detect_ats
from src.job_resolver import ResolvedJobRef, resolve_job_ref
from src.models import RawJob
from src.providers import local_ats
from src.providers.ats_resolvers import SINGLE_JOB_FETCHERS, _humanize_slug, fetch_supported_job
from src.providers.search_backends import (
    RECENCY_TBS,
    FIRECRAWL_OUT_OF_CREDITS_STATUS,
    FIRECRAWL_REQUEST_TIMEOUT,
    SearchBackend,
    SearchError,
    SearchOutOfCredits,
    SearchPage,
    active_backend,
    selected_backend,
)
from src.providers.utils import slugify
from src.providers.web_posting import (
    PostingPage,
    board_matches_site,
    is_careers_index,
    posting_page,
    raw_job_from_page,
)

if TYPE_CHECKING:
    from src.providers import ProviderContext, ProgressCallback

logger = logging.getLogger(__name__)

FIRECRAWL_SCRAPE_URL = "https://api.firecrawl.dev/v2/scrape"
SCRAPE_KEY_ENV = "FIRECRAWL_API_KEY"
LOG_RESULTS_ENV = "WEB_SEARCH_LOG_RESULTS"
LOG_RESULTS_ON = {"on", "1", "true", "yes"}

MAX_RESULTS_PER_QUERY = 100
DEFAULT_RECENCY = "week"
DEFAULT_MAX_RESULTS_PER_QUERY = 10
DEFAULT_MAX_RESULTS_PER_RUN = 50
DEFAULT_MAX_SCRAPES_PER_RUN = 10
DEFAULT_MAX_LISTINGS_PER_RUN = 5
FETCH_CONCURRENCY = 5
SCRAPE_RATE_LIMITED_STATUS = 429
# Firecrawl's scrape limits are per minute, so a rate-limited scrape waits a minute unless told otherwise.
SCRAPE_RATE_LIMIT_WAIT = 60
# A longer Retry-After is a limit worth giving up on for this run, not waiting out.
SCRAPE_RATE_LIMIT_MAX_WAIT = 120
SCRAPE_RATE_LIMIT_RETRIES = 2

_sleep = asyncio.sleep


class _ScrapeOutOfCredits(Exception):
    """Firecrawl refused a scrape (402). Distinct from SearchOutOfCredits, which ends searching."""


class _ScrapeRateLimited(Exception):
    """Firecrawl refused a scrape (429): the account's per-minute scrape limit is spent."""

    def __init__(self, wait: int) -> None:
        super().__init__(f"rate-limited for {wait}s")
        self.wait = wait


def _retry_after(response: httpx.Response) -> int:
    """Seconds Firecrawl's Retry-After says to wait, or a minute when it doesn't say."""
    try:
        seconds = int(response.headers.get("retry-after", ""))
    except ValueError:
        return SCRAPE_RATE_LIMIT_WAIT
    return seconds if seconds > 0 else SCRAPE_RATE_LIMIT_WAIT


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
    listings_per_run: int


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
        MAX_RESULTS_PER_QUERY,
    )
    per_run = _positive_int(settings.get("max_results_per_run"), DEFAULT_MAX_RESULTS_PER_RUN)
    # 0 is valid here: it turns scraping of non-ATS pages off.
    scrapes_per_run = _non_negative_int(settings.get("max_scrapes_per_run"), DEFAULT_MAX_SCRAPES_PER_RUN)
    # 0 turns expansion of listing pages off.
    listings_per_run = _non_negative_int(settings.get("max_listings_per_run"), DEFAULT_MAX_LISTINGS_PER_RUN)
    return RuntimeSettings(queries, recency, per_query, per_run, scrapes_per_run, listings_per_run)


def _log_results_enabled() -> bool:
    return os.getenv(LOG_RESULTS_ENV, "").strip().lower() in LOG_RESULTS_ON


def _log_search_page(backend: SearchBackend, query: str, recency: str, number: int, page: SearchPage) -> None:
    """Log a page's Search Results as the Search Backend returned them, to compare with Google by hand."""
    count = f"{len(page.results)} results"
    if page.trimmed:
        count += f"; max_results_per_query cut {page.trimmed}"
    google_url = f" google_url={page.google_url}" if page.google_url else ""
    logger.info(
        "Web Search results: %s query=%r recency=%s page=%d (%s)%s",
        backend.display_name,
        query,
        recency,
        number,
        count,
        google_url,
    )
    for result in page.results:
        logger.info(
            "Web Search result: query=%r #%d %r | %s | %r",
            query,
            result.position,
            result.title,
            result.url,
            result.snippet,
        )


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


def _board(ref: ResolvedJobRef) -> tuple[str, str] | None:
    """The (platform, company_slug) of an ATS company board, when the result lists its postings."""
    if ref.platform in local_ats.FETCHERS and ref.company_slug and not _is_single_posting(ref):
        return (ref.platform, ref.company_slug)
    return None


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
    """Return the page's raw HTML ("" when the site answered with an error).

    Raises _ScrapeOutOfCredits, _ScrapeRateLimited or httpx errors.
    """
    response = await client.post(
        FIRECRAWL_SCRAPE_URL,
        headers={"Authorization": f"Bearer {api_key}"},
        json={"url": url, "formats": ["rawHtml"]},
        timeout=FIRECRAWL_REQUEST_TIMEOUT,
    )
    if response.status_code == FIRECRAWL_OUT_OF_CREDITS_STATUS:
        raise _ScrapeOutOfCredits()
    if response.status_code == SCRAPE_RATE_LIMITED_STATUS:
        raise _ScrapeRateLimited(_retry_after(response))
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


class _Scraper:
    """Scrapes posting pages through Firecrawl for one run.

    A 429 holds every scrape back until Firecrawl's per-minute limit has passed, then the
    page is tried again. A 402, or a limit that outlasts the retries, stops scraping for
    the rest of the run.
    """

    def __init__(self, client: httpx.AsyncClient, api_key: str, semaphore: asyncio.Semaphore) -> None:
        self._client = client
        self._api_key = api_key
        self._semaphore = semaphore
        self._open = asyncio.Event()
        self._open.set()
        self.stopped = False

    async def scrape(self, page: PostingPage) -> RawJob | None:
        """The page's job; None when the scrape failed, the page has no JobPosting, or scraping stopped."""
        async with self._semaphore:
            html = await self._html(page.url)
        if html is None:
            return None
        job = raw_job_from_page(page, html)
        if job is None:
            logger.info("Web Search: no JobPosting data on %s; dropped", page.url)
        return job

    async def _html(self, url: str) -> str | None:
        retries = 0
        while True:
            while not self._open.is_set():
                await self._open.wait()
            if self.stopped:
                return None
            try:
                return await _scrape(self._client, self._api_key, url)
            except _ScrapeOutOfCredits:
                self._stop("Firecrawl out of credits")
                return None
            except _ScrapeRateLimited as exc:
                if exc.wait > SCRAPE_RATE_LIMIT_MAX_WAIT:
                    self._stop(f"Firecrawl rate-limited scraping for {exc.wait}s")
                    return None
                if retries == SCRAPE_RATE_LIMIT_RETRIES:
                    self._stop(f"Firecrawl still rate-limits scrapes after {retries} retries")
                    return None
                retries += 1
                await self._wait_out(exc.wait)
            except Exception as exc:
                logger.warning("Web Search: scrape failed for %s: %s", url, exc)
                return None

    async def _wait_out(self, seconds: int) -> None:
        """Hold every scrape back for `seconds`. A 429 that lands during a hold waits for it to end."""
        if not self._open.is_set():
            await self._open.wait()
            return
        logger.warning("Web Search: Firecrawl rate-limited scraping (429); pausing scrapes for %ds", seconds)
        self._open.clear()
        try:
            await _sleep(seconds)
        finally:
            self._open.set()

    def _stop(self, reason: str) -> None:
        if self.stopped:
            return
        self.stopped = True
        logger.warning(
            "Web Search: %s; scraping is off for the rest of the run (searches and ATS fetches carry on)", reason
        )


def _company_entry(companies: dict[str, Any], platform: str, slug: str) -> dict[str, Any] | None:
    entries = companies.get(platform) if isinstance(companies, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and str(entry.get("slug", "")).strip().lower() == slug:
            return entry
    return None


async def _detect_board(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    url: str,
    companies: dict[str, Any],
) -> tuple[str, str] | None:
    """The ATS company board behind a careers index, found with one plain GET (no credits)."""
    async with semaphore:
        try:
            platform, slug = await detect_ats(url, client)
        except Exception as exc:
            logger.warning("Web Search: ATS detection failed for %s: %s", url, exc)
            return None
    if platform not in local_ats.FETCHERS or not slug:
        return None
    # detect_ats takes the first ATS link on the page; on a job aggregator that's some other company.
    if not board_matches_site(url, slug) and _company_entry(companies, platform, slug) is None:
        logger.info("Web Search: %s links to %s board %r, which doesn't look like its own; skipped", url, platform, slug)
        return None
    return (platform, slug)


async def _fetch_boards(
    boards: list[tuple[str, str]],
    companies: dict[str, Any],
    runtime_config: dict[str, Any],
) -> list[RawJob]:
    """Fetch every posting on each board, using its companies.yaml entry when it has one."""
    if not boards:
        return []
    grouped: dict[str, list[dict[str, Any]]] = {}
    for platform, slug in boards:
        entry = _company_entry(companies, platform, slug)
        if entry is None:
            logger.info(
                "Web Search: expanding %s board %r, which isn't in companies.yaml; "
                "add it there to track it with Targeted Boards",
                platform,
                slug,
            )
            entry = {"slug": slug, "name": _humanize_slug(slug)}
        grouped.setdefault(platform, []).append(entry)
    try:
        return await local_ats.collect_all(grouped, runtime_config=runtime_config)
    except Exception as exc:
        logger.warning("Web Search: board fetch failed for %s: %s", boards, exc)
        return []


@dataclass
class _QueryStats:
    searches: int = 0
    results: int = 0
    resolved: int = 0
    known: int = 0
    fetched: int = 0
    scraped: int = 0
    extracted: int = 0
    listings: int = 0
    listed: int = 0
    dropped: int = 0
    cap_rejected: bool = False
    supported: bool = False


class WebSearchProvider:
    name = "web_search"
    display_name = "Web Search"
    shows_aggregator_badge = False

    @property
    def description(self) -> str:
        backend = selected_backend()
        service = backend.display_name if backend else "your Search Backend"
        return (
            f"Runs your Search Queries through {service}, fetches matching ATS postings and company "
            "boards, and scrapes other posting pages."
        )

    @staticmethod
    def _availability() -> tuple[SearchBackend | None, str | None]:
        """The active Search Backend (None when unusable) and the reason it can't run, if any."""
        backend, reason = active_backend()
        if backend is None:
            return None, reason
        return backend, None if os.getenv(backend.key_env) else f"Set {backend.key_env}"

    def unavailable_reason(self) -> str | None:
        return self._availability()[1]

    def scraping_unavailable_reason(self) -> str | None:
        """Why posting pages can't be scraped. Scraping always uses Firecrawl, whichever Search Backend is active."""
        return None if os.getenv(SCRAPE_KEY_ENV) else f"Set {SCRAPE_KEY_ENV}"

    def selected_by_default(self, config: dict[str, Any]) -> bool:
        # Opt-in: every run spends search and scrape credits.
        return _settings(config).get("enabled") is True

    async def fetch_jobs(
        self,
        ctx: ProviderContext,
        progress_callback: ProgressCallback = None,
    ) -> list[RawJob]:
        backend, reason = self._availability()
        if backend is None or reason:
            logger.info("Web Search: %s; skipping", reason)
            return []
        api_key = os.environ[backend.key_env]

        config = ctx.config if isinstance(ctx.config, dict) else {}
        settings = runtime_settings(config)
        queries = settings.queries
        if not queries:
            logger.info("Web Search: no Search Queries in providers.web_search.queries; skipping")
            return []

        log_results = _log_results_enabled()
        # Scraping always goes through Firecrawl, whichever Search Backend is active.
        scrape_key = os.getenv(SCRAPE_KEY_ENV)
        scraping = bool(scrape_key)
        if not scraping:
            logger.info("Web Search: scraping is off (set FIRECRAWL_API_KEY to scrape posting pages)")

        def scrape_cap() -> int:
            return settings.scrapes_per_run if scraping else 0

        runtime_config = config.get("runtime") if isinstance(config.get("runtime"), dict) else {}
        seen_refs: set[tuple[str, str, str]] = set()
        seen_pages: set[tuple[str, str]] = set()
        seen_boards: set[tuple[str, str]] = set()
        detected: dict[str, tuple[str, str] | None] = {}
        # Identities already returned, so a posting found singly and on an expanded board is returned once.
        seen_jobs: set[tuple[str, str, str]] = set()
        # Pages and boards that became jobs, so a later query finding them again isn't warned about.
        productive_pages: set[tuple[str, str]] = set()
        productive_boards: set[tuple[str, str]] = set()
        raw_jobs: list[RawJob] = []
        total_searches = 0
        semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)
        # Postings already stored are skipped before they take a cap slot or a scrape credit.
        is_known_job = ctx.is_known_job or (lambda ats_platform, job_id, company_slug: False)

        def caps_reached() -> bool:
            return (
                len(seen_refs) >= settings.per_run
                and len(seen_pages) >= scrape_cap()
                and len(seen_boards) >= settings.listings_per_run
            )

        def unseen(jobs: list[RawJob]) -> list[RawJob]:
            kept: list[RawJob] = []
            for job in jobs:
                key = (job.ats_platform, job.company_slug, job.job_id)
                if key not in seen_jobs:
                    seen_jobs.add(key)
                    kept.append(job)
            return kept

        async def handle_result_page(urls: list[str], stats: _QueryStats) -> None:
            """Turn one page of result links into jobs, counting what happened into `stats`."""
            nonlocal scraping
            refs = [resolve_job_ref(url) for url in urls]
            resolved = [ref for ref in refs if _is_single_posting(ref)]
            posting_pages = [page for page in (posting_page(ref.url) for ref in refs if not ref.platform) if page]
            boards = [board for board in (_board(ref) for ref in refs) if board]
            careers = [ref.url for ref in refs if not ref.platform and is_careers_index(ref.url)]
            if settings.listings_per_run and len(seen_boards) < settings.listings_per_run:
                to_detect = [url for url in dict.fromkeys(careers) if url not in detected]
                found = await asyncio.gather(
                    *(_detect_board(detect_client, semaphore, url, ctx.companies) for url in to_detect)
                )
                detected.update(zip(to_detect, found))
            boards += [board for board in (detected.get(url) for url in careers) if board]

            # Counts only postings turned away by a full cap: duplicates and pages
            # skipped because scraping is off (max_scrapes_per_run: 0) don't count.
            cap_rejected = False
            known = 0

            new_refs: list[ResolvedJobRef] = []
            for ref in resolved:
                key = (str(ref.platform), str(ref.company_slug), str(ref.job_id))
                if key in seen_refs or key in seen_jobs:
                    continue
                if is_known_job(key[0], key[2], key[1]):
                    known += 1
                    continue
                if len(seen_refs) >= settings.per_run:
                    cap_rejected = True
                    continue
                seen_refs.add(key)
                new_refs.append(ref)

            scraping_blocked = not scrape_cap()
            new_posting_pages: list[PostingPage] = []
            for page in posting_pages if not scraping_blocked else []:
                if page.key in seen_pages:
                    continue
                # A scraped page's company_slug comes from its JSON-LD, so match on site and id.
                if is_known_job(page.site, page.posting_id, None):
                    known += 1
                    continue
                if len(seen_pages) >= scrape_cap():
                    cap_rejected = True
                    continue
                seen_pages.add(page.key)
                new_posting_pages.append(page)

            new_boards: list[tuple[str, str]] = []
            for board in boards if settings.listings_per_run else []:
                if board in seen_boards:
                    continue
                if len(seen_boards) >= settings.listings_per_run:
                    cap_rejected = True
                    continue
                seen_boards.add(board)
                new_boards.append(board)

            fetched = [
                job
                for job in await asyncio.gather(*(_fetch_one(client, semaphore, ref) for ref in new_refs))
                if job is not None
            ]
            scrape_results = await asyncio.gather(
                *(scraper.scrape(page) for page in new_posting_pages),
                return_exceptions=True,
            )
            extracted = [job for job in scrape_results if isinstance(job, RawJob)]
            if scraper.stopped:
                scraping = False
            productive_pages.update(
                page.key for page, result in zip(new_posting_pages, scrape_results) if isinstance(result, RawJob)
            )
            board_jobs = await _fetch_boards(new_boards, ctx.companies, runtime_config)
            productive_boards.update((job.ats_platform, job.company_slug.lower()) for job in board_jobs)
            fetched = unseen(fetched)
            extracted = unseen(extracted)
            listed = unseen(board_jobs)
            raw_jobs.extend(fetched)
            raw_jobs.extend(extracted)
            raw_jobs.extend(listed)

            stats.results += len(urls)
            stats.resolved += len(resolved)
            stats.known += known
            stats.fetched += len(fetched)
            stats.scraped += len(new_posting_pages)
            stats.extracted += len(extracted)
            stats.listings += len(boards)
            stats.listed += len(listed)
            stats.dropped += len(urls) - len(resolved) - len(posting_pages) - len(boards)
            stats.cap_rejected = stats.cap_rejected or cap_rejected
            # Judged on what the results are, not on what's new: pages and boards an earlier
            # query or run turned into jobs, or that a full cap turned away, are on supported sites.
            stats.supported = stats.supported or (
                bool(resolved)
                or cap_rejected
                or known > 0
                # Posting pages that scraping couldn't turn into jobs (off, out of credits, or
                # rate-limited) are on a known site kind, just not one we could read.
                or (bool(posting_pages) and (scraping_blocked or scraper.stopped))
                or any(page.key in productive_pages for page in posting_pages)
                or any(board in productive_boards for board in boards)
            )

        try:
            async with (
                httpx.AsyncClient(verify=certifi.where()) as client,
                httpx.AsyncClient(verify=certifi.where(), follow_redirects=True) as detect_client,
            ):
                scraper = _Scraper(client, scrape_key or "", semaphore)
                for index, query in enumerate(queries, start=1):
                    remaining = len(queries) - index + 1
                    if caps_reached():
                        logger.info(
                            "Web Search: max_results_per_run (%d), max_scrapes_per_run (%d) and "
                            "max_listings_per_run (%d) reached; skipping %d remaining queries",
                            settings.per_run,
                            scrape_cap(),
                            settings.listings_per_run,
                            remaining,
                        )
                        break

                    stats = _QueryStats()
                    out_of_credits: str | None = None
                    search_pages = backend.search(client, api_key, query, settings.recency, settings.per_query)
                    try:
                        async for page in search_pages:
                            # Only requests that came back with a page count; a 429, 5xx or timeout doesn't.
                            stats.searches += 1
                            if log_results:
                                _log_search_page(backend, query, settings.recency, stats.searches, page)
                            await handle_result_page([result.url for result in page.results], stats)
                            # The next page is only worth a search while some run cap has room.
                            if caps_reached():
                                break
                    except SearchOutOfCredits as exc:
                        out_of_credits = str(exc)
                    except SearchError as exc:
                        logger.warning("Web Search: query %r failed: %s", query, exc)
                    finally:
                        await search_pages.aclose()
                    total_searches += stats.searches

                    if stats.searches:
                        logger.info(
                            "Web Search: query %r results=%d resolved=%d known=%d fetched=%d scraped=%d "
                            "extracted=%d listings=%d listed=%d dropped=%d searches=%d",
                            query,
                            stats.results,
                            stats.resolved,
                            stats.known,
                            stats.fetched,
                            stats.scraped,
                            stats.extracted,
                            stats.listings,
                            stats.listed,
                            stats.dropped,
                            stats.searches,
                        )
                        if stats.cap_rejected:
                            logger.info("Web Search: query %r had postings over the run caps; skipped them", query)
                        if stats.results and not stats.supported:
                            logger.warning(
                                "Web Search: query %r returned %d results but none resolved to a supported "
                                "ATS posting or a page with JobPosting data; it may target an unsupported site",
                                query,
                                stats.results,
                            )

                    if out_of_credits is not None:
                        # A query whose first page was refused never got a search, so it counts as skipped too.
                        unsearched = remaining - 1 if stats.searches else remaining
                        logger.warning(
                            "Web Search: %s out of searches or credits (%s); skipping %d remaining queries",
                            backend.display_name,
                            out_of_credits,
                            unsearched,
                        )
                        break

                    if progress_callback:
                        progress_callback(index, len(queries))
        except Exception as exc:
            logger.warning("Web Search: unexpected failure: %s", exc)

        if progress_callback:
            progress_callback(len(queries), len(queries))

        logger.info(
            "Web Search (%s): fetched %d jobs from %d queries, %d searches",
            backend.display_name,
            len(raw_jobs),
            len(queries),
            total_searches,
        )
        return raw_jobs
