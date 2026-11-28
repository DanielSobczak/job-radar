import os
import shutil
from pathlib import Path
from fastapi import APIRouter, HTTPException
import yaml
from api.deps import PROFILES_DIR
from api import scheduler
from api.models import ProfileContent, ScheduleResponse, ScheduleSettings, WebSearchSettings, WebSearchSettingsResponse
from src.providers.search_backends import active_backend
from src.providers.web_search import WebSearchProvider, runtime_settings

router = APIRouter()


@router.post("/profile/{name}")
def create_profile(name: str):
    """Create a new profile by copying the example template."""
    example_dir = PROFILES_DIR / "example"
    if not example_dir.exists():
        raise HTTPException(status_code=500, detail="Example profile template not found")

    target_dir = PROFILES_DIR / name
    if target_dir.exists():
        raise HTTPException(status_code=409, detail=f"Profile '{name}' already exists")

    shutil.copytree(example_dir, target_dir)
    return {"ok": True, "name": name}


@router.get("/profiles")
def list_profiles():
    """List all profile directories."""
    if not PROFILES_DIR.exists():
        return []
    return [
        {"name": d.name}
        for d in sorted(PROFILES_DIR.iterdir())
        if d.is_dir() and not d.name.startswith('.')
    ]


@router.get("/profile/{name}/yaml", response_model=ProfileContent)
def get_profile_yaml(name: str):
    path = PROFILES_DIR / name / "search_config.yaml"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Profile '{name}' not found")
    return ProfileContent(content=path.read_text(encoding="utf-8"))


@router.put("/profile/{name}/yaml")
def update_profile_yaml(name: str, body: ProfileContent):
    # Validate YAML before writing
    try:
        yaml.safe_load(body.content)
    except yaml.YAMLError as e:
        raise HTTPException(status_code=422, detail=f"Invalid YAML: {e}")
    
    path = PROFILES_DIR / name / "search_config.yaml"
    if not path.parent.exists():
        raise HTTPException(status_code=404, detail=f"Profile '{name}' not found")
    
    path.write_text(body.content, encoding="utf-8")
    return {"ok": True}


def _load_search_config(name: str) -> tuple[Path, dict]:
    path = PROFILES_DIR / name / "search_config.yaml"
    # Never create a config here: one holding only the Web Search block would have no matching rules.
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Profile '{name}' not found")
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise HTTPException(status_code=422, detail=f"search_config.yaml is not valid YAML; fix it under Matching Rules first: {e}")
    return path, config if isinstance(config, dict) else {}


def _web_search_response(config: dict) -> WebSearchSettingsResponse:
    provider = WebSearchProvider()
    settings = runtime_settings(config)
    backend, _ = active_backend()
    return WebSearchSettingsResponse(
        enabled=provider.selected_by_default(config),
        recency=settings.recency,
        max_results_per_query=settings.per_query,
        max_results_per_run=settings.per_run,
        max_scrapes_per_run=settings.scrapes_per_run,
        max_listings_per_run=settings.listings_per_run,
        queries=settings.queries,
        unavailable_reason=provider.unavailable_reason(),
        search_backend=backend.display_name if backend else None,
        scraping_unavailable_reason=None if os.getenv("FIRECRAWL_API_KEY") else "Set FIRECRAWL_API_KEY",
    )


@router.get("/profile/{name}/web-search", response_model=WebSearchSettingsResponse)
def get_web_search_settings(name: str):
    _, config = _load_search_config(name)
    return _web_search_response(config)


@router.put("/profile/{name}/web-search", response_model=WebSearchSettingsResponse)
def update_web_search_settings(name: str, body: WebSearchSettings):
    """Write the Web Search settings back into search_config.yaml, keeping every other key."""
    path, config = _load_search_config(name)
    providers = config.get("providers") if isinstance(config.get("providers"), dict) else {}
    existing = providers.get("web_search") if isinstance(providers.get("web_search"), dict) else {}
    providers["web_search"] = {**existing, **body.model_dump()}
    config["providers"] = providers
    # Round-tripping through yaml.dump drops the file's comments, as the wizard's rewrite does.
    path.write_text(
        yaml.dump(config, sort_keys=False, default_flow_style=False, allow_unicode=True),
        encoding="utf-8",
    )
    return _web_search_response(config)


def _require_profile_dir(name: str) -> None:
    if not (PROFILES_DIR / name).is_dir():
        raise HTTPException(status_code=404, detail=f"Profile '{name}' not found")


@router.get("/profile/{name}/schedule", response_model=ScheduleResponse)
def get_schedule(name: str):
    _require_profile_dir(name)
    return scheduler.read_schedule(name)


@router.put("/profile/{name}/schedule", response_model=ScheduleResponse)
def update_schedule(name: str, body: ScheduleSettings):
    """Save the weekly Schedule in the Profile's database (not in search_config.yaml)."""
    _require_profile_dir(name)
    return scheduler.write_schedule(name, body.model_dump())


@router.get("/profile/{name}/doc", response_model=ProfileContent)
def get_profile_doc(name: str):
    path = PROFILES_DIR / name / "profile_doc.md"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Profile doc '{name}' not found")
    return ProfileContent(content=path.read_text(encoding="utf-8"))


@router.put("/profile/{name}/doc")
def update_profile_doc(name: str, body: ProfileContent):
    path = PROFILES_DIR / name / "profile_doc.md"
    if not path.parent.exists():
        raise HTTPException(status_code=404, detail=f"Profile '{name}' not found")
    path.write_text(body.content, encoding="utf-8")
    return {"ok": True}


@router.get("/profile/{name}/scoring-philosophy", response_model=ProfileContent)
def get_scoring_philosophy(name: str):
    path = PROFILES_DIR / name / "scoring_philosophy.md"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Scoring philosophy for profile '{name}' not found")
    return ProfileContent(content=path.read_text(encoding="utf-8"))


@router.put("/profile/{name}/scoring-philosophy")
def update_scoring_philosophy(name: str, body: ProfileContent):
    profile_path = PROFILES_DIR / name
    if not profile_path.exists():
        raise HTTPException(status_code=404, detail=f"Profile '{name}' not found")
    if not body.content.strip():
        raise HTTPException(status_code=422, detail="Scoring philosophy cannot be empty")
    path = profile_path / "scoring_philosophy.md"
    path.write_text(body.content, encoding="utf-8")
    return {"ok": True}
