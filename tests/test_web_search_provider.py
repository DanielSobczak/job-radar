import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest

from src.providers import PROVIDER_REGISTRY, ProviderContext
from src.providers.web_search import WebSearchProvider
from src.main import build_parser

FIRECRAWL_SEARCH_URL = "https://api.firecrawl.dev/v2/search"


def _greenhouse_payload(job_id: str, title: str = "Senior Python Engineer") -> dict:
    return {
        "id": int(job_id),
        "title": title,
        "absolute_url": f"https://boards.greenhouse.io/acme/jobs/{job_id}",
        "content": "<p>Build the platform.</p>",
        "location": {"name": "Berlin"},
        "updated_at": "2026-09-20T10:00:00Z",
    }


class FakeWeb:
    """Routes httpx requests: Firecrawl search by query, ATS APIs by URL."""

    def __init__(self, search_results=None, search_status=None, ats=None):
        self.search_results: dict[str, list[str]] = search_results or {}
        self.search_status: dict[str, int] = search_status or {}
        self.ats: dict[str, dict] = ats or {}
        self.search_bodies: list[dict] = []
        self.search_headers: list[httpx.Headers] = []
        self.ats_requests: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == FIRECRAWL_SEARCH_URL:
            body = json.loads(request.content)
            self.search_bodies.append(body)
            self.search_headers.append(request.headers)
            query = body["query"]
            status = self.search_status.get(query)
            if status:
                return httpx.Response(status, json={"success": False, "error": "nope"})
            web = [{"url": u, "title": "t", "description": "d"} for u in self.search_results.get(query, [])]
            return httpx.Response(200, json={"success": True, "data": {"web": web}})

        self.ats_requests.append(url.split("?")[0])
        for prefix, payload in self.ats.items():
            if url.startswith(prefix):
                return httpx.Response(200, json=payload)
        return httpx.Response(404, json={})


@pytest.fixture
def fake_web(monkeypatch):
    web = FakeWeb()
    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs.pop("verify", None)
        kwargs["transport"] = httpx.MockTransport(web.handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-test")
    return web


def _ctx(**settings) -> ProviderContext:
    return ProviderContext(
        companies={},
        profile_dir=Path("."),
        config={"providers": {"web_search": settings}},
    )


def _run(ctx: ProviderContext):
    return asyncio.run(WebSearchProvider().fetch_jobs(ctx))


def test_provider_is_registered_with_firecrawl_description():
    provider = PROVIDER_REGISTRY["web_search"]
    assert provider.display_name == "Web Search"
    assert "Firecrawl" in provider.description


def test_cli_default_sources_exclude_web_search():
    args = build_parser().parse_args([])
    assert "web_search" not in args.source


def test_missing_api_key_returns_empty_without_calls(fake_web, monkeypatch, caplog):
    monkeypatch.delenv("FIRECRAWL_API_KEY")
    fake_web.search_results = {"q": ["https://boards.greenhouse.io/acme/jobs/1"]}

    with caplog.at_level(logging.INFO):
        jobs = _run(_ctx(queries=["q"]))

    assert jobs == []
    assert fake_web.search_bodies == []
    assert "FIRECRAWL_API_KEY" in caplog.text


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
    # Non-ATS and listing-page results never trigger an ATS fetch.
    assert fake_web.ats_requests == ["https://boards-api.greenhouse.io/v1/boards/acme/jobs/123"]


def test_search_request_carries_key_recency_and_limit_without_scraping(fake_web):
    _run(_ctx(queries=["q"], recency="month", max_results_per_query=7))

    assert fake_web.search_headers[0]["authorization"] == "Bearer fc-test"
    body = fake_web.search_bodies[0]
    assert body["query"] == "q"
    assert body["limit"] == 7
    assert body["tbs"] == "qdr:m"
    assert "scrapeOptions" not in body


def test_defaults_to_past_week_and_low_limit(fake_web):
    _run(_ctx(queries=["q"]))

    body = fake_web.search_bodies[0]
    assert body["tbs"] == "qdr:w"
    assert body["limit"] == 10


def test_same_posting_across_queries_is_fetched_once(fake_web):
    url = "https://boards.greenhouse.io/acme/jobs/123"
    fake_web.search_results = {"a": [url], "b": [url + "?gh_src=abc"]}
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/123": _greenhouse_payload("123")}

    jobs = _run(_ctx(queries=["a", "b"]))

    assert len(jobs) == 1
    assert fake_web.ats_requests.count("https://boards-api.greenhouse.io/v1/boards/acme/jobs/123") == 1


def test_per_run_cap_limits_fetches_and_stops_searching(fake_web):
    fake_web.search_results = {
        "a": [f"https://boards.greenhouse.io/acme/jobs/{i}" for i in (1, 2)],
        "b": [f"https://boards.greenhouse.io/acme/jobs/{i}" for i in (3, 4)],
        "c": ["https://boards.greenhouse.io/acme/jobs/5"],
    }
    fake_web.ats = {
        f"https://boards-api.greenhouse.io/v1/boards/acme/jobs/{i}": _greenhouse_payload(str(i)) for i in range(1, 6)
    }

    jobs = _run(_ctx(queries=["a", "b", "c"], max_results_per_run=3))

    assert sorted(j.job_id for j in jobs) == ["1", "2", "3"]
    assert [b["query"] for b in fake_web.search_bodies] == ["a", "b"]


def test_failing_query_is_skipped_and_others_run(fake_web, caplog):
    fake_web.search_results = {"good": ["https://boards.greenhouse.io/acme/jobs/1"]}
    fake_web.search_status = {"bad": 500, "limited": 429}
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}

    with caplog.at_level(logging.WARNING):
        jobs = _run(_ctx(queries=["bad", "limited", "good"]))

    assert [j.job_id for j in jobs] == ["1"]
    assert "bad" in caplog.text and "limited" in caplog.text


def test_out_of_credits_stops_remaining_queries_and_keeps_partial_results(fake_web, caplog):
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
        ]
    }
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}

    with caplog.at_level(logging.INFO):
        _run(_ctx(queries=["q"]))

    assert "results=3 resolved=2 fetched=1 dropped=1" in caplog.text


def test_no_queries_returns_empty_without_calls(fake_web):
    assert _run(_ctx()) == []
    assert fake_web.search_bodies == []


@pytest.mark.parametrize(
    "listing_url",
    [
        "https://acme.bamboohr.com/careers",
        "https://acme.wd5.myworkdayjobs.com/en-US/External",
        "https://jobs.ashbyhq.com/Acme",
        "https://jobs.smartrecruiters.com/Acme",
    ],
)
def test_listing_pages_are_dropped_without_fetching_or_using_the_run_cap(fake_web, listing_url):
    fake_web.search_results = {
        "listings": [listing_url],
        "postings": ["https://boards.greenhouse.io/acme/jobs/1"],
    }
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}

    jobs = _run(_ctx(queries=["listings", "postings"], max_results_per_run=1))

    assert [j.job_id for j in jobs] == ["1"]
    assert fake_web.ats_requests == ["https://boards-api.greenhouse.io/v1/boards/acme/jobs/1"]


def test_progress_reaches_total_when_queries_fail_or_stop_early(fake_web):
    fake_web.search_status = {"bad": 500, "broke": 402}
    calls = []

    asyncio.run(WebSearchProvider().fetch_jobs(
        _ctx(queries=["bad", "broke", "never"]),
        progress_callback=lambda current, total: calls.append((current, total)),
    ))

    assert calls[-1] == (3, 3)
