from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from api.main import app
from api.routers import profile as profile_router

CONFIG = """\
keywords:
  title_patterns:
    high_confidence: [engineer]
providers:
  adzuna:
    daily_budget: 100
  web_search:
    enabled: true
    recency: month
    max_results_per_query: 5
    max_results_per_run: 20
    max_scrapes_per_run: 0
    max_listings_per_run: 2
    queries:
      - 'site:jobs.ashbyhq.com "senior python"'
"""

SETTINGS = {
    "enabled": True,
    "recency": "day",
    "max_results_per_query": 7,
    "max_results_per_run": 30,
    "max_scrapes_per_run": 4,
    "max_listings_per_run": 0,
    "queries": ['"staff engineer" fintech Berlin', "site:linkedin.com/jobs python"],
}


@pytest.fixture(autouse=True)
def _default_search_backend(monkeypatch):
    """Start from a deployment with no Search Backend chosen, whatever the ambient env says."""
    monkeypatch.delenv("WEB_SEARCH_BACKEND", raising=False)
    monkeypatch.delenv("SERPAPI_API_KEY", raising=False)
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)


def _profile(tmp_path: Path, monkeypatch, content: str | None = CONFIG) -> Path:
    monkeypatch.setattr(profile_router, "PROFILES_DIR", tmp_path)
    profile_dir = tmp_path / "demo"
    profile_dir.mkdir()
    path = profile_dir / "search_config.yaml"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    return path


def test_get_returns_defaults_when_profile_has_no_web_search_block(monkeypatch, tmp_path):
    _profile(tmp_path, monkeypatch, "keywords: {}\n")
    monkeypatch.delenv("SERPAPI_API_KEY", raising=False)

    with TestClient(app) as client:
        response = client.get("/api/profile/demo/web-search")

    assert response.status_code == 200
    assert response.json() == {
        "enabled": False,
        "recency": "week",
        "max_results_per_query": 10,
        "max_results_per_run": 50,
        "max_scrapes_per_run": 10,
        "max_listings_per_run": 5,
        "queries": [],
        "unavailable_reason": "Set SERPAPI_API_KEY",
        "search_backend": "SerpApi",
        "scraping_unavailable_reason": "Set FIRECRAWL_API_KEY",
    }


def test_get_reflects_the_profile_config_and_key_presence(monkeypatch, tmp_path):
    _profile(tmp_path, monkeypatch)
    monkeypatch.setenv("SERPAPI_API_KEY", "serp-secret")

    with TestClient(app) as client:
        body = client.get("/api/profile/demo/web-search").json()

    assert body == {
        "enabled": True,
        "recency": "month",
        "max_results_per_query": 5,
        "max_results_per_run": 20,
        "max_scrapes_per_run": 0,
        "max_listings_per_run": 2,
        "queries": ['site:jobs.ashbyhq.com "senior python"'],
        "unavailable_reason": None,
        "search_backend": "SerpApi",
        "scraping_unavailable_reason": "Set FIRECRAWL_API_KEY",
    }
    assert "serp-secret" not in str(body)


def test_put_writes_web_search_block_and_keeps_the_rest_of_the_config(monkeypatch, tmp_path):
    path = _profile(tmp_path, monkeypatch, CONFIG.replace("    queries:", "    custom_key: kept\n    queries:"))

    with TestClient(app) as client:
        response = client.put("/api/profile/demo/web-search", json=SETTINGS)
        reread = client.get("/api/profile/demo/web-search").json()

    assert response.status_code == 200
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert config["keywords"] == {"title_patterns": {"high_confidence": ["engineer"]}}
    assert config["providers"]["adzuna"] == {"daily_budget": 100}
    assert config["providers"]["web_search"] == {**SETTINGS, "custom_key": "kept"}
    derived = {"unavailable_reason", "search_backend", "scraping_unavailable_reason"}
    assert {k: v for k, v in reread.items() if k not in derived} == SETTINGS


def test_put_creates_providers_block_when_missing(monkeypatch, tmp_path):
    path = _profile(tmp_path, monkeypatch, "keywords: {}\n")

    with TestClient(app) as client:
        response = client.put("/api/profile/demo/web-search", json=SETTINGS)

    assert response.status_code == 200
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["providers"]["web_search"] == SETTINGS


def test_put_strips_queries_and_drops_blank_ones(monkeypatch, tmp_path):
    path = _profile(tmp_path, monkeypatch)

    with TestClient(app) as client:
        response = client.put(
            "/api/profile/demo/web-search",
            json={**SETTINGS, "queries": ["  remote python  ", "", "   "]},
        )

    assert response.status_code == 200
    assert response.json()["queries"] == ["remote python"]
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["providers"]["web_search"]["queries"] == ["remote python"]


def test_put_rejects_invalid_settings_without_writing(monkeypatch, tmp_path):
    path = _profile(tmp_path, monkeypatch)
    invalid = [
        {"recency": "year"},
        {"max_results_per_query": 0},
        {"max_results_per_query": 101},
        {"max_results_per_run": 0},
        {"max_scrapes_per_run": -1},
        {"max_listings_per_run": -1},
    ]

    with TestClient(app) as client:
        responses = [client.put("/api/profile/demo/web-search", json={**SETTINGS, **bad}) for bad in invalid]

    assert [r.status_code for r in responses] == [422] * len(invalid)
    assert path.read_text(encoding="utf-8") == CONFIG


def test_put_refuses_to_overwrite_a_config_that_is_not_valid_yaml(monkeypatch, tmp_path):
    path = _profile(tmp_path, monkeypatch, "keywords: [\n")

    with TestClient(app) as client:
        get_response = client.get("/api/profile/demo/web-search")
        put_response = client.put("/api/profile/demo/web-search", json=SETTINGS)

    assert get_response.status_code == 422
    assert put_response.status_code == 422
    assert "search_config.yaml" in put_response.json()["detail"]
    assert path.read_text(encoding="utf-8") == "keywords: [\n"


def test_missing_profile_returns_404(monkeypatch, tmp_path):
    monkeypatch.setattr(profile_router, "PROFILES_DIR", tmp_path)

    with TestClient(app) as client:
        get_response = client.get("/api/profile/missing/web-search")
        put_response = client.put("/api/profile/missing/web-search", json=SETTINGS)

    assert get_response.status_code == 404
    assert put_response.status_code == 404
    assert not (tmp_path / "missing").exists()


def test_put_does_not_create_a_config_when_the_profile_has_none(monkeypatch, tmp_path):
    path = _profile(tmp_path, monkeypatch, content=None)

    with TestClient(app) as client:
        response = client.put("/api/profile/demo/web-search", json=SETTINGS)

    assert response.status_code == 404
    assert not path.exists()


def test_search_backend_follows_web_search_backend_env(monkeypatch, tmp_path):
    _profile(tmp_path, monkeypatch)
    monkeypatch.setenv("WEB_SEARCH_BACKEND", " Firecrawl ")

    with TestClient(app) as client:
        body = client.get("/api/profile/demo/web-search").json()

    assert body["search_backend"] == "Firecrawl"
    assert body["unavailable_reason"] == "Set FIRECRAWL_API_KEY"


def test_unsupported_backend_has_no_name_and_names_the_supported_values(monkeypatch, tmp_path):
    _profile(tmp_path, monkeypatch)
    monkeypatch.setenv("WEB_SEARCH_BACKEND", "bing")

    with TestClient(app) as client:
        body = client.get("/api/profile/demo/web-search").json()

    assert body["search_backend"] is None
    assert body["unavailable_reason"] == "Unsupported WEB_SEARCH_BACKEND 'bing' (serpapi, firecrawl)"


def test_scraping_is_available_when_the_firecrawl_key_is_set(monkeypatch, tmp_path):
    _profile(tmp_path, monkeypatch)
    monkeypatch.setenv("SERPAPI_API_KEY", "serp-secret")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-secret")

    with TestClient(app) as client:
        response = client.get("/api/profile/demo/web-search")

    assert response.json()["scraping_unavailable_reason"] is None
    assert "serp-secret" not in response.text
    assert "fc-secret" not in response.text


def test_put_returns_the_derived_fields_and_ignores_them_in_the_body(monkeypatch, tmp_path):
    path = _profile(tmp_path, monkeypatch)

    with TestClient(app) as client:
        response = client.put(
            "/api/profile/demo/web-search",
            json={**SETTINGS, "search_backend": "Firecrawl", "scraping_unavailable_reason": None},
        )

    assert response.status_code == 200
    assert response.json()["search_backend"] == "SerpApi"
    assert response.json()["scraping_unavailable_reason"] == "Set FIRECRAWL_API_KEY"
    written = yaml.safe_load(path.read_text(encoding="utf-8"))["providers"]["web_search"]
    assert written == SETTINGS
