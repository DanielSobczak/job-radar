import asyncio

import httpx
import pytest

from src.job_resolver import resolve_job_ref
from src.providers.ats_resolvers import fetch_supported_job


@pytest.mark.parametrize(
    "url, platform, company_slug, job_id",
    [
        # Canonical posting URLs
        ("https://boards.greenhouse.io/acme/jobs/123", "greenhouse", "acme", "123"),
        ("https://job-boards.greenhouse.io/acme/jobs/123#app", "greenhouse", "acme", "123"),
        ("https://boards.greenhouse.io/acme/jobs/123?gh_src=abc", "greenhouse", "acme", "123"),
        ("https://jobs.ashbyhq.com/beta/abc-123", "ashby", "beta", "abc-123"),
        ("https://jobs.lever.co/gamma/0f1e-22", "lever", "gamma", "0f1e-22"),
        ("https://apply.workable.com/acme/j/ABC123/", "workable", "acme", "ABC123"),
        # Apply pages and other action segments
        ("https://jobs.ashbyhq.com/beta/abc-123/application", "ashby", "beta", "abc-123"),
        ("https://jobs.ashbyhq.com/beta/abc-123/application?utm_source=x", "ashby", "beta", "abc-123"),
        ("https://jobs.lever.co/gamma/0f1e-22/apply", "lever", "gamma", "0f1e-22"),
        ("https://apply.workable.com/acme/j/ABC123/apply/", "workable", "acme", "ABC123"),
        ("https://boards.greenhouse.io/acme/jobs/123/apply", "greenhouse", "acme", "123"),
        (
            "https://acme.wd5.myworkdayjobs.com/en-US/External/job/Berlin/Engineer_R123/apply",
            "workday",
            "acme",
            "Engineer_R123",
        ),
        (
            "https://acme.wd5.myworkdayjobs.com/de-DE/External/job/Berlin/Engineer_R123/apply/applyManually",
            "workday",
            "acme",
            "Engineer_R123",
        ),
        # Lever's lever-via param is a referral token, not the posting id
        ("https://jobs.lever.co/gamma/0f1e-22?lever-via=Xy12ab", "lever", "gamma", "0f1e-22"),
        ("https://jobs.lever.co/gamma/0f1e-22/apply?lever-via=Xy12ab", "lever", "gamma", "0f1e-22"),
        # SmartRecruiters postings carry a title slug after the numeric id
        (
            "https://jobs.smartrecruiters.com/Acme/744000012345678-senior-engineer",
            "smartrecruiters",
            "acme",
            "744000012345678",
        ),
        ("https://jobs.smartrecruiters.com/Acme/744000012345678", "smartrecruiters", "acme", "744000012345678"),
    ],
)
def test_resolves_posting_id(url, platform, company_slug, job_id):
    ref = resolve_job_ref(url)

    assert (ref.platform, ref.company_slug, ref.job_id) == (platform, company_slug, job_id)


def test_non_ats_url_is_unresolved():
    ref = resolve_job_ref("https://www.linkedin.com/jobs/view/999")

    assert (ref.platform, ref.company_slug, ref.job_id) == (None, None, None)


def test_apply_url_resolves_to_the_same_ref_as_its_posting():
    canonical = resolve_job_ref("https://jobs.lever.co/gamma/0f1e-22")
    apply = resolve_job_ref("https://jobs.lever.co/gamma/0f1e-22/apply")

    assert (apply.platform, apply.company_slug, apply.job_id) == (
        canonical.platform,
        canonical.company_slug,
        canonical.job_id,
    )


def _fetch(url: str, routes: dict[str, dict]):
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = str(request.url).split("?")[0]
        requests.append(path)
        if path in routes:
            return httpx.Response(200, json=routes[path])
        return httpx.Response(404, json={})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetch_supported_job(client, resolve_job_ref(url))

    return asyncio.run(run()), requests


def test_ashby_application_page_fetches_the_posting():
    job, _ = _fetch(
        "https://jobs.ashbyhq.com/beta/abc-123/application",
        {"https://api.ashbyhq.com/posting-api/job-board/beta": {"jobs": [{"id": "abc-123", "title": "Engineer"}]}},
    )

    assert job is not None
    assert (job.job_id, job.title) == ("abc-123", "Engineer")


def test_lever_apply_page_fetches_the_posting():
    job, _ = _fetch(
        "https://jobs.lever.co/gamma/0f1e-22/apply",
        {"https://api.lever.co/v0/postings/gamma/0f1e-22": {"id": "0f1e-22", "text": "Engineer"}},
    )

    assert job is not None
    assert (job.job_id, job.title) == ("0f1e-22", "Engineer")


def test_workable_apply_page_fetches_the_posting():
    job, _ = _fetch(
        "https://apply.workable.com/acme/j/ABC123/apply/",
        {"https://apply.workable.com/api/v3/accounts/acme/jobs/ABC123": {"shortcode": "ABC123", "title": "Engineer"}},
    )

    assert job is not None
    assert (job.job_id, job.title) == ("ABC123", "Engineer")


def test_workday_apply_page_fetches_the_posting_detail_without_the_action_segment():
    job, requests = _fetch(
        "https://acme.wd5.myworkdayjobs.com/en-US/External/job/Berlin/Engineer_R123/apply",
        {
            "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/job/Berlin/Engineer_R123": {
                "jobPostingInfo": {"title": "Engineer", "jobDescription": "Build."}
            }
        },
    )

    assert job is not None
    assert (job.job_id, job.title) == ("Engineer_R123", "Engineer")
    assert requests == ["https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/job/Berlin/Engineer_R123"]


def test_smartrecruiters_posting_with_title_slug_fetches_by_numeric_id():
    job, _ = _fetch(
        "https://jobs.smartrecruiters.com/Acme/744000012345678-senior-engineer",
        {
            "https://api.smartrecruiters.com/v1/companies/acme/postings/744000012345678": {
                "id": "744000012345678",
                "name": "Senior Engineer",
            }
        },
    )

    assert job is not None
    assert (job.job_id, job.title) == ("744000012345678", "Senior Engineer")
