import asyncio
import json
import logging
import re
from pathlib import Path
from urllib.parse import quote_plus

import httpx
import pytest

from src.models import RawJob
from src.providers import PROVIDER_REGISTRY, ProviderContext, local_ats, web_search
from src.providers.web_search import WebSearchProvider
from src.main import build_parser

SERPAPI_TEST_KEY = "serp-test-key"
SERPAPI_SEARCH_URL = "https://serpapi.com/search"
SERPAPI_NO_RESULTS = "Google hasn't returned any results for this query."
SERPAPI_OUT_OF_SEARCHES = "Your account has run out of searches."
FIRECRAWL_SEARCH_URL = "https://api.firecrawl.dev/v2/search"
FIRECRAWL_SCRAPE_URL = "https://api.firecrawl.dev/v2/scrape"


def _greenhouse_payload(job_id: str, title: str = "Senior Python Engineer") -> dict:
    return {
        "id": int(job_id),
        "title": title,
        "absolute_url": f"https://boards.greenhouse.io/acme/jobs/{job_id}",
        "content": "<p>Build the platform.</p>",
        "location": {"name": "Berlin"},
        "updated_at": "2026-09-20T10:00:00Z",
    }


def _posting_page(**overrides) -> str:
    posting = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": "Staff Engineer",
        "description": "&lt;p&gt;Lead the payments platform.&lt;/p&gt;",
        "datePosted": "2026-09-18",
        "hiringOrganization": {"@type": "Organization", "name": "Acme Pay"},
        "jobLocation": {
            "@type": "Place",
            "address": {"addressLocality": "Berlin", "addressCountry": "DE"},
        },
    }
    posting.update(overrides)
    return f'<html><head><script type="application/ld+json">{json.dumps(posting)}</script></head></html>'


class FakeWeb:
    """Routes httpx requests: SerpApi and Firecrawl search by query, ATS APIs by URL.

    SerpApi answers 10 organic results per `start` offset from search_results[query].
    result_details[url] overrides a result's fields, such as its title and snippet.
    """

    def __init__(self, search_results=None, search_status=None, ats=None):
        self.search_results: dict[str, list[str]] = search_results or {}
        self.search_status: dict[str, int] = search_status or {}
        self.search_status_at: dict[tuple[str, int], int] = {}
        self.search_errors: dict[str, str] = {}
        self.ats: dict[str, dict] = ats or {}
        self.html: dict[str, str] = {}
        self.boards: dict[tuple[str, str], list[str]] = {}
        self.board_calls: list[tuple[str, str, str]] = []
        self.pages: dict[str, str] = {}
        self.scrape_status: dict[str, int] = {}
        # Scrapes Firecrawl allows per minute before answering 429; None is no limit.
        self.scrape_rate_limit: int | None = None
        self.scrape_retry_after: str | None = None
        self.scrapes_this_minute = 0
        self.sleeps: list[float] = []
        self.search_bodies: list[dict] = []
        self.search_headers: list[httpx.Headers] = []
        self.search_urls: list[str] = []
        self.event_log: list[tuple[str, object]] = []
        self.scrape_bodies: list[dict] = []
        self.ats_requests: list[str] = []
        self.result_details: dict[str, dict[str, str]] = {}

    @property
    def scraped_urls(self) -> list[str]:
        return [body["url"] for body in self.scrape_bodies]

    async def sleep(self, seconds: float) -> None:
        """Stands in for the provider's wait: the minute passes at once and Firecrawl's limit resets."""
        self.sleeps.append(seconds)
        self.scrapes_this_minute = 0
        await asyncio.sleep(0)

    def _serpapi(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        query, start = params["q"], int(params.get("start", 0))
        self.search_urls.append(str(request.url))
        self.event_log.append(("search", start))
        self.search_headers.append(request.headers)
        self.search_bodies.append({"query": query, "start": start, "tbs": params.get("tbs"), "params": params})
        status = self.search_status_at.get((query, start)) or self.search_status.get(query)
        if status:
            error = self.search_errors.get(query) or (
                SERPAPI_OUT_OF_SEARCHES if status == 429 else "SerpApi says no"
            )
            return httpx.Response(status, json={"error": error})
        links = self.search_results.get(query, [])[start : start + 10]
        metadata = {"status": "Success", "google_url": _google_url(query, params.get("tbs"), start)}
        if not links:
            return httpx.Response(
                200,
                json={
                    "search_metadata": metadata,
                    "search_information": {"organic_results_state": "Fully empty"},
                    "error": SERPAPI_NO_RESULTS,
                },
            )
        organic = [
            {"position": start + i + 1, "title": "t", "link": u, **self.result_details.get(u, {})}
            for i, u in enumerate(links)
        ]
        return httpx.Response(200, json={"search_metadata": metadata, "organic_results": organic})

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.split("?")[0] == SERPAPI_SEARCH_URL:
            return self._serpapi(request)

        if url == FIRECRAWL_SEARCH_URL:
            body = json.loads(request.content)
            self.search_bodies.append(body)
            self.search_headers.append(request.headers)
            query = body["query"]
            status = self.search_status.get(query)
            if status:
                return httpx.Response(status, json={"success": False, "error": "nope"})
            web = [
                {"url": u, "title": "t", "description": "d", **self.result_details.get(u, {})}
                for u in self.search_results.get(query, [])
            ]
            return httpx.Response(200, json={"success": True, "data": {"web": web}})

        if url == FIRECRAWL_SCRAPE_URL:
            body = json.loads(request.content)
            self.scrape_bodies.append(body)
            page_url = body["url"]
            if self.scrape_rate_limit is not None:
                if self.scrapes_this_minute >= self.scrape_rate_limit:
                    headers = {"Retry-After": self.scrape_retry_after} if self.scrape_retry_after else {}
                    return httpx.Response(429, headers=headers, json={"success": False, "error": "Rate limit exceeded"})
                self.scrapes_this_minute += 1
            status = self.scrape_status.get(page_url)
            if status:
                return httpx.Response(status, json={"success": False, "error": "nope"})
            html = self.pages.get(page_url)
            metadata = {"sourceURL": page_url, "statusCode": 200 if html is not None else 404}
            return httpx.Response(200, json={"success": True, "data": {"rawHtml": html or "", "metadata": metadata}})

        self.ats_requests.append(url.split("?")[0])
        self.event_log.append(("ats", url))
        if url in self.html:
            return httpx.Response(200, text=self.html[url], headers={"content-type": "text/html"})
        for prefix, payload in sorted(self.ats.items(), key=lambda item: -len(item[0])):
            if url.startswith(prefix):
                return httpx.Response(200, json=payload)
        return httpx.Response(404, json={})


def _google_url(query: str, tbs: str | None, start: int) -> str:
    return f"https://www.google.com/search?q={quote_plus(query)}&tbs={tbs}&start={start}"


@pytest.fixture
def fake_web(monkeypatch):
    web = FakeWeb()
    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs.pop("verify", None)
        kwargs["transport"] = httpx.MockTransport(web.handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    monkeypatch.setattr(web_search, "_sleep", web.sleep)
    monkeypatch.setenv("SERPAPI_API_KEY", SERPAPI_TEST_KEY)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-test")
    for platform in local_ats.FETCHERS:
        monkeypatch.setitem(local_ats.FETCHERS, platform, _fake_board_fetcher(web, platform))
    return web


def _fake_board_fetcher(web: FakeWeb, platform: str):
    """Stands in for a bulk ATS fetcher: serves the job ids listed in web.boards."""

    async def fetch(session, sem, company):
        slug = company["slug"]
        web.board_calls.append((platform, slug, company.get("name", slug)))
        return [
            RawJob(
                ats_platform=platform,
                company_slug=slug,
                company_name=company.get("name", slug),
                job_id=job_id,
                title=f"Board role {job_id}",
                location="Remote",
                url=f"https://example.com/{platform}/{slug}/{job_id}",
                description="From the company board.",
                posted_at=None,
                fetched_at="2026-09-21T00:00:00Z",
            )
            for job_id in web.boards.get((platform, slug), [])
        ]

    return fetch


def _ctx(companies=None, known=(), **settings) -> ProviderContext:
    """known: (ats_platform, company_slug, job_id) identities the store already holds."""

    def is_known_job(ats_platform, job_id, company_slug):
        return any(
            (platform, id_) == (ats_platform, job_id) and company_slug in (None, slug)
            for platform, slug, id_ in known
        )

    return ProviderContext(
        companies=companies or {},
        profile_dir=Path("."),
        config={"providers": {"web_search": settings}},
        is_known_job=is_known_job,
    )


def _run(ctx: ProviderContext):
    return asyncio.run(WebSearchProvider().fetch_jobs(ctx))


def test_provider_is_registered_and_names_the_active_search_backend(monkeypatch):
    monkeypatch.delenv("WEB_SEARCH_BACKEND", raising=False)
    provider = PROVIDER_REGISTRY["web_search"]
    assert provider.display_name == "Web Search"
    assert "SerpApi" in provider.description
    monkeypatch.setenv("WEB_SEARCH_BACKEND", " Firecrawl ")
    assert "Runs your Search Queries through Firecrawl" in provider.description
    monkeypatch.setenv("WEB_SEARCH_BACKEND", "bing")
    assert "SerpApi" not in provider.description and "through Firecrawl" not in provider.description


@pytest.mark.parametrize(
    ("backend", "reason"),
    [
        (None, "Set SERPAPI_API_KEY"),
        ("serpapi", "Set SERPAPI_API_KEY"),
        ("  SerpAPI ", "Set SERPAPI_API_KEY"),
        ("", "Set SERPAPI_API_KEY"),
        ("firecrawl", "Set FIRECRAWL_API_KEY"),
        ("FIRECRAWL", "Set FIRECRAWL_API_KEY"),
        ("bing", "Unsupported WEB_SEARCH_BACKEND 'bing' (serpapi, firecrawl)"),
    ],
)
def test_unavailable_reason_names_the_active_search_backend_key(monkeypatch, backend, reason):
    for key in ("SERPAPI_API_KEY", "FIRECRAWL_API_KEY", "WEB_SEARCH_BACKEND"):
        monkeypatch.delenv(key, raising=False)
    if backend is not None:
        monkeypatch.setenv("WEB_SEARCH_BACKEND", backend)

    assert WebSearchProvider().unavailable_reason() == reason


def test_provider_is_available_when_the_active_backends_key_is_set(monkeypatch):
    for key in ("SERPAPI_API_KEY", "FIRECRAWL_API_KEY", "WEB_SEARCH_BACKEND"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc")
    assert WebSearchProvider().unavailable_reason() == "Set SERPAPI_API_KEY"
    monkeypatch.setenv("SERPAPI_API_KEY", "serp")
    assert WebSearchProvider().unavailable_reason() is None
    monkeypatch.setenv("WEB_SEARCH_BACKEND", "firecrawl")
    monkeypatch.delenv("FIRECRAWL_API_KEY")
    assert WebSearchProvider().unavailable_reason() == "Set FIRECRAWL_API_KEY"


def test_cli_default_sources_exclude_web_search():
    args = build_parser().parse_args([])
    assert "web_search" not in args.source


@pytest.mark.parametrize(
    ("backend", "missing"),
    [(None, "SERPAPI_API_KEY"), ("serpapi", "SERPAPI_API_KEY"), ("firecrawl", "FIRECRAWL_API_KEY")],
)
def test_missing_active_key_returns_empty_without_calls_and_logs_once(fake_web, monkeypatch, caplog, backend, missing):
    if backend:
        monkeypatch.setenv("WEB_SEARCH_BACKEND", backend)
    monkeypatch.delenv(missing)
    fake_web.search_results = {"q": ["https://boards.greenhouse.io/acme/jobs/1"]}

    with caplog.at_level(logging.INFO):
        jobs = _run(_ctx(queries=["q"]))

    assert jobs == []
    assert fake_web.search_bodies == [] and fake_web.ats_requests == []
    assert caplog.text.count(f"Set {missing}") == 1


def test_unsupported_backend_returns_empty_without_calls_and_logs_the_reason(fake_web, monkeypatch, caplog):
    monkeypatch.setenv("WEB_SEARCH_BACKEND", "bing")
    fake_web.search_results = {"q": ["https://boards.greenhouse.io/acme/jobs/1"]}

    with caplog.at_level(logging.INFO):
        jobs = _run(_ctx(queries=["q"]))

    assert jobs == []
    assert fake_web.search_bodies == [] and fake_web.ats_requests == []
    assert "Unsupported WEB_SEARCH_BACKEND 'bing' (serpapi, firecrawl)" in caplog.text


def test_serpapi_without_firecrawl_key_still_fetches_ats_and_says_scraping_is_off_once(fake_web, monkeypatch, caplog):
    monkeypatch.delenv("FIRECRAWL_API_KEY")
    fake_web.search_results = {
        "a": ["https://boards.greenhouse.io/acme/jobs/1", _linkedin(1)],
        "b": [_linkedin(2)],
    }
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}
    fake_web.pages = {_linkedin(1): _posting_page(), _linkedin(2): _posting_page()}

    with caplog.at_level(logging.INFO):
        jobs = _run(_ctx(queries=["a", "b"]))

    assert [(j.ats_platform, j.job_id) for j in jobs] == [("greenhouse", "1")]
    assert fake_web.scrape_bodies == []
    assert [b["query"] for b in fake_web.search_bodies] == ["a", "b"]
    assert caplog.text.count("scraping is off") == 1


def test_ats_result_is_fetched_under_real_ats_identity(fake_web):
    fake_web.search_results = {
        'site:boards.greenhouse.io "python"': [
            "https://boards.greenhouse.io/acme/jobs/123",
            "https://www.linkedin.com/jobs/view/999",
            "https://boards.greenhouse.io/acme",
        ]
    }
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/123": _greenhouse_payload("123")}

    jobs = _run(_ctx(queries=['site:boards.greenhouse.io "python"']))

    assert [(j.ats_platform, j.company_slug, j.job_id) for j in jobs] == [("greenhouse", "acme", "123")]
    assert jobs[0].title == "Senior Python Engineer"
    assert "Build the platform" in jobs[0].description
    # Non-ATS and listing-page results never trigger a single-job ATS fetch.
    assert fake_web.ats_requests == ["https://boards-api.greenhouse.io/v1/boards/acme/jobs/123"]


def test_serpapi_request_is_a_google_search_with_key_query_and_recency(fake_web):
    _run(_ctx(queries=["site:jobs.lever.co python"], recency="month"))

    request = fake_web.search_bodies[0]["params"]
    assert request == {
        "api_key": SERPAPI_TEST_KEY,
        "engine": "google",
        "q": "site:jobs.lever.co python",
        "tbs": "qdr:m",
        "start": "0",
    }
    assert fake_web.search_urls[0].startswith("https://serpapi.com/search?")


@pytest.mark.parametrize(("recency", "tbs"), [("day", "qdr:d"), ("week", "qdr:w"), ("month", "qdr:m")])
def test_recency_maps_to_tbs_on_serpapi(fake_web, recency, tbs):
    _run(_ctx(queries=["q"], recency=recency))

    assert fake_web.search_bodies[0]["tbs"] == tbs


def test_defaults_to_past_week_and_serpapi(fake_web):
    _run(_ctx(queries=["q"]))

    assert fake_web.search_bodies[0]["tbs"] == "qdr:w"
    assert fake_web.search_bodies[0]["start"] == 0


def test_firecrawl_search_request_carries_key_recency_and_limit_without_scraping(fake_web, monkeypatch):
    monkeypatch.setenv("WEB_SEARCH_BACKEND", "firecrawl")

    _run(_ctx(queries=["q"], recency="month", max_results_per_query=7))

    assert fake_web.search_headers[0]["authorization"] == "Bearer fc-test"
    body = fake_web.search_bodies[0]
    assert body["query"] == "q"
    assert body["limit"] == 7
    assert body["tbs"] == "qdr:m"
    assert "scrapeOptions" not in body
    assert fake_web.search_urls == []


def test_firecrawl_search_defaults_to_one_request_with_limit_10(fake_web, monkeypatch, caplog):
    monkeypatch.setenv("WEB_SEARCH_BACKEND", "FireCrawl")
    fake_web.search_results = {"q": ["https://boards.greenhouse.io/acme/jobs/1"]}
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}

    with caplog.at_level(logging.INFO):
        jobs = _run(_ctx(queries=["q"]))

    assert [j.job_id for j in jobs] == ["1"]
    assert [b["limit"] for b in fake_web.search_bodies] == [10]
    assert "searches=1" in caplog.text
    assert "Web Search (Firecrawl): fetched 1 jobs from 1 queries, 1 searches" in caplog.text


def test_same_posting_across_queries_is_fetched_once(fake_web):
    url = "https://boards.greenhouse.io/acme/jobs/123"
    fake_web.search_results = {"a": [url], "b": [url + "?gh_src=abc"]}
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/123": _greenhouse_payload("123")}

    jobs = _run(_ctx(queries=["a", "b"]))

    assert len(jobs) == 1
    assert fake_web.ats_requests.count("https://boards-api.greenhouse.io/v1/boards/acme/jobs/123") == 1


def test_posting_and_its_apply_page_are_fetched_once(fake_web):
    fake_web.search_results = {
        "a": ["https://jobs.lever.co/gamma/0f1e-22/apply"],
        "b": ["https://jobs.lever.co/gamma/0f1e-22"],
    }
    fake_web.ats = {"https://api.lever.co/v0/postings/gamma/0f1e-22": {"id": "0f1e-22", "text": "Engineer"}}

    jobs = _run(_ctx(queries=["a", "b"]))

    assert [(j.ats_platform, j.company_slug, j.job_id) for j in jobs] == [("lever", "gamma", "0f1e-22")]
    assert fake_web.ats_requests == ["https://api.lever.co/v0/postings/gamma/0f1e-22"]


def test_per_run_cap_limits_fetches_and_stops_searching(fake_web):
    fake_web.search_results = {
        "a": [f"https://boards.greenhouse.io/acme/jobs/{i}" for i in (1, 2)],
        "b": [f"https://boards.greenhouse.io/acme/jobs/{i}" for i in (3, 4)],
        "c": ["https://boards.greenhouse.io/acme/jobs/5"],
    }
    fake_web.ats = {
        f"https://boards-api.greenhouse.io/v1/boards/acme/jobs/{i}": _greenhouse_payload(str(i)) for i in range(1, 6)
    }

    jobs = _run(_ctx(queries=["a", "b", "c"], max_results_per_run=3, max_scrapes_per_run=0, max_listings_per_run=0))

    assert sorted(j.job_id for j in jobs) == ["1", "2", "3"]
    assert [b["query"] for b in fake_web.search_bodies] == ["a", "b"]


def test_failing_query_is_skipped_and_others_run(fake_web, caplog):
    fake_web.search_results = {"good": ["https://boards.greenhouse.io/acme/jobs/1"]}
    fake_web.search_status = {"bad": 500, "limited": 400}
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}

    with caplog.at_level(logging.WARNING):
        jobs = _run(_ctx(queries=["bad", "limited", "good"]))

    assert [j.job_id for j in jobs] == ["1"]
    assert "bad" in caplog.text and "limited" in caplog.text


def test_firecrawl_402_stops_remaining_queries_and_keeps_partial_results(fake_web, monkeypatch, caplog):
    monkeypatch.setenv("WEB_SEARCH_BACKEND", "firecrawl")
    fake_web.search_results = {"first": ["https://boards.greenhouse.io/acme/jobs/1"], "third": ["x"]}
    fake_web.search_status = {"second": 402}
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}

    with caplog.at_level(logging.WARNING):
        jobs = _run(_ctx(queries=["first", "second", "third"]))

    assert [j.job_id for j in jobs] == ["1"]
    assert [b["query"] for b in fake_web.search_bodies] == ["first", "second"]
    assert "credits" in caplog.text.lower()


def test_failed_single_job_fetch_drops_only_that_job(fake_web):
    fake_web.search_results = {
        "q": ["https://boards.greenhouse.io/acme/jobs/1", "https://boards.greenhouse.io/acme/jobs/2"]
    }
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/2": _greenhouse_payload("2")}

    jobs = _run(_ctx(queries=["q"]))

    assert [j.job_id for j in jobs] == ["2"]


def test_warns_when_query_has_results_but_none_resolve(fake_web, caplog):
    fake_web.search_results = {"site:linkedin.com/jobs python": ["https://www.linkedin.com/jobs/view/1"]}

    with caplog.at_level(logging.INFO):
        jobs = _run(_ctx(queries=["site:linkedin.com/jobs python"]))

    assert jobs == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("unsupported site" in r.getMessage() for r in warnings)


def test_logs_per_query_stats(fake_web, caplog):
    fake_web.search_results = {
        "q": [
            "https://boards.greenhouse.io/acme/jobs/1",
            "https://boards.greenhouse.io/acme/jobs/2",
            "https://www.linkedin.com/jobs/view/1",
            "https://www.linkedin.com/jobs/search?keywords=python",
        ]
    }
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}
    fake_web.pages = {"https://www.linkedin.com/jobs/view/1": _posting_page()}

    with caplog.at_level(logging.INFO):
        _run(_ctx(queries=["q"]))

    assert (
        "results=4 resolved=2 known=0 fetched=1 scraped=1 extracted=1 listings=0 listed=0 dropped=1 searches=1"
        in caplog.text
    )
    assert "Web Search (SerpApi): fetched 2 jobs from 1 queries, 1 searches" in caplog.text


def test_known_ats_posting_is_not_fetched_and_leaves_its_run_cap_slot_free(fake_web):
    fake_web.search_results = {"q": [f"https://boards.greenhouse.io/acme/jobs/{i}" for i in (1, 2)]}
    fake_web.ats = {
        f"https://boards-api.greenhouse.io/v1/boards/acme/jobs/{i}": _greenhouse_payload(str(i)) for i in (1, 2)
    }

    jobs = _run(_ctx(queries=["q"], max_results_per_run=1, known=[("greenhouse", "acme", "1")]))

    assert [j.job_id for j in jobs] == ["2"]
    assert fake_web.ats_requests == ["https://boards-api.greenhouse.io/v1/boards/acme/jobs/2"]


def test_posting_known_under_another_company_is_still_fetched(fake_web):
    fake_web.search_results = {"q": ["https://boards.greenhouse.io/acme/jobs/1"]}
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}

    jobs = _run(_ctx(queries=["q"], known=[("greenhouse", "other-co", "1")]))

    assert [j.job_id for j in jobs] == ["1"]


def test_known_posting_page_is_not_scraped_and_leaves_its_scrape_slot_free(fake_web):
    fake_web.search_results = {"q": [_linkedin(1), _linkedin(2)]}
    fake_web.pages = {_linkedin(i): _posting_page(title=f"Role {i}") for i in (1, 2)}

    # A scraped page's company_slug comes from its JSON-LD, so a stored page matches on site and id alone.
    jobs = _run(_ctx(queries=["q"], max_scrapes_per_run=1, known=[("linkedin", "acme-pay", "1")]))

    assert [j.job_id for j in jobs] == ["2"]
    assert fake_web.scraped_urls == [_linkedin(2)]


def test_query_whose_results_are_all_known_is_counted_and_not_warned_about(fake_web, caplog):
    fake_web.search_results = {"q": ["https://boards.greenhouse.io/acme/jobs/1", _linkedin(1)]}
    known = [("greenhouse", "acme", "1"), ("linkedin", "acme-pay", "1")]

    with caplog.at_level(logging.INFO):
        assert _run(_ctx(queries=["q"], known=known)) == []

    assert "resolved=1 known=2 fetched=0 scraped=0" in caplog.text
    assert "unsupported site" not in caplog.text
    assert fake_web.ats_requests == [] and fake_web.scrape_bodies == []


def test_without_a_known_job_lookup_every_posting_is_fetched(fake_web):
    fake_web.search_results = {"q": ["https://boards.greenhouse.io/acme/jobs/1"]}
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}
    ctx = ProviderContext(companies={}, profile_dir=Path("."), config={"providers": {"web_search": {"queries": ["q"]}}})

    assert [j.job_id for j in _run(ctx)] == ["1"]


def test_no_queries_returns_empty_without_calls(fake_web):
    assert _run(_ctx()) == []
    assert fake_web.search_bodies == []


@pytest.mark.parametrize(
    ("listing_url", "board"),
    [
        ("https://acme.bamboohr.com/careers", ("bamboohr", "acme")),
        ("https://jobs.ashbyhq.com/Acme", ("ashby", "acme")),
        ("https://jobs.smartrecruiters.com/Acme", ("smartrecruiters", "acme")),
        ("https://boards.greenhouse.io/acme", ("greenhouse", "acme")),
        ("https://jobs.lever.co/acme", ("lever", "acme")),
        ("https://apply.workable.com/acme/", ("workable", "acme")),
    ],
)
def test_ats_listing_page_expands_into_the_company_board_without_using_the_run_cap(fake_web, listing_url, board):
    fake_web.search_results = {
        "listings": [listing_url],
        "postings": ["https://boards.greenhouse.io/other/jobs/1"],
    }
    fake_web.boards = {board: ["b1", "b2"]}
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/other/jobs/1": _greenhouse_payload("1")}

    jobs = _run(_ctx(queries=["listings", "postings"], max_results_per_run=1))

    assert sorted((j.ats_platform, j.company_slug, j.job_id) for j in jobs) == sorted(
        [(*board, "b1"), (*board, "b2"), ("greenhouse", "other", "1")]
    )
    assert [call[:2] for call in fake_web.board_calls] == [board]
    assert fake_web.ats_requests == ["https://boards-api.greenhouse.io/v1/boards/other/jobs/1"]
    assert fake_web.scrape_bodies == []


def test_workday_listing_page_is_dropped(fake_web):
    fake_web.search_results = {"q": ["https://acme.wd5.myworkdayjobs.com/en-US/External"]}

    assert _run(_ctx(queries=["q"])) == []
    assert fake_web.board_calls == []
    assert fake_web.ats_requests == []


def test_careers_index_is_expanded_through_the_ats_it_embeds(fake_web):
    url = "https://acme.com/careers"
    fake_web.search_results = {"q": [url]}
    fake_web.html = {url: '<iframe src="https://boards.greenhouse.io/embed/job_board?for=acmeinc"></iframe>'}
    fake_web.boards = {("greenhouse", "acmeinc"): ["7"]}

    jobs = _run(_ctx(queries=["q"]))

    assert [(j.ats_platform, j.company_slug, j.job_id) for j in jobs] == [("greenhouse", "acmeinc", "7")]
    assert fake_web.scrape_bodies == []


def test_aggregator_jobs_page_linking_to_other_companies_boards_is_not_expanded(fake_web):
    url = "https://wellfound.com/jobs"
    fake_web.search_results = {"q": [url]}
    fake_web.html = {url: '<a href="https://jobs.lever.co/foo">Foo</a><a href="https://jobs.lever.co/bar">Bar</a>'}
    fake_web.boards = {("lever", "foo"): ["1"]}

    assert _run(_ctx(queries=["q"])) == []
    assert fake_web.board_calls == []


def test_careers_index_board_with_an_unrelated_slug_is_expanded_when_listed_in_companies_yaml(fake_web):
    url = "https://acme.com/careers"
    fake_web.search_results = {"q": [url]}
    fake_web.html = {url: '<a href="https://jobs.lever.co/brandco">Open roles</a>'}
    fake_web.boards = {("lever", "brandco"): ["1"]}

    jobs = _run(_ctx(companies={"lever": [{"slug": "brandco", "name": "Brand Co"}]}, queries=["q"]))

    assert [j.company_slug for j in jobs] == ["brandco"]


def test_careers_index_without_a_known_ats_is_dropped_unscraped(fake_web):
    url = "https://acme.com/jobs"
    fake_web.search_results = {"q": [url]}
    fake_web.html = {url: "<html><a href='/jobs/1'>Engineer</a></html>"}

    assert _run(_ctx(queries=["q"])) == []
    assert fake_web.board_calls == []
    assert fake_web.scrape_bodies == []


def test_listing_cap_limits_boards_across_queries(fake_web):
    fake_web.search_results = {
        "a": ["https://jobs.ashbyhq.com/one"],
        "b": ["https://jobs.ashbyhq.com/two"],
        "c": ["https://jobs.ashbyhq.com/three"],
    }
    fake_web.boards = {("ashby", slug): ["1"] for slug in ("one", "two", "three")}

    jobs = _run(_ctx(queries=["a", "b", "c"], max_listings_per_run=1))

    assert [(j.company_slug, j.job_id) for j in jobs] == [("one", "1")]
    assert [call[:2] for call in fake_web.board_calls] == [("ashby", "one")]


def test_zero_listing_cap_turns_expansion_off_without_detection_requests(fake_web):
    fake_web.search_results = {"q": ["https://jobs.ashbyhq.com/one", "https://acme.com/careers"]}
    fake_web.boards = {("ashby", "one"): ["1"]}

    assert _run(_ctx(queries=["q"], max_listings_per_run=0)) == []
    assert fake_web.board_calls == []
    assert fake_web.ats_requests == []


def test_same_board_found_twice_is_fetched_once(fake_web):
    fake_web.search_results = {
        "a": ["https://jobs.ashbyhq.com/acme"],
        "b": ["https://jobs.ashbyhq.com/acme?departmentId=eng", "https://acme.com/careers"],
    }
    fake_web.html = {"https://acme.com/careers": '<a href="https://jobs.ashbyhq.com/acme">Open roles</a>'}
    fake_web.boards = {("ashby", "acme"): ["1"]}

    jobs = _run(_ctx(queries=["a", "b"]))

    assert len(jobs) == 1
    assert len(fake_web.board_calls) == 1


def test_posting_found_singly_and_on_an_expanded_board_is_returned_once(fake_web):
    fake_web.search_results = {
        "a": ["https://boards.greenhouse.io/acme/jobs/1"],
        "b": ["https://boards.greenhouse.io/acme"],
    }
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}
    fake_web.boards = {("greenhouse", "acme"): ["1", "2"]}

    jobs = _run(_ctx(queries=["a", "b"]))

    assert sorted(j.job_id for j in jobs) == ["1", "2"]
    # The single-job fetch, with its full description, wins over the board copy.
    assert next(j for j in jobs if j.job_id == "1").title == "Senior Python Engineer"


def test_posting_already_listed_on_an_earlier_board_is_not_fetched_again(fake_web):
    fake_web.search_results = {
        "a": ["https://boards.greenhouse.io/acme"],
        "b": ["https://boards.greenhouse.io/acme/jobs/1"],
    }
    fake_web.boards = {("greenhouse", "acme"): ["1"]}

    jobs = _run(_ctx(queries=["a", "b"]))

    assert [j.job_id for j in jobs] == ["1"]
    assert fake_web.ats_requests == []


def test_expanded_board_uses_companies_yaml_entry_and_hints_at_unlisted_ones(fake_web, caplog):
    fake_web.search_results = {"q": ["https://jobs.ashbyhq.com/listed", "https://jobs.ashbyhq.com/newco"]}
    fake_web.boards = {("ashby", "listed"): ["1"], ("ashby", "newco"): ["2", "3"]}
    companies = {"ashby": [{"slug": "listed", "name": "Listed Inc"}]}

    with caplog.at_level(logging.INFO):
        jobs = _run(_ctx(companies=companies, queries=["q"]))

    assert sorted(fake_web.board_calls) == [("ashby", "listed", "Listed Inc"), ("ashby", "newco", "Newco")]
    assert len(jobs) == 3
    hints = [r.getMessage() for r in caplog.records if "companies.yaml" in r.getMessage()]
    assert len(hints) == 1 and "newco" in hints[0]
    assert "listings=2 listed=3" in caplog.text
    assert "unsupported site" not in caplog.text


def test_progress_reaches_total_when_queries_fail_or_stop_early(fake_web):
    fake_web.search_status = {"bad": 500, "broke": 429}
    calls = []

    asyncio.run(WebSearchProvider().fetch_jobs(
        _ctx(queries=["bad", "broke", "never"]),
        progress_callback=lambda current, total: calls.append((current, total)),
    ))

    assert calls[-1] == (3, 3)


def test_linkedin_posting_page_becomes_a_job_from_its_json_ld(fake_web):
    url = "https://www.linkedin.com/jobs/view/staff-engineer-at-acme-pay-4012345678"
    fake_web.search_results = {"site:linkedin.com/jobs staff": [url]}
    fake_web.pages = {url: _posting_page()}

    jobs = _run(_ctx(queries=["site:linkedin.com/jobs staff"]))

    assert [(j.ats_platform, j.company_slug, j.job_id) for j in jobs] == [("linkedin", "acme-pay", "4012345678")]
    job = jobs[0]
    assert job.title == "Staff Engineer"
    assert job.company_name == "Acme Pay"
    assert job.description == "Lead the payments platform."
    assert job.location == "Berlin, DE"
    assert job.posted_at == "2026-09-18"
    assert job.url == url
    assert fake_web.scrape_bodies[0]["formats"] == ["rawHtml"]
    assert fake_web.ats_requests == []


@pytest.mark.parametrize(
    "url",
    [
        "https://de.indeed.com/viewjob?jk=a1b2c3d4e5f60718&from=serp",
        "https://www.indeed.com/rc/clk?jk=a1b2c3d4e5f60718&fccid=x",
        "https://uk.indeed.com/m/basecamp/viewjob?jk=a1b2c3d4e5f60718",
    ],
)
def test_indeed_posting_is_identified_by_its_job_key(fake_web, url):
    fake_web.search_results = {"q": [url]}
    fake_web.pages = {url: _posting_page()}

    jobs = _run(_ctx(queries=["q"]))

    assert [(j.ats_platform, j.company_slug, j.job_id) for j in jobs] == [("indeed", "acme-pay", "a1b2c3d4e5f60718")]


@pytest.mark.parametrize(
    "listing_url",
    [
        "https://www.linkedin.com/jobs/search?keywords=python",
        "https://www.linkedin.com/jobs/python-jobs-berlin",
        "https://www.linkedin.com/company/acme/jobs",
        "https://de.indeed.com/jobs?q=python&l=Berlin",
        "https://de.indeed.com/cmp/Acme/jobs",
        "https://acme.com/careers",
        "https://acme.com/careers/",
        "https://acme.com/jobs",
        "https://acme.com/",
        "https://careers.acme.com/search?q=engineer",
        "https://www.reddit.com/r/cscareerquestions/comments/abc123/hiring_staff_engineers/",
        "https://medium.com/@acme/we-are-hiring-a1b2c3",
        "https://acme.com/blog/how-we-hire-engineers",
        "https://techcrunch.com/2026/09/18/fintech-startup-hiring-spree/",
        "https://acme.com/news/acme-opens-berlin-office",
    ],
)
def test_listing_and_search_pages_are_not_scraped(fake_web, listing_url):
    fake_web.search_results = {"q": [listing_url]}

    assert _run(_ctx(queries=["q"])) == []
    assert fake_web.scrape_bodies == []


def test_careers_page_is_identified_by_domain_and_a_stable_url_hash(fake_web):
    url = "https://careers.acme.co.uk/positions/staff-engineer-payments"
    tracked = url + "/?utm_source=google#apply"
    fake_web.search_results = {"a": [url], "b": [tracked]}
    fake_web.pages = {url: _posting_page()}

    jobs = _run(_ctx(queries=["a", "b"]))

    assert len(jobs) == 1
    job = jobs[0]
    assert (job.ats_platform, job.company_slug) == ("acme.co.uk", "acme-pay")
    assert re.fullmatch(r"[0-9a-f]{16}", job.job_id)
    assert fake_web.scraped_urls == [url]


def test_careers_pages_with_different_query_ids_are_distinct_postings(fake_web):
    urls = ["https://acme.com/careers/job?id=1", "https://acme.com/careers/job?id=2"]
    fake_web.search_results = {"q": urls}
    fake_web.pages = {u: _posting_page(title=f"Role {u[-1]}") for u in urls}

    jobs = _run(_ctx(queries=["q"]))

    assert sorted(j.title for j in jobs) == ["Role 1", "Role 2"]
    assert len({j.job_id for j in jobs}) == 2


def _linkedin(job_id: int) -> str:
    return f"https://www.linkedin.com/jobs/view/{job_id}"


def test_scrape_cap_limits_scrapes_across_queries(fake_web):
    fake_web.search_results = {"a": [_linkedin(1), _linkedin(2)], "b": [_linkedin(3)]}
    fake_web.pages = {_linkedin(i): _posting_page(title=f"Role {i}") for i in (1, 2, 3)}

    jobs = _run(_ctx(queries=["a", "b"], max_scrapes_per_run=2))

    assert sorted(j.job_id for j in jobs) == ["1", "2"]
    assert len(fake_web.scrape_bodies) == 2


def test_zero_scrape_cap_turns_scraping_off(fake_web):
    fake_web.search_results = {"q": [_linkedin(1)]}
    fake_web.pages = {_linkedin(1): _posting_page()}

    assert _run(_ctx(queries=["q"], max_scrapes_per_run=0)) == []
    assert fake_web.scrape_bodies == []


def test_failed_or_postingless_page_drops_only_that_page(fake_web):
    fake_web.search_results = {"q": [_linkedin(1), _linkedin(2), _linkedin(3), _linkedin(4)]}
    fake_web.scrape_status = {_linkedin(1): 500}
    fake_web.pages = {
        _linkedin(2): "<html><body>Sign in to see this job</body></html>",
        _linkedin(4): _posting_page(),
    }  # _linkedin(3) answers with statusCode 404

    jobs = _run(_ctx(queries=["q"]))

    assert [j.job_id for j in jobs] == ["4"]


def test_scrape_402_turns_scraping_off_but_searches_and_ats_fetches_carry_on(fake_web, caplog):
    fake_web.search_results = {
        "first": ["https://boards.greenhouse.io/acme/jobs/1", _linkedin(1), _linkedin(2)],
        "second": [_linkedin(3), "https://boards.greenhouse.io/acme/jobs/2", "https://jobs.ashbyhq.com/acme"],
    }
    fake_web.ats = {
        f"https://boards-api.greenhouse.io/v1/boards/acme/jobs/{i}": _greenhouse_payload(str(i)) for i in (1, 2)
    }
    fake_web.boards = {("ashby", "acme"): ["9"]}
    fake_web.pages = {_linkedin(1): _posting_page(), _linkedin(3): _posting_page()}
    fake_web.scrape_status = {_linkedin(2): 402}

    with caplog.at_level(logging.WARNING):
        jobs = _run(_ctx(queries=["first", "second"]))

    assert sorted((j.ats_platform, j.job_id) for j in jobs) == [
        ("ashby", "9"),
        ("greenhouse", "1"),
        ("greenhouse", "2"),
        ("linkedin", "1"),
    ]
    assert [b["query"] for b in fake_web.search_bodies] == ["first", "second"]
    assert _linkedin(3) not in fake_web.scraped_urls
    assert "scraping" in caplog.text.lower() and "credits" in caplog.text.lower()


def test_rate_limited_scrapes_wait_out_the_minute_and_still_become_jobs(fake_web, caplog):
    fake_web.search_results = {"q": [_linkedin(i) for i in (1, 2, 3, 4)]}
    fake_web.pages = {_linkedin(i): _posting_page(title=f"Role {i}") for i in (1, 2, 3, 4)}
    fake_web.scrape_rate_limit = 2

    with caplog.at_level(logging.INFO):
        jobs = _run(_ctx(queries=["q"]))

    assert sorted(j.job_id for j in jobs) == ["1", "2", "3", "4"]
    # The pages that hit the limit share one wait instead of each waiting on its own.
    assert fake_web.sleeps == [60]
    assert "rate-limited" in caplog.text
    assert "scrape failed" not in caplog.text
    assert "scraping is off" not in caplog.text


def test_rate_limited_scrape_waits_as_long_as_retry_after_says(fake_web):
    fake_web.search_results = {"q": [_linkedin(1), _linkedin(2)]}
    fake_web.pages = {_linkedin(i): _posting_page() for i in (1, 2)}
    fake_web.scrape_rate_limit = 1
    fake_web.scrape_retry_after = "7"

    jobs = _run(_ctx(queries=["q"]))

    assert sorted(j.job_id for j in jobs) == ["1", "2"]
    assert fake_web.sleeps == [7]


def test_rate_limit_wait_spans_queries_so_later_pages_are_scraped_too(fake_web):
    fake_web.search_results = {"a": [_linkedin(1), _linkedin(2)], "b": [_linkedin(3), _linkedin(4)]}
    fake_web.pages = {_linkedin(i): _posting_page() for i in (1, 2, 3, 4)}
    fake_web.scrape_rate_limit = 3

    jobs = _run(_ctx(queries=["a", "b"]))

    assert sorted(j.job_id for j in jobs) == ["1", "2", "3", "4"]
    assert fake_web.sleeps == [60]


def test_scraping_turns_off_when_firecrawl_keeps_rate_limiting_but_searches_and_ats_fetches_carry_on(
    fake_web, caplog
):
    fake_web.search_results = {
        "first": ["https://boards.greenhouse.io/acme/jobs/1", _linkedin(1)],
        "second": [_linkedin(2), "https://boards.greenhouse.io/acme/jobs/2"],
    }
    fake_web.ats = {
        f"https://boards-api.greenhouse.io/v1/boards/acme/jobs/{i}": _greenhouse_payload(str(i)) for i in (1, 2)
    }
    fake_web.pages = {_linkedin(i): _posting_page() for i in (1, 2)}
    fake_web.scrape_rate_limit = 0

    with caplog.at_level(logging.INFO):
        jobs = _run(_ctx(queries=["first", "second"]))

    assert sorted((j.ats_platform, j.job_id) for j in jobs) == [("greenhouse", "1"), ("greenhouse", "2")]
    assert [b["query"] for b in fake_web.search_bodies] == ["first", "second"]
    # One try and two retries, a minute apart, then no more scrapes this run.
    assert fake_web.scraped_urls == [_linkedin(1)] * 3
    assert fake_web.sleeps == [60, 60]
    assert "still rate-limits scrapes" in caplog.text
    assert "scraping is off for the rest of the run" in caplog.text
    assert "unsupported site" not in caplog.text


def test_rate_limit_longer_than_two_minutes_turns_scraping_off_without_waiting(fake_web, caplog):
    fake_web.search_results = {"q": [_linkedin(1), _linkedin(2)]}
    fake_web.pages = {_linkedin(i): _posting_page() for i in (1, 2)}
    fake_web.scrape_rate_limit = 0
    fake_web.scrape_retry_after = "3600"

    with caplog.at_level(logging.WARNING):
        assert _run(_ctx(queries=["q"])) == []

    assert fake_web.sleeps == []
    assert len(fake_web.scrape_bodies) <= 2
    assert "3600s" in caplog.text
    assert "scraping is off for the rest of the run" in caplog.text


def test_json_ld_in_a_graph_with_salary_and_remote_location(fake_web):
    url = _linkedin(7)
    graph = {
        "@context": "https://schema.org",
        "@graph": [
            {"@type": "WebPage", "name": "Careers"},
            {
                "@type": ["JobPosting"],
                "title": "Senior Backend Engineer",
                "description": "<p>Own the API.</p>",
                "hiringOrganization": "Acme Pay",
                "jobLocationType": "TELECOMMUTE",
                "applicantLocationRequirements": {"@type": "Country", "name": "Germany"},
                "baseSalary": {
                    "@type": "MonetaryAmount",
                    "currency": "EUR",
                    "value": {"@type": "QuantitativeValue", "minValue": 70000, "maxValue": 90000, "unitText": "YEAR"},
                },
            },
        ],
    }
    fake_web.search_results = {"q": [url]}
    fake_web.pages = {url: f'<script type="application/ld+json">{json.dumps(graph)}</script>'}

    jobs = _run(_ctx(queries=["q"]))

    job = jobs[0]
    assert (job.title, job.company_name, job.description) == ("Senior Backend Engineer", "Acme Pay", "Own the API.")
    assert job.location == "Remote (Germany)"
    assert (job.salary_min, job.salary_max, job.salary_currency) == (70000, 90000, "EUR")


def test_no_unsupported_site_warning_when_a_scraped_page_became_a_job(fake_web, caplog):
    fake_web.search_results = {"site:linkedin.com/jobs python": [_linkedin(1)]}
    fake_web.pages = {_linkedin(1): _posting_page()}

    with caplog.at_level(logging.WARNING):
        jobs = _run(_ctx(queries=["site:linkedin.com/jobs python"]))

    assert len(jobs) == 1
    assert "unsupported site" not in caplog.text


def _unsupported_site_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "unsupported site" in r.getMessage()]


@pytest.mark.parametrize(
    "result",
    [_linkedin(1), "https://jobs.ashbyhq.com/acme"],
    ids=["posting-page", "company-board"],
)
def test_no_unsupported_site_warning_for_results_an_earlier_query_already_returned(fake_web, caplog, result):
    fake_web.search_results = {"a": [result], "b": [result]}
    fake_web.pages = {_linkedin(1): _posting_page()}
    fake_web.boards = {("ashby", "acme"): ["1"]}

    with caplog.at_level(logging.WARNING):
        jobs = _run(_ctx(queries=["a", "b"]))

    assert len(jobs) == 1
    assert _unsupported_site_warnings(caplog) == []


def test_repeated_page_without_posting_data_warns_for_every_query(fake_web, caplog):
    fake_web.search_results = {"a": [_linkedin(1)], "b": [_linkedin(1)]}  # _linkedin(1) has no JobPosting

    with caplog.at_level(logging.WARNING):
        assert _run(_ctx(queries=["a", "b"])) == []

    warnings = _unsupported_site_warnings(caplog)
    assert len(warnings) == 2 and "'a'" in warnings[0] and "'b'" in warnings[1]
    assert len(fake_web.scrape_bodies) == 1


def test_no_unsupported_site_warning_when_a_cap_turned_the_postings_away(fake_web, caplog):
    fake_web.search_results = {"a": [_linkedin(1)], "b": [_linkedin(2)]}
    fake_web.pages = {_linkedin(i): _posting_page() for i in (1, 2)}

    with caplog.at_level(logging.INFO):
        jobs = _run(_ctx(queries=["a", "b"], max_scrapes_per_run=1))

    assert [j.job_id for j in jobs] == ["1"]
    assert _unsupported_site_warnings(caplog) == []
    assert "'b' had postings over the run caps" in caplog.text


def test_full_run_cap_stops_fetches_but_not_searches_while_scrape_budget_is_left(fake_web, caplog):
    fake_web.search_results = {
        "a": [f"https://boards.greenhouse.io/acme/jobs/{i}" for i in (1, 2)],
        "b": ["https://boards.greenhouse.io/acme/jobs/3"],
        "c": ["https://boards.greenhouse.io/acme/jobs/4"],
    }
    fake_web.ats = {
        f"https://boards-api.greenhouse.io/v1/boards/acme/jobs/{i}": _greenhouse_payload(str(i)) for i in range(1, 5)
    }

    with caplog.at_level(logging.INFO):
        jobs = _run(_ctx(queries=["a", "b", "c"], max_results_per_run=2))

    assert sorted(j.job_id for j in jobs) == ["1", "2"]
    assert len(fake_web.ats_requests) == 2
    # Later queries could still return pages or boards, which have their own caps.
    assert [b["query"] for b in fake_web.search_bodies] == ["a", "b", "c"]
    assert "'b' had postings over the run caps" in caplog.text


@pytest.mark.parametrize(
    "queries",
    [["ats", "linkedin", "more-ats"], ["ats", "more-ats", "linkedin"]],
    ids=["capped-query-last", "capped-query-before-linkedin"],
)
def test_mixed_queries_keep_running_while_one_kind_still_has_budget(fake_web, queries):
    fake_web.search_results = {
        "ats": ["https://boards.greenhouse.io/acme/jobs/1"],
        "more-ats": ["https://boards.greenhouse.io/acme/jobs/2"],
        "linkedin": [_linkedin(1)],
    }
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}
    fake_web.pages = {_linkedin(1): _posting_page()}

    jobs = _run(_ctx(queries=queries, max_results_per_run=1))

    assert {j.ats_platform for j in jobs} == {"greenhouse", "linkedin"}


def test_non_ats_only_query_with_scraping_off_does_not_stop_later_queries(fake_web):
    fake_web.search_results = {
        "site:linkedin.com/jobs python": [_linkedin(1)],
        "ats": ["https://boards.greenhouse.io/acme/jobs/1"],
    }
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}

    jobs = _run(_ctx(queries=["site:linkedin.com/jobs python", "ats"], max_scrapes_per_run=0))

    assert [(j.ats_platform, j.job_id) for j in jobs] == [("greenhouse", "1")]
    assert fake_web.scrape_bodies == []


def test_query_returning_only_already_seen_postings_does_not_stop_later_queries(fake_web):
    posting = "https://boards.greenhouse.io/acme/jobs/{}"
    fake_web.search_results = {"a": [posting.format(1)], "b": [posting.format(1)], "c": [posting.format(2)]}
    fake_web.ats = {
        f"https://boards-api.greenhouse.io/v1/boards/acme/jobs/{i}": _greenhouse_payload(str(i)) for i in (1, 2)
    }

    jobs = _run(_ctx(queries=["a", "b", "c"]))

    assert sorted(j.job_id for j in jobs) == ["1", "2"]
    assert [b["query"] for b in fake_web.search_bodies] == ["a", "b", "c"]


def test_duplicates_after_the_scrape_cap_fills_do_not_stop_later_queries(fake_web):
    posting = "https://boards.greenhouse.io/acme/jobs/{}"
    fake_web.search_results = {"a": [posting.format(1), _linkedin(1)], "b": [posting.format(1)], "c": [posting.format(2)]}
    fake_web.ats = {
        f"https://boards-api.greenhouse.io/v1/boards/acme/jobs/{i}": _greenhouse_payload(str(i)) for i in (1, 2)
    }
    fake_web.pages = {_linkedin(1): _posting_page()}

    jobs = _run(_ctx(queries=["a", "b", "c"], max_scrapes_per_run=1))

    assert sorted((j.ats_platform, j.job_id) for j in jobs) == [("greenhouse", "1"), ("greenhouse", "2"), ("linkedin", "1")]


def test_salary_given_as_numeric_strings_is_kept(fake_web):
    fake_web.search_results = {"q": [_linkedin(1)]}
    fake_web.pages = {
        _linkedin(1): _posting_page(
            baseSalary={"currency": "EUR", "value": {"minValue": "70000", "maxValue": "90,000", "unitText": "YEAR"}}
        )
    }

    job = _run(_ctx(queries=["q"]))[0]

    assert (job.salary_min, job.salary_max, job.salary_currency) == (70000, 90000, "EUR")


# --- SerpApi paging, credits and key safety ---------------------------------------------------


def _gh(job_id: int) -> str:
    return f"https://boards.greenhouse.io/acme/jobs/{job_id}"


def _gh_ats(*ids: int) -> dict:
    return {f"https://boards-api.greenhouse.io/v1/boards/acme/jobs/{i}": _greenhouse_payload(str(i)) for i in ids}


def _starts(fake_web, query: str) -> list[int]:
    return [b["start"] for b in fake_web.search_bodies if b["query"] == query]


def test_pages_in_steps_of_ten_up_to_the_limit_and_trims_the_last_page(fake_web, caplog):
    fake_web.search_results = {"q": [_gh(i) for i in range(1, 31)]}
    fake_web.ats = _gh_ats(*range(1, 31))

    with caplog.at_level(logging.INFO):
        jobs = _run(_ctx(queries=["q"], max_results_per_query=25, max_results_per_run=100))

    assert _starts(fake_web, "q") == [0, 10, 20]
    assert sorted(int(j.job_id) for j in jobs) == list(range(1, 26))
    assert "results=25" in caplog.text and "searches=3" in caplog.text
    assert "Web Search (SerpApi): fetched 25 jobs from 1 queries, 3 searches" in caplog.text


def test_limit_of_twenty_means_two_searches_even_when_more_results_exist(fake_web):
    fake_web.search_results = {"q": [_gh(i) for i in range(1, 31)]}
    fake_web.ats = _gh_ats(*range(1, 31))

    jobs = _run(_ctx(queries=["q"], max_results_per_query=20, max_results_per_run=100))

    assert _starts(fake_web, "q") == [0, 10]
    assert len(jobs) == 20


def test_a_short_page_stops_paging(fake_web, caplog):
    fake_web.search_results = {"q": [_gh(i) for i in range(1, 6)]}
    fake_web.ats = _gh_ats(*range(1, 6))

    with caplog.at_level(logging.INFO):
        jobs = _run(_ctx(queries=["q"], max_results_per_query=50))

    assert _starts(fake_web, "q") == [0]
    assert len(jobs) == 5
    assert "searches=1" in caplog.text


def test_a_no_results_answer_is_an_empty_page_not_a_failure(fake_web, caplog):
    fake_web.search_results = {"empty": [], "q": [_gh(1)]}
    fake_web.ats = _gh_ats(1)

    with caplog.at_level(logging.INFO):
        jobs = _run(_ctx(queries=["empty", "q"], max_results_per_query=50))

    assert [j.job_id for j in jobs] == ["1"]
    assert _starts(fake_web, "empty") == [0]
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert "query 'empty' results=0" in caplog.text


def test_full_run_caps_stop_paging(fake_web):
    fake_web.search_results = {"q": [_gh(i) for i in range(1, 31)], "later": [_gh(99)]}
    fake_web.ats = _gh_ats(*range(1, 31), 99)

    jobs = _run(
        _ctx(
            queries=["q", "later"],
            max_results_per_query=30,
            max_results_per_run=10,
            max_scrapes_per_run=0,
            max_listings_per_run=0,
        )
    )

    assert len(jobs) == 10
    assert _starts(fake_web, "q") == [0]
    assert _starts(fake_web, "later") == []


def test_paging_goes_on_while_another_cap_has_room(fake_web):
    fake_web.search_results = {"q": [_gh(i) for i in range(1, 11)] + [_linkedin(i) for i in range(1, 6)]}
    fake_web.ats = _gh_ats(*range(1, 11))
    fake_web.pages = {_linkedin(i): _posting_page() for i in range(1, 6)}

    jobs = _run(_ctx(queries=["q"], max_results_per_query=20, max_results_per_run=10))

    assert _starts(fake_web, "q") == [0, 10]
    assert len(jobs) == 15


def test_a_page_of_known_postings_keeps_paging(fake_web):
    fake_web.search_results = {"q": [_gh(i) for i in range(1, 21)]}
    fake_web.ats = _gh_ats(*range(1, 21))
    known = [("greenhouse", "acme", str(i)) for i in range(1, 11)]

    jobs = _run(_ctx(queries=["q"], max_results_per_query=20, max_results_per_run=100, known=known))

    assert _starts(fake_web, "q") == [0, 10]
    assert sorted(int(j.job_id) for j in jobs) == list(range(11, 21))


def test_each_page_is_handled_before_the_next_is_requested(fake_web):
    fake_web.search_results = {"q": [_gh(i) for i in range(1, 21)]}
    fake_web.ats = _gh_ats(*range(1, 21))

    _run(_ctx(queries=["q"], max_results_per_query=20, max_results_per_run=100))

    kinds = [kind for kind, _ in fake_web.event_log]
    assert kinds == ["search"] + ["ats"] * 10 + ["search"] + ["ats"] * 10
    assert [value for kind, value in fake_web.event_log if kind == "search"] == [0, 10]


def test_serpapi_429_on_page_two_keeps_page_one_and_stops_remaining_queries(fake_web, caplog):
    fake_web.search_results = {"a": [_gh(i) for i in range(1, 21)], "b": [_gh(50)]}
    fake_web.search_status_at = {("a", 10): 429}
    fake_web.ats = _gh_ats(*range(1, 21), 50)

    with caplog.at_level(logging.INFO):
        jobs = _run(_ctx(queries=["a", "b"], max_results_per_query=20, max_results_per_run=100))

    assert sorted(int(j.job_id) for j in jobs) == list(range(1, 11))
    assert _starts(fake_web, "a") == [0, 10] and _starts(fake_web, "b") == []
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(SERPAPI_OUT_OF_SEARCHES in w and "SerpApi" in w for w in warnings)
    assert "Web Search (SerpApi): fetched 10 jobs from 2 queries, 1 searches" in caplog.text


def test_serpapi_429_logs_the_search_backends_own_text_for_a_rate_limit(fake_web, caplog):
    fake_web.search_status = {"a": 429}
    fake_web.search_errors = {"a": "Too many requests this hour."}

    with caplog.at_level(logging.WARNING):
        assert _run(_ctx(queries=["a", "b"])) == []

    assert "Too many requests this hour." in caplog.text
    assert [b["query"] for b in fake_web.search_bodies] == ["a"]


def test_serpapi_http_error_on_one_query_skips_only_that_query(fake_web, caplog):
    fake_web.search_status = {"bad": 503}
    fake_web.search_results = {"good": [_gh(1)]}
    fake_web.ats = _gh_ats(1)

    with caplog.at_level(logging.WARNING):
        jobs = _run(_ctx(queries=["bad", "good"]))

    assert [j.job_id for j in jobs] == ["1"]
    assert "query 'bad' failed" in caplog.text and "503" in caplog.text


def test_serpapi_200_with_another_error_text_skips_the_query(fake_web, caplog, monkeypatch):
    fake_web.search_results = {"good": [_gh(1)]}
    fake_web.ats = _gh_ats(1)
    original = fake_web._serpapi

    def with_error(request):
        if request.url.params["q"] == "odd":
            return httpx.Response(200, json={"error": "Something odd happened."})
        return original(request)

    monkeypatch.setattr(fake_web, "_serpapi", with_error)

    with caplog.at_level(logging.WARNING):
        jobs = _run(_ctx(queries=["odd", "good"]))

    assert [j.job_id for j in jobs] == ["1"]
    assert "Something odd happened." in caplog.text


def _all_logged(caplog) -> str:
    return "\n".join(f"{r.name} {r.getMessage()} {r.exc_text or ''}" for r in caplog.records)


@pytest.mark.parametrize("httpx_level", [logging.DEBUG, logging.INFO, logging.WARNING])
@pytest.mark.parametrize("failure", ["ok", "http-500", "429", "timeout"])
def test_serpapi_key_never_reaches_the_log(fake_web, monkeypatch, caplog, failure, httpx_level):
    fake_web.search_results = {"q": [_gh(1)]}
    fake_web.ats = _gh_ats(1)
    if failure == "http-500":
        fake_web.search_status = {"q": 500}
    elif failure == "429":
        fake_web.search_status = {"q": 429}
    elif failure == "timeout":

        def boom(request):
            raise httpx.ReadTimeout("timed out", request=request)

        monkeypatch.setattr(fake_web, "_serpapi", boom)
    monkeypatch.setattr(logging.getLogger("httpx"), "level", httpx_level)

    with caplog.at_level(logging.DEBUG):
        _run(_ctx(queries=["q"]))

    assert SERPAPI_TEST_KEY not in _all_logged(caplog)
    if failure == "ok":
        assert any("HTTP Request" in r.getMessage() for r in caplog.records) or httpx_level == logging.WARNING


@pytest.mark.parametrize(
    "status_at, searched_pages, expected",
    [({("a", 0): 429}, [0], 3), ({("a", 10): 429}, [0, 10], 2)],
    ids=["first-page", "later-page"],
)
def test_out_of_searches_counts_the_queries_that_never_got_a_search(
    fake_web, caplog, status_at, searched_pages, expected
):
    fake_web.search_results = {"a": [_gh(i) for i in range(1, 21)]}
    fake_web.search_status_at = status_at
    fake_web.ats = _gh_ats(*range(1, 21))

    with caplog.at_level(logging.WARNING):
        _run(_ctx(queries=["a", "b", "c"], max_results_per_query=20, max_results_per_run=100))

    assert _starts(fake_web, "a") == searched_pages
    assert f"skipping {expected} remaining queries" in caplog.text


def test_posting_page_links_with_no_firecrawl_key_are_not_flagged_as_an_unsupported_site(fake_web, monkeypatch, caplog):
    monkeypatch.delenv("FIRECRAWL_API_KEY")
    fake_web.search_results = {"q": [_linkedin(1), _linkedin(2)]}

    with caplog.at_level(logging.INFO):
        assert _run(_ctx(queries=["q"])) == []

    assert "unsupported site" not in caplog.text


def test_posting_page_links_after_a_scrape_402_are_not_flagged_as_an_unsupported_site(fake_web, caplog):
    fake_web.search_results = {"first": [_linkedin(1)], "second": [_linkedin(2)]}
    fake_web.scrape_status = {_linkedin(1): 402}

    with caplog.at_level(logging.INFO):
        assert _run(_ctx(queries=["first", "second"])) == []

    assert "unsupported site" not in caplog.text
    assert _linkedin(2) not in fake_web.scraped_urls


def test_scraping_unavailable_reason_follows_the_firecrawl_key_whichever_backend_is_active(monkeypatch):
    provider = WebSearchProvider()
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    assert provider.scraping_unavailable_reason() == "Set FIRECRAWL_API_KEY"
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc")
    assert provider.scraping_unavailable_reason() is None


def _result_log(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Web Search result")]


def test_result_log_shows_each_serpapi_result_under_a_page_header(fake_web, monkeypatch, caplog):
    monkeypatch.setenv("WEB_SEARCH_LOG_RESULTS", "on")
    fake_web.search_results = {"staff engineer": [_gh(1), _gh(2)]}
    fake_web.result_details = {
        _gh(1): {"title": "Staff Engineer | Acme", "snippet": "Acme is hiring a Staff Engineer."},
        _gh(2): {"title": "Platform Lead", "snippet": "Lead the platform\nteam."},
    }

    with caplog.at_level(logging.INFO):
        _run(_ctx(queries=["staff engineer"]))

    assert _result_log(caplog) == [
        "Web Search results: SerpApi query='staff engineer' recency=week page=1 (2 results) "
        "google_url=https://www.google.com/search?q=staff+engineer&tbs=qdr:w&start=0",
        "Web Search result: query='staff engineer' #1 'Staff Engineer | Acme' | "
        "https://boards.greenhouse.io/acme/jobs/1 | 'Acme is hiring a Staff Engineer.'",
        "Web Search result: query='staff engineer' #2 'Platform Lead' | "
        "https://boards.greenhouse.io/acme/jobs/2 | 'Lead the platform\\nteam.'",
    ]


@pytest.mark.parametrize(
    ("flag", "logged"),
    [
        (None, False),
        ("", False),
        ("off", False),
        ("0", False),
        ("false", False),
        ("no", False),
        ("on", True),
        (" ON ", True),
        ("1", True),
        ("true", True),
        ("Yes", True),
    ],
)
def test_result_log_is_off_unless_the_flag_turns_it_on(fake_web, monkeypatch, caplog, flag, logged):
    if flag is None:
        monkeypatch.delenv("WEB_SEARCH_LOG_RESULTS", raising=False)
    else:
        monkeypatch.setenv("WEB_SEARCH_LOG_RESULTS", flag)
    fake_web.search_results = {"q": [_gh(1)]}

    with caplog.at_level(logging.INFO):
        _run(_ctx(queries=["q"]))

    assert bool(_result_log(caplog)) is logged


def test_result_log_ranks_results_across_pages_and_names_what_the_limit_cut(fake_web, monkeypatch, caplog):
    monkeypatch.setenv("WEB_SEARCH_LOG_RESULTS", "on")
    fake_web.search_results = {"q": [_gh(i) for i in range(1, 31)]}

    with caplog.at_level(logging.INFO):
        _run(_ctx(queries=["q"], max_results_per_query=25, max_results_per_run=100))

    lines = _result_log(caplog)
    assert [line for line in lines if line.startswith("Web Search results:")] == [
        "Web Search results: SerpApi query='q' recency=week page=1 (10 results) "
        "google_url=https://www.google.com/search?q=q&tbs=qdr:w&start=0",
        "Web Search results: SerpApi query='q' recency=week page=2 (10 results) "
        "google_url=https://www.google.com/search?q=q&tbs=qdr:w&start=10",
        "Web Search results: SerpApi query='q' recency=week page=3 (5 results; max_results_per_query cut 5) "
        "google_url=https://www.google.com/search?q=q&tbs=qdr:w&start=20",
    ]
    ranks = [int(line.split(" #")[1].split(" ")[0]) for line in lines if line.startswith("Web Search result:")]
    assert ranks == list(range(1, 26))
    assert lines[-1] == "Web Search result: query='q' #25 't' | https://boards.greenhouse.io/acme/jobs/25 | ''"


def test_result_log_shows_an_empty_page_but_not_a_failed_search(fake_web, monkeypatch, caplog):
    monkeypatch.setenv("WEB_SEARCH_LOG_RESULTS", "on")
    fake_web.search_results = {"empty": [], "broken": [_gh(1)]}
    fake_web.search_status = {"broken": 500}

    with caplog.at_level(logging.INFO):
        _run(_ctx(queries=["empty", "broken"]))

    assert _result_log(caplog) == [
        "Web Search results: SerpApi query='empty' recency=week page=1 (0 results) "
        "google_url=https://www.google.com/search?q=empty&tbs=qdr:w&start=0",
    ]


def test_result_log_shows_firecrawl_results_without_a_google_url(fake_web, monkeypatch, caplog):
    monkeypatch.setenv("WEB_SEARCH_BACKEND", "firecrawl")
    monkeypatch.setenv("WEB_SEARCH_LOG_RESULTS", "on")
    goto = "https://www.google.com/goto?url=https://boards.greenhouse.io/acme/jobs/2"
    fake_web.search_results = {"q": [_gh(1), goto]}
    fake_web.result_details = {
        _gh(1): {"title": "Staff Engineer", "description": "Acme is hiring."},
        goto: {"title": None, "description": None},
    }

    with caplog.at_level(logging.INFO):
        _run(_ctx(queries=["q"], recency="month"))

    assert _result_log(caplog) == [
        "Web Search results: Firecrawl query='q' recency=month page=1 (2 results)",
        "Web Search result: query='q' #1 'Staff Engineer' | https://boards.greenhouse.io/acme/jobs/1 | 'Acme is hiring.'",
        f"Web Search result: query='q' #2 '' | {goto} | ''",
    ]
