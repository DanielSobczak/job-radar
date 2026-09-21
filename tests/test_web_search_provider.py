import asyncio
import json
import logging
import re
from pathlib import Path

import httpx
import pytest

from src.providers import PROVIDER_REGISTRY, ProviderContext
from src.providers.web_search import WebSearchProvider
from src.main import build_parser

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
    """Routes httpx requests: Firecrawl search by query, ATS APIs by URL."""

    def __init__(self, search_results=None, search_status=None, ats=None):
        self.search_results: dict[str, list[str]] = search_results or {}
        self.search_status: dict[str, int] = search_status or {}
        self.ats: dict[str, dict] = ats or {}
        self.pages: dict[str, str] = {}
        self.scrape_status: dict[str, int] = {}
        self.search_bodies: list[dict] = []
        self.search_headers: list[httpx.Headers] = []
        self.scrape_bodies: list[dict] = []
        self.ats_requests: list[str] = []

    @property
    def scraped_urls(self) -> list[str]:
        return [body["url"] for body in self.scrape_bodies]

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

        if url == FIRECRAWL_SCRAPE_URL:
            body = json.loads(request.content)
            self.scrape_bodies.append(body)
            page_url = body["url"]
            status = self.scrape_status.get(page_url)
            if status:
                return httpx.Response(status, json={"success": False, "error": "nope"})
            html = self.pages.get(page_url)
            metadata = {"sourceURL": page_url, "statusCode": 200 if html is not None else 404}
            return httpx.Response(200, json={"success": True, "data": {"rawHtml": html or "", "metadata": metadata}})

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

    jobs = _run(_ctx(queries=["a", "b", "c"], max_results_per_run=3, max_scrapes_per_run=0))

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
            "https://www.linkedin.com/jobs/search?keywords=python",
        ]
    }
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}
    fake_web.pages = {"https://www.linkedin.com/jobs/view/1": _posting_page()}

    with caplog.at_level(logging.INFO):
        _run(_ctx(queries=["q"]))

    assert "results=4 resolved=2 fetched=1 scraped=1 extracted=1 dropped=1" in caplog.text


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


def test_out_of_credits_while_scraping_stops_remaining_queries_and_keeps_jobs(fake_web, caplog):
    fake_web.search_results = {
        "first": ["https://boards.greenhouse.io/acme/jobs/1", _linkedin(1), _linkedin(2)],
        "second": [_linkedin(3)],
    }
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}
    fake_web.pages = {_linkedin(1): _posting_page()}
    fake_web.scrape_status = {_linkedin(2): 402}

    with caplog.at_level(logging.WARNING):
        jobs = _run(_ctx(queries=["first", "second"]))

    assert sorted(j.job_id for j in jobs) == ["1", "1"]
    assert {j.ats_platform for j in jobs} == {"greenhouse", "linkedin"}
    assert [b["query"] for b in fake_web.search_bodies] == ["first"]
    assert "credits" in caplog.text.lower()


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


def test_ats_only_queries_stop_once_the_run_cap_is_full_even_with_scrape_budget_left(fake_web):
    fake_web.search_results = {
        "a": [f"https://boards.greenhouse.io/acme/jobs/{i}" for i in (1, 2)],
        "b": ["https://boards.greenhouse.io/acme/jobs/3"],
        "c": ["https://boards.greenhouse.io/acme/jobs/4"],
    }
    fake_web.ats = {
        f"https://boards-api.greenhouse.io/v1/boards/acme/jobs/{i}": _greenhouse_payload(str(i)) for i in range(1, 5)
    }

    jobs = _run(_ctx(queries=["a", "b", "c"], max_results_per_run=2))

    assert sorted(j.job_id for j in jobs) == ["1", "2"]
    assert [b["query"] for b in fake_web.search_bodies] == ["a", "b"]


def test_mixed_queries_keep_running_while_one_kind_still_has_budget(fake_web):
    fake_web.search_results = {
        "ats": ["https://boards.greenhouse.io/acme/jobs/1"],
        "more-ats": ["https://boards.greenhouse.io/acme/jobs/2"],
        "linkedin": [_linkedin(1)],
    }
    fake_web.ats = {"https://boards-api.greenhouse.io/v1/boards/acme/jobs/1": _greenhouse_payload("1")}
    fake_web.pages = {_linkedin(1): _posting_page()}

    jobs = _run(_ctx(queries=["ats", "linkedin", "more-ats"], max_results_per_run=1))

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
