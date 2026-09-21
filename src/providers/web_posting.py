"""Turn a scraped non-ATS posting page (LinkedIn, Indeed, a company careers page) into a RawJob.

The page's schema.org JobPosting JSON-LD is the source of truth. Pages without one are
not postings as far as Job Radar is concerned.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse

from src.models import RawJob
from src.providers.utils import slugify, strip_html
from src.salary import parse_salary_string

_JSON_LD_PATTERN = re.compile(
    r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)

# Last path segments of careers indexes and search pages, which list postings rather than being one.
_LISTING_SEGMENTS = {
    "career", "careers", "job", "jobs", "jobs-search", "join-us", "open-positions", "openings",
    "opportunities", "positions", "search", "vacancies", "work-with-us",
}
_SEARCH_PARAMS = {"q", "query", "keywords", "search"}
# Path segments of editorial pages, which talk about hiring rather than being a posting.
_EDITORIAL_SEGMENTS = {"article", "articles", "blog", "blogs", "news", "posts", "press", "stories"}
_DATE_SEGMENT = re.compile(r"^(19|20)\d{2}$")
_TRACKING_PARAMS = {"fbclid", "gclid", "ref", "refid", "source", "src", "trk"}
# Sites that show up in job searches but never host a posting with JobPosting data.
_NON_POSTING_HOSTS = {
    "facebook.com", "github.com", "instagram.com", "medium.com", "reddit.com",
    "twitter.com", "wikipedia.org", "x.com", "youtube.com",
}
_SECOND_LEVEL_SUFFIXES = {"ac", "co", "com", "edu", "gov", "net", "org"}


@dataclass(frozen=True)
class PostingPage:
    """A search result URL believed to be a single posting, keyed by its site identity."""

    url: str
    site: str
    posting_id: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.site, self.posting_id)


def posting_page(url: str) -> PostingPage | None:
    """Return the page's site identity, or None when the URL is not a single posting."""
    parsed = urlparse(url)
    host = parsed.netloc.lower().split(":")[0]
    path = parsed.path

    if host == "linkedin.com" or host.endswith(".linkedin.com"):
        match = re.search(r"/jobs/view/(?:[^/]*?-)?(\d+)/?$", path)
        return PostingPage(url, "linkedin", match.group(1)) if match else None

    if re.search(r"(^|\.)indeed\.[a-z.]+$", host):
        job_key = parse_qs(parsed.query).get("jk", [""])[0]
        if job_key and (path.endswith("/viewjob") or path == "/rc/clk"):
            return PostingPage(url, "indeed", job_key)
        return None

    site = _registrable_domain(host)
    if not site or site in _NON_POSTING_HOSTS:
        return None
    segments = [segment.lower() for segment in path.split("/") if segment]
    params = _identifying_params(parsed.query)
    if not segments or "search" in segments or _SEARCH_PARAMS & {key.lower() for key, _ in params}:
        return None
    if _EDITORIAL_SEGMENTS & set(segments) or any(_DATE_SEGMENT.match(segment) for segment in segments):
        return None
    # /careers is an index, but /careers/job?id=123 is a posting.
    if segments[-1] in _LISTING_SEGMENTS and not params:
        return None
    return PostingPage(url, site, _url_hash(host, path, params))


def is_careers_index(url: str) -> bool:
    """True when the URL looks like a company careers index (acme.com/careers), which lists postings."""
    parsed = urlparse(url)
    host = parsed.netloc.lower().split(":")[0]
    if host == "linkedin.com" or host.endswith(".linkedin.com") or re.search(r"(^|\.)indeed\.[a-z.]+$", host):
        return False
    site = _registrable_domain(host)
    if not site or site in _NON_POSTING_HOSTS or _identifying_params(parsed.query):
        return False
    segments = [segment.lower() for segment in parsed.path.split("/") if segment]
    if "search" in segments or _EDITORIAL_SEGMENTS & set(segments):
        return False
    if not segments:
        # careers.acme.com/ or jobs.acme.com/
        return host.split(".")[0] in {"careers", "jobs"}
    return segments[-1] in _LISTING_SEGMENTS


def board_matches_site(url: str, company_slug: str) -> bool:
    """True when an ATS board slug plausibly belongs to the page's site (acme.com -> acme, acmeinc).

    Guards careers-index expansion: a job aggregator's /jobs page links to many companies' boards.
    """
    host = urlparse(url).netloc.lower().split(":")[0]
    name = re.sub(r"[^a-z0-9]", "", _registrable_domain(host).split(".")[0])
    slug = re.sub(r"[^a-z0-9]", "", company_slug.lower())
    return bool(name and slug) and (name in slug or slug in name)


def _registrable_domain(host: str) -> str:
    """Best-effort registrable domain: careers.acme.com -> acme.com, jobs.acme.co.uk -> acme.co.uk."""
    labels = [label for label in host.split(".") if label]
    if len(labels) < 2:
        return ""
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _identifying_params(query: str) -> list[tuple[str, str]]:
    """Query params minus tracking ones, sorted so equivalent URLs compare equal."""
    return sorted(
        (key, value)
        for key, value in parse_qsl(query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_PARAMS
    )


def _url_hash(host: str, path: str, params: list[tuple[str, str]]) -> str:
    """Hash of the URL without scheme, www., trailing slash, fragment or tracking params."""
    canonical = f"{host.removeprefix('www.')}{path.rstrip('/')}?{urlencode(params)}"
    return hashlib.sha1(canonical.encode()).hexdigest()[:16]


def _find_job_posting(obj: Any) -> dict[str, Any] | None:
    if isinstance(obj, list):
        for item in obj:
            found = _find_job_posting(item)
            if found:
                return found
        return None
    if not isinstance(obj, dict):
        return None
    types = obj.get("@type")
    types = types if isinstance(types, list) else [types]
    if any(str(t).lower() == "jobposting" for t in types):
        return obj
    return _find_job_posting(obj.get("@graph"))


def extract_job_posting(html: str) -> dict[str, Any] | None:
    """Return the first schema.org JobPosting object embedded in the page, if any."""
    for match in _JSON_LD_PATTERN.finditer(html or ""):
        try:
            data = json.loads(match.group(1).strip())
        except json.JSONDecodeError:
            continue
        found = _find_job_posting(data)
        if found:
            return found
    return None


def _text(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("name")
    return str(value).strip() if isinstance(value, (str, int, float)) else ""


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def _location(posting: dict[str, Any]) -> str:
    locations: list[str] = []
    if any(str(kind).upper() == "TELECOMMUTE" for kind in _as_list(posting.get("jobLocationType"))):
        regions = [_text(region) for region in _as_list(posting.get("applicantLocationRequirements"))]
        regions = [region for region in regions if region]
        locations.append(f"Remote ({', '.join(regions)})" if regions else "Remote")

    places = _as_list(posting.get("jobLocation"))
    for place in places:
        address = place.get("address") if isinstance(place, dict) else None
        if not isinstance(address, dict):
            continue
        parts = [
            _text(address.get(field))
            for field in ("addressLocality", "addressRegion", "addressCountry")
        ]
        location = ", ".join(part for part in parts if part)
        if location and location not in locations:
            locations.append(location)
    return "; ".join(locations)


def _amount(value: Any) -> float | None:
    """A salary figure given as a number or a numeric string such as "90,000"."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None


def _number(value: int | float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def _salary(posting: dict[str, Any]) -> str | None:
    """Render baseSalary as text parse_salary_string understands, e.g. "EUR 70000 - 90000 per year"."""
    salary = posting.get("baseSalary")
    if not isinstance(salary, dict):
        return None
    value = salary.get("value")
    amount = value if isinstance(value, dict) else {"value": value}
    low = _amount(amount.get("minValue", amount.get("value")))
    high = _amount(amount.get("maxValue")) or low
    if low is None or high is None:
        return None
    currency = _text(salary.get("currency")) or _text(amount.get("currency"))
    unit = _text(amount.get("unitText")).lower()
    text = f"{currency} {_number(low)}" if low == high else f"{currency} {_number(low)} - {_number(high)}"
    return f"{text} per {unit}".strip() if unit else text.strip()


def raw_job_from_page(page: PostingPage, html: str) -> RawJob | None:
    """Build a RawJob from the page's JobPosting JSON-LD, or None when it has none."""
    posting = extract_job_posting(html)
    if not posting:
        return None

    title = strip_html(_text(posting.get("title")))
    description = strip_html(_text(posting.get("description")))
    if not title or not description:
        return None

    company_name = _text(posting.get("hiringOrganization")) or "Unknown"
    salary = _salary(posting)
    salary_min, salary_max, salary_currency = parse_salary_string(salary)
    return RawJob(
        ats_platform=page.site,
        company_slug=slugify(company_name),
        company_name=company_name,
        job_id=page.posting_id,
        title=title,
        location=_location(posting),
        url=page.url,
        description=description,
        posted_at=_text(posting.get("datePosted")) or None,
        fetched_at=datetime.now(timezone.utc).isoformat(),
        salary=salary,
        salary_min=salary_min,
        salary_max=salary_max,
        salary_currency=salary_currency,
    )
