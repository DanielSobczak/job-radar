"""JobProvider protocol and registry.

To add a new provider:
  1. Implement a class with a `name` attribute and an async `fetch_jobs()` method.
  2. Optionally set `display_name`, `description`, and `shows_aggregator_badge`.
     Optionally define `unavailable_reason()` (e.g. a missing API key) and
     `selected_by_default(config)` (pipeline dialog pre-selection).
  3. Call register(YourProvider()) at the bottom of this file.

The provider will automatically appear in the web UI pipeline trigger dialog.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Protocol, runtime_checkable

from src.models import RawJob
from src.providers.utils import parse_salary_string, slugify, strip_html
from src.providers.aggregator import AggregatorProvider
from src.providers.local_ats import LocalATSProvider


@dataclass
class ProviderContext:
    """Everything a provider may need. Use only what's relevant to your provider."""
    companies: dict[str, list[dict[str, Any]]]  # from companies.yaml
    profile_dir: Path                            # profiles/<name>/
    config: dict[str, Any]                       # from profile.yaml
    # (ats_platform, job_id, company_slug or None for any company) -> whether the store already
    # holds that posting, so a provider can skip paid or capped fetches. None when there's no store.
    is_known_job: Optional[Callable[[str, str, Optional[str]], bool]] = None


@dataclass
class ProviderInfo:
    """Metadata for a provider — used by the web UI to render pipeline options."""
    name: str               # machine name; used as --source value
    display_name: str       # shown as card title in the UI
    description: str        # shown as card subtitle in the UI
    shows_aggregator_badge: bool = False  # whether to show aggregator freshness badge
    unavailable_reason: Optional[str] = None  # set when the provider can't run, e.g. "Set FIRECRAWL_API_KEY"
    selected_by_default: bool = True          # pre-selected in the pipeline dialog


ProgressCallback = Optional[Callable[[int, int], None]]


@runtime_checkable
class JobProvider(Protocol):
    """Interface all job providers must satisfy.

    Fetches raw jobs from one source. Does NOT filter, score, or hydrate descriptions.
    Return [] on any error — never raise.

    Standardization:
      - Use `src.providers.slugify(company_name)` for `company_slug`.
      - Use `src.providers.parse_salary_string(raw_string)` to populate numeric salary fields.
    """

    #: Machine name; used as --source value and registry key.
    name: str
    #: Human-readable title shown in UI cards.
    display_name: str
    #: Short description shown in UI cards.
    description: str
    #: Whether the UI should show an aggregator freshness badge on this card.
    shows_aggregator_badge: bool

    async def fetch_jobs(
        self,
        ctx: ProviderContext,
        progress_callback: ProgressCallback = None,
    ) -> list[RawJob]:
        """Fetch and return all available jobs. Never raise — return [] on failure."""
        ...




# ── Registry ─────────────────────────────────────────────────────────

#: Map of source-name → provider instance.
#: Providers appear in the web UI in insertion order.
PROVIDER_REGISTRY: dict[str, JobProvider] = {}


def register(provider: JobProvider) -> None:
    """Register a provider instance by its name."""
    PROVIDER_REGISTRY[provider.name] = provider


def _info(provider: JobProvider, config: dict[str, Any]) -> ProviderInfo:
    unavailable = getattr(provider, "unavailable_reason", None)
    reason = unavailable() if callable(unavailable) else None
    default = getattr(provider, "selected_by_default", None)
    selected = default(config) if callable(default) else True
    return ProviderInfo(
        name=provider.name,
        display_name=provider.display_name,
        description=provider.description,
        shows_aggregator_badge=provider.shows_aggregator_badge,
        unavailable_reason=reason,
        selected_by_default=reason is None and selected,
    )


def get_all_info(config: Optional[dict[str, Any]] = None) -> list[ProviderInfo]:
    """Return UI metadata for all registered providers, in registration order.

    `config` is the profile's search_config.yaml, used for default selection.
    """
    return [_info(p, config or {}) for p in PROVIDER_REGISTRY.values()]


register(AggregatorProvider())
register(LocalATSProvider())

# ── New providers ──
from src.providers.remotive import RemotiveProvider
from src.providers.remoteok import RemoteOKProvider
from src.providers.hackernews import HackerNewsProvider
from src.providers.arbeitnow import ArbeitnowProvider
from src.providers.weworkremotely import WeWorkRemotelyProvider
from src.providers.adzuna import AdzunaProvider
from src.providers.himalayas import HimalayasProvider
from src.providers.jobicy import JobicyProvider
from src.providers.web_search import WebSearchProvider

register(RemotiveProvider())
register(RemoteOKProvider())
register(HackerNewsProvider())
register(ArbeitnowProvider())
register(WeWorkRemotelyProvider())
register(AdzunaProvider())
register(HimalayasProvider())
register(JobicyProvider())
register(WebSearchProvider())
