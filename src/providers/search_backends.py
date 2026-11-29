"""Search Backends: the services that run a Profile's Search Queries and return Search Results.

One thin in-repo adapter per Search Backend, following the same approach as ADR-0001 (the in-repo
adapter for LLM Providers): plain httpx, no SDK.
A Search Backend hands back a Search Query's Search Results one page at a time, so the caller can
handle a page before paying for the next one.

SerpApi takes its key as a query parameter, and httpx error messages and request logs include the
URL. Nothing here raises or logs a URL: failures surface as SearchError with a safe message, and a
log filter on the `httpx` logger redacts the key from its own request lines.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

RECENCY_TBS = {"day": "qdr:d", "week": "qdr:w", "month": "qdr:m"}

SERPAPI_SEARCH_URL = "https://serpapi.com/search"
SERPAPI_PAGE_SIZE = 10
SERPAPI_NO_RESULTS_ERROR = "Google hasn't returned any results for this query."
# Generous: SerpApi's date-filtered searches that match nothing have been slow.
SERPAPI_REQUEST_TIMEOUT = 60

FIRECRAWL_SEARCH_URL = "https://api.firecrawl.dev/v2/search"
FIRECRAWL_REQUEST_TIMEOUT = 30
FIRECRAWL_OUT_OF_CREDITS_STATUS = 402  # shared with web_search.py's scrape calls

SERPAPI_OUT_OF_SEARCHES_STATUS = 429


@dataclass(frozen=True)
class SearchResult:
    """One hit a Search Backend returned for a Search Query. A missing title or snippet is ""."""

    url: str
    title: str
    snippet: str
    position: int  # rank within the Search Query, counted from 1 across its pages


@dataclass(frozen=True)
class SearchPage:
    """One page of a Search Query's Search Results, in result order."""

    results: list[SearchResult]
    google_url: str | None = None  # the Google search SerpApi ran for this page
    trimmed: int = 0  # results the query's limit cut from the end of this page


class SearchOutOfCredits(Exception):
    """The Search Backend refused a search because its searches or credits are used up (or throttled)."""


class SearchError(Exception):
    """A failed search request. The message never contains a request URL or an API key."""


def _error_text(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    text = payload.get("error") if isinstance(payload, dict) else None
    return text.strip() if isinstance(text, str) and text.strip() else f"HTTP {response.status_code}"


async def _request(client: httpx.AsyncClient, method: str, url: str, timeout: float, **kwargs: Any) -> httpx.Response:
    try:
        return await client.request(method, url, timeout=timeout, **kwargs)
    except httpx.HTTPError as exc:
        # str(exc) can carry the request URL, so only the error type is kept.
        raise SearchError(type(exc).__name__) from None


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        raise SearchError("response was not valid JSON") from None


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


class SearchBackend(Protocol):
    """What the Web Search provider needs from a Search Backend."""

    name: str
    display_name: str
    key_env: str

    def search(
        self, client: httpx.AsyncClient, api_key: str, query: str, recency: str, limit: int
    ) -> AsyncIterator[SearchPage]: ...


class SerpApiBackend:
    name = "serpapi"
    display_name = "SerpApi"
    key_env = "SERPAPI_API_KEY"

    async def search(
        self, client: httpx.AsyncClient, api_key: str, query: str, recency: str, limit: int
    ) -> AsyncIterator[SearchPage]:
        """Yield the query's organic results, one page per request, at most `limit` results in all.

        Paging stops after a short page (fewer than 10 results) or once `limit` results were yielded;
        the caller stops earlier by not asking for the next page.
        """
        returned = 0
        start = 0
        while returned < limit:
            page = await self._page(client, api_key, query, recency, start)
            results = page.results[: limit - returned]
            yield SearchPage(results, page.google_url, trimmed=len(page.results) - len(results))
            returned += len(results)
            if len(results) < SERPAPI_PAGE_SIZE:
                return
            start += SERPAPI_PAGE_SIZE

    async def _page(
        self, client: httpx.AsyncClient, api_key: str, query: str, recency: str, start: int
    ) -> SearchPage:
        response = await _request(
            client,
            "GET",
            SERPAPI_SEARCH_URL,
            SERPAPI_REQUEST_TIMEOUT,
            params={
                "api_key": api_key,
                "engine": "google",
                "q": query,
                "tbs": RECENCY_TBS[recency],
                "start": start,
            },
        )
        if response.status_code == SERPAPI_OUT_OF_SEARCHES_STATUS:
            # Covers both an empty quota and the hourly throughput limit; the text tells them apart.
            raise SearchOutOfCredits(_error_text(response))
        if response.status_code >= 400:
            raise SearchError(f"HTTP {response.status_code}: {_error_text(response)}")
        payload = _json(response)
        if not isinstance(payload, dict):
            raise SearchError("unexpected response")
        metadata = payload.get("search_metadata")
        google_url = (_text(metadata.get("google_url")) if isinstance(metadata, dict) else "") or None
        error = payload.get("error")
        if isinstance(error, str) and error.strip():
            if error.strip() == SERPAPI_NO_RESULTS_ERROR:
                return SearchPage([], google_url)
            raise SearchError(error.strip())
        organic = payload.get("organic_results")
        organic = organic if isinstance(organic, list) else []
        items = [item for item in organic if isinstance(item, dict) and item.get("link")]
        results = [
            SearchResult(str(item["link"]), _text(item.get("title")), _text(item.get("snippet")), start + index)
            for index, item in enumerate(items, start=1)
        ]
        return SearchPage(results, google_url)


class FirecrawlBackend:
    name = "firecrawl"
    display_name = "Firecrawl"
    key_env = "FIRECRAWL_API_KEY"

    async def search(
        self, client: httpx.AsyncClient, api_key: str, query: str, recency: str, limit: int
    ) -> AsyncIterator[SearchPage]:
        """Yield all of the query's results as a single page (one request, `limit` set)."""
        response = await _request(
            client,
            "POST",
            FIRECRAWL_SEARCH_URL,
            FIRECRAWL_REQUEST_TIMEOUT,
            headers={"Authorization": f"Bearer {api_key}"},
            json={"query": query, "limit": limit, "tbs": RECENCY_TBS[recency]},
        )
        if response.status_code == FIRECRAWL_OUT_OF_CREDITS_STATUS:
            raise SearchOutOfCredits(_error_text(response))
        if response.status_code >= 400:
            raise SearchError(f"HTTP {response.status_code}: {_error_text(response)}")
        yield SearchPage(_firecrawl_results(_json(response)))


def _firecrawl_results(payload: Any) -> list[SearchResult]:
    data = payload.get("data") if isinstance(payload, dict) else None
    items = data.get("web") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    hits = [item for item in items if isinstance(item, dict) and item.get("url")]
    return [
        SearchResult(str(item["url"]), _text(item.get("title")), _text(item.get("description")), position)
        for position, item in enumerate(hits, start=1)
    ]


BACKENDS: dict[str, SearchBackend] = {backend.name: backend for backend in (SerpApiBackend(), FirecrawlBackend())}
DEFAULT_BACKEND = "serpapi"


def active_backend() -> tuple[SearchBackend | None, str | None]:
    """The Search Backend chosen by WEB_SEARCH_BACKEND, or None with the reason it can't be used."""
    raw = os.getenv("WEB_SEARCH_BACKEND", "")
    name = raw.strip().lower() or DEFAULT_BACKEND
    backend = BACKENDS.get(name)
    if backend is None:
        return None, f"Unsupported WEB_SEARCH_BACKEND '{raw.strip()}' ({', '.join(BACKENDS)})"
    return backend, None


def selected_backend() -> SearchBackend | None:
    """The Search Backend chosen by WEB_SEARCH_BACKEND, or None when the value is unsupported."""
    return active_backend()[0]


class _RedactApiKey(logging.Filter):
    """httpx logs every request line with its URL at INFO; SerpApi's key is in that URL."""

    _API_KEY = re.compile(r"(api_key=)[^&\s\"']+")

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if "api_key=" in message:
            record.msg = self._API_KEY.sub(r"\1***", message)
            record.args = ()
        return True


def _install_log_redaction() -> None:
    logger = logging.getLogger("httpx")
    if not any(isinstance(f, _RedactApiKey) for f in logger.filters):
        logger.addFilter(_RedactApiKey())


_install_log_redaction()
