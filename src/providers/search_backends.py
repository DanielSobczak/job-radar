"""Search Backends: the services that run a Profile's Search Queries and return result links.

One thin in-repo adapter per Search Backend, following the same approach as ADR-0001 (the in-repo
adapter for LLM Providers): plain httpx, no SDK.
A Search Backend hands back a Search Query's links one page at a time, so the caller can handle a
page before paying for the next one.

SerpApi takes its key as a query parameter, and httpx error messages and request logs include the
URL. Nothing here raises or logs a URL: failures surface as SearchError with a safe message, and a
log filter on the `httpx` logger redacts the key from its own request lines.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import AsyncIterator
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


class SearchBackend(Protocol):
    """What the Web Search provider needs from a Search Backend."""

    name: str
    display_name: str
    key_env: str

    def search(
        self, client: httpx.AsyncClient, api_key: str, query: str, recency: str, limit: int
    ) -> AsyncIterator[list[str]]: ...


class SerpApiBackend:
    name = "serpapi"
    display_name = "SerpApi"
    key_env = "SERPAPI_API_KEY"

    async def search(
        self, client: httpx.AsyncClient, api_key: str, query: str, recency: str, limit: int
    ) -> AsyncIterator[list[str]]:
        """Yield the query's organic links, one page per request, at most `limit` links in all.

        Paging stops after a short page (fewer than 10 links) or once `limit` links were yielded;
        the caller stops earlier by not asking for the next page.
        """
        returned = 0
        start = 0
        while returned < limit:
            page = await self._page(client, api_key, query, recency, start)
            page = page[: limit - returned]
            yield page
            returned += len(page)
            if len(page) < SERPAPI_PAGE_SIZE:
                return
            start += SERPAPI_PAGE_SIZE

    async def _page(
        self, client: httpx.AsyncClient, api_key: str, query: str, recency: str, start: int
    ) -> list[str]:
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
        error = payload.get("error")
        if isinstance(error, str) and error.strip():
            if error.strip() == SERPAPI_NO_RESULTS_ERROR:
                return []
            raise SearchError(error.strip())
        results = payload.get("organic_results")
        if not isinstance(results, list):
            return []
        return [str(item["link"]) for item in results if isinstance(item, dict) and item.get("link")]


class FirecrawlBackend:
    name = "firecrawl"
    display_name = "Firecrawl"
    key_env = "FIRECRAWL_API_KEY"

    async def search(
        self, client: httpx.AsyncClient, api_key: str, query: str, recency: str, limit: int
    ) -> AsyncIterator[list[str]]:
        """Yield all of the query's links as a single page (one request, `limit` set)."""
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
        yield _result_urls(_json(response))


def _result_urls(payload: Any) -> list[str]:
    data = payload.get("data") if isinstance(payload, dict) else None
    items = data.get("web") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    return [str(item["url"]) for item in items if isinstance(item, dict) and item.get("url")]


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
