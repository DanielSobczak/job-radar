from pathlib import Path

import yaml

from src.providers.web_search import WebSearchProvider, runtime_settings

EXAMPLE_CONFIG = Path(__file__).resolve().parent.parent / "profiles" / "example" / "search_config.yaml"


def _load_example_config() -> dict:
    return yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))


def test_example_config_ships_web_search_disabled():
    config = _load_example_config()

    assert config["providers"]["web_search"]["enabled"] is False
    assert WebSearchProvider().selected_by_default(config) is False


def test_example_config_web_search_block_has_ats_and_open_queries():
    config = _load_example_config()

    settings = runtime_settings(config)

    assert any(q.startswith("site:") for q in settings.queries)
    assert any("site:" not in q for q in settings.queries)
    assert settings.recency == "week"
    assert settings.per_query == 10
    assert settings.per_run == 50
    assert settings.scrapes_per_run == 10
    assert settings.listings_per_run == 5


def test_example_config_documents_company_exclusions_commented_out():
    text = EXAMPLE_CONFIG.read_text(encoding="utf-8")
    assert "# company_exclusions:" in text
    assert "company_exclusions" not in yaml.safe_load(text)["keywords"]
