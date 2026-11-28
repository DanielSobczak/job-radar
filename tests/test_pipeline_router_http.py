import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.routers import pipeline as pipeline_router


class _FakeStore:
    def __init__(self, metadata: dict[str, str]) -> None:
        self._metadata = metadata

    def get_metadata(self, key: str, default: str | None = None) -> str | None:
        return self._metadata.get(key, default)


def test_pipeline_endpoints_use_mocked_background_state(monkeypatch):
    calls: list[dict] = []

    async def fake_launch_pipeline(**kwargs):
        calls.append(kwargs)
        return "run-123"

    async def fake_cancel_pipeline(_run_id: str):
        return True

    async def fake_get_aggregator_metadata():
        return {
            "last_updated": "2026-04-10T08:00:00Z",
            "total_jobs": 5000,
        }

    monkeypatch.setattr(
        pipeline_router.bg,
        "get_active",
        lambda profile: "run-123" if calls else None,
    )
    monkeypatch.setattr(pipeline_router.bg, "launch_pipeline", fake_launch_pipeline)
    monkeypatch.setattr(pipeline_router.bg, "get_status", lambda run_id: {
        "status": "running",
        "step": 2,
        "step_name": "Hydrate",
        "detail": "Fetching descriptions",
        "duration": 4.2,
        "stats": {"new_jobs": 3},
        "skipped_steps": [1],
        "error": None,
    } if run_id == "run-123" else None)
    monkeypatch.setattr(pipeline_router.bg, "cancel_pipeline", fake_cancel_pipeline)
    monkeypatch.setattr(pipeline_router, "get_aggregator_metadata", fake_get_aggregator_metadata)
    monkeypatch.setattr(
        pipeline_router,
        "get_store",
        lambda profile="default": _FakeStore({"aggregator_version": "2026-04-10T08:00:00Z"}),
    )

    with TestClient(app) as client:
        run_response = client.post(
            "/api/pipeline/run",
            json={"profile": "default", "sources": ["local"], "dry_run": True},
        )
        status_response = client.get("/api/pipeline/status/run-123")
        active_response = client.get("/api/pipeline/active")
        cancel_response = client.post("/api/pipeline/cancel/run-123")
        aggregator_response = client.get("/api/pipeline/aggregator/status")

        assert run_response.status_code == 200
        assert run_response.json() == {"run_id": "run-123"}
        assert calls == [{"profile": "default", "sources": ["local"], "dry_run": True}]

        assert status_response.status_code == 200
        assert status_response.json()["status"] == "running"
        assert status_response.json()["step_name"] == "Hydrate"

        assert active_response.status_code == 200
        assert active_response.json() == {"running": True, "run_id": "run-123"}

        assert cancel_response.status_code == 200
        assert cancel_response.json() == {"status": "cancelling"}

        assert aggregator_response.status_code == 200
        assert aggregator_response.json()["is_up_to_date"] is True
        assert aggregator_response.json()["total_jobs"] == 5000


def test_pipeline_run_conflict_and_missing_status(fake_ai, monkeypatch):
    monkeypatch.setattr(pipeline_router.bg, "get_active", lambda profile: "run-busy")
    monkeypatch.setattr(pipeline_router.bg, "get_status", lambda run_id: {
        "status": "running",
        "step": 1,
        "step_name": "Collect",
        "detail": None,
        "duration": 1.0,
        "stats": None,
        "skipped_steps": [],
        "error": None,
    } if run_id == "run-busy" else None)

    with TestClient(app) as client:
        conflict_response = client.post("/api/pipeline/run", json={"profile": "default"})
        not_found_response = client.get("/api/pipeline/status/unknown-run")

        assert conflict_response.status_code == 409
        assert "already running" in conflict_response.json()["detail"]
        assert not_found_response.status_code == 200
        assert not_found_response.json()["status"] == "not_found"


@pytest.fixture(autouse=True)
def _default_search_backend(monkeypatch):
    monkeypatch.delenv("WEB_SEARCH_BACKEND", raising=False)


def _providers_by_name(client, profile: str = "default") -> dict[str, dict]:
    response = client.get("/api/pipeline/providers", params={"profile": profile})
    assert response.status_code == 200
    return {p["name"]: p for p in response.json()}


def _write_profile(base_dir, name: str, config_yaml: str) -> None:
    profile_dir = base_dir / name
    profile_dir.mkdir(parents=True)
    (profile_dir / "search_config.yaml").write_text(config_yaml, encoding="utf-8")


def test_providers_report_web_search_unavailable_without_serpapi_key(monkeypatch, tmp_path):
    monkeypatch.delenv("SERPAPI_API_KEY", raising=False)
    monkeypatch.setattr("api.deps.PROFILES_DIR", tmp_path)
    _write_profile(tmp_path, "default", "providers:\n  web_search:\n    enabled: true\n")

    with TestClient(app) as client:
        providers = _providers_by_name(client)

    web_search = providers["web_search"]
    assert web_search["unavailable_reason"] == "Set SERPAPI_API_KEY"
    assert web_search["selected_by_default"] is False
    assert providers["local"]["unavailable_reason"] is None


def test_providers_report_web_search_available_with_serpapi_key(monkeypatch, tmp_path):
    monkeypatch.setenv("SERPAPI_API_KEY", "serp-secret-key")
    monkeypatch.setattr("api.deps.PROFILES_DIR", tmp_path)
    _write_profile(tmp_path, "default", "keywords: {}\n")

    with TestClient(app) as client:
        response = client.get("/api/pipeline/providers")
        providers = _providers_by_name(client)

    assert "serp-secret-key" not in response.text
    assert providers["web_search"]["unavailable_reason"] is None


def test_web_search_is_selected_by_default_only_when_profile_opts_in(monkeypatch, tmp_path):
    monkeypatch.setenv("SERPAPI_API_KEY", "serp-secret-key")
    monkeypatch.setattr("api.deps.PROFILES_DIR", tmp_path)
    _write_profile(tmp_path, "opted_in", "providers:\n  web_search:\n    enabled: true\n")
    _write_profile(tmp_path, "opted_out", "providers:\n  web_search:\n    queries: ['python']\n")

    with TestClient(app) as client:
        opted_in = _providers_by_name(client, "opted_in")
        opted_out = _providers_by_name(client, "opted_out")
        missing = _providers_by_name(client, "no_such_profile")

    assert opted_in["web_search"]["selected_by_default"] is True
    assert opted_out["web_search"]["selected_by_default"] is False
    assert missing["web_search"]["selected_by_default"] is False
    for providers in (opted_in, opted_out, missing):
        others = [p for name, p in providers.items() if name != "web_search"]
        assert others and all(p["selected_by_default"] for p in others)
        assert all(p["unavailable_reason"] is None for p in others)


def test_providers_describe_and_gate_web_search_per_search_backend(monkeypatch, tmp_path):
    monkeypatch.setattr("api.deps.PROFILES_DIR", tmp_path)
    _write_profile(tmp_path, "default", "keywords: {}\n")
    monkeypatch.delenv("SERPAPI_API_KEY", raising=False)
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)

    with TestClient(app) as client:
        serpapi = _providers_by_name(client)["web_search"]
        monkeypatch.setenv("WEB_SEARCH_BACKEND", "firecrawl")
        firecrawl = _providers_by_name(client)["web_search"]
        monkeypatch.setenv("WEB_SEARCH_BACKEND", "bing")
        unsupported = _providers_by_name(client)["web_search"]

    assert "through SerpApi" in serpapi["description"]
    assert serpapi["unavailable_reason"] == "Set SERPAPI_API_KEY"
    assert "through Firecrawl" in firecrawl["description"]
    assert firecrawl["unavailable_reason"] == "Set FIRECRAWL_API_KEY"
    assert "SerpApi" not in unsupported["description"] and "Firecrawl" not in unsupported["description"]
    assert unsupported["unavailable_reason"] == "Unsupported WEB_SEARCH_BACKEND 'bing' (serpapi, firecrawl)"
