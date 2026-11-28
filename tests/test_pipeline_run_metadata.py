import asyncio
import json
import sys
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from src.models import RawJob, ScoredJob
from src.store import Store
import src.main as main_module


class _StubProvider:
    name = "stub"
    display_name = "Stub"
    description = "Stub provider for tests"
    shows_aggregator_badge = False

    def __init__(self, jobs):
        self._jobs = jobs

    async def fetch_jobs(self, ctx, progress_callback=None):
        if progress_callback is not None:
            progress_callback(len(self._jobs), len(self._jobs))
        return list(self._jobs)


def test_store_stats_include_last_pipeline_run_at_metadata():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "jobs.db"
        store = Store(str(db_path))
        last_run = "2026-04-10T08:15:00"

        store.set_metadata("last_pipeline_run_at", last_run)
        stats = store.get_stats()

        assert stats["last_pipeline_run_at"] == last_run


def test_run_persists_last_pipeline_run_at_on_dry_run(monkeypatch, tmp_path):
    _prepare_workspace(tmp_path, monkeypatch)
    jobs = [_make_raw_job()]

    monkeypatch.setitem(main_module.PROVIDER_REGISTRY, "stub", _StubProvider(jobs))
    monkeypatch.setattr(main_module, "load_config", lambda profile_dir: {"keywords": {"title_patterns": ["Engineer"]}})
    monkeypatch.setattr(main_module, "load_companies", lambda profile_dir: {})
    monkeypatch.setattr(main_module, "load_profile_doc", lambda profile_dir: "Profile doc")
    monkeypatch.setattr(main_module, "print_scan_summary", lambda *args, **kwargs: None)
    monkeypatch.setattr(main_module, "print_candidates", lambda *args, **kwargs: None)
    monkeypatch.setattr(sys, "argv", ["main.py", "--profile", "default", "--source", "stub", "--dry-run"])

    asyncio.run(main_module.run())

    last_run = Store("data/default.db").get_metadata("last_pipeline_run_at")
    assert last_run is not None


def test_run_persists_last_pipeline_run_at_after_scoring(monkeypatch, tmp_path):
    _prepare_workspace(tmp_path, monkeypatch)
    jobs = [_make_raw_job()]

    async def fake_score_jobs(candidates, *args, **kwargs):
        candidate = candidates[0]
        return [
            ScoredJob(
                db_id=candidate.db_id,
                ats_platform=candidate.ats_platform,
                company_slug=candidate.company_slug,
                company_name=candidate.company_name,
                job_id=candidate.job_id,
                title=candidate.title,
                location=candidate.location,
                url=candidate.url,
                description=candidate.description,
                posted_at=candidate.posted_at,
                first_seen_at=candidate.first_seen_at,
                company_metadata=candidate.company_metadata,
                location_metadata=candidate.location_metadata,
                match_tier=candidate.match_tier,
                salary=candidate.salary,
                salary_min=candidate.salary_min,
                salary_max=candidate.salary_max,
                salary_currency=candidate.salary_currency,
                fit_score=91,
                reasoning="Strong fit",
                breakdown={"tech_stack_match": 5},
                key_matches=["Python"],
                red_flags=[],
                fit_category="strong",
                apply_priority="high",
                skip_reason="none",
                scored_at="2026-04-10T08:15:00",
                status="new",
            )
        ]

    monkeypatch.setitem(main_module.PROVIDER_REGISTRY, "stub", _StubProvider(jobs))
    monkeypatch.setattr(main_module, "load_config", lambda profile_dir: {"keywords": {"title_patterns": ["Engineer"]}, "output": {"markdown_report": False}})
    monkeypatch.setattr(main_module, "load_companies", lambda profile_dir: {})
    monkeypatch.setattr(main_module, "load_profile_doc", lambda profile_dir: "Profile doc")
    monkeypatch.setattr(main_module, "score_jobs", fake_score_jobs)
    monkeypatch.setattr(main_module, "print_scan_summary", lambda *args, **kwargs: None)
    monkeypatch.setattr(main_module, "print_results", lambda *args, **kwargs: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(sys, "argv", ["main.py", "--profile", "default", "--source", "stub"])

    asyncio.run(main_module.run())

    last_run = Store("data/default.db").get_metadata("last_pipeline_run_at")
    assert last_run is not None


def test_run_lets_job_providers_ask_which_postings_are_already_stored(monkeypatch, tmp_path):
    _prepare_workspace(tmp_path, monkeypatch)
    stored = _make_raw_job()
    Store("data/default.db").upsert_jobs([stored])
    answers = []

    class _AskingProvider(_StubProvider):
        async def fetch_jobs(self, ctx, progress_callback=None):
            answers.append(ctx.is_known_job(stored.ats_platform, stored.job_id, stored.company_slug))
            answers.append(ctx.is_known_job(stored.ats_platform, "job-2", stored.company_slug))
            return []

    monkeypatch.setitem(main_module.PROVIDER_REGISTRY, "stub", _AskingProvider([]))
    monkeypatch.setattr(main_module, "load_config", lambda profile_dir: {"keywords": {"title_patterns": ["Engineer"]}})
    monkeypatch.setattr(main_module, "load_companies", lambda profile_dir: {})
    monkeypatch.setattr(main_module, "load_profile_doc", lambda profile_dir: "Profile doc")
    monkeypatch.setattr(main_module, "print_scan_summary", lambda *args, **kwargs: None)
    monkeypatch.setattr(main_module, "print_candidates", lambda *args, **kwargs: None)
    monkeypatch.setattr(sys, "argv", ["main.py", "--profile", "default", "--source", "stub", "--dry-run"])

    asyncio.run(main_module.run())

    assert answers == [True, False]


def test_run_rolls_collection_run_metadata_forward_on_collection_dry_run(monkeypatch, tmp_path):
    _prepare_workspace(tmp_path, monkeypatch)
    jobs = [_make_raw_job()]
    previous_collection_run = "2026-04-10T08:15:00"

    store = Store("data/default.db")
    store.set_metadata("last_collection_run_at", previous_collection_run)

    monkeypatch.setitem(main_module.PROVIDER_REGISTRY, "stub", _StubProvider(jobs))
    monkeypatch.setattr(main_module, "load_config", lambda profile_dir: {"keywords": {"title_patterns": ["Engineer"]}})
    monkeypatch.setattr(main_module, "load_companies", lambda profile_dir: {})
    monkeypatch.setattr(main_module, "load_profile_doc", lambda profile_dir: "Profile doc")
    monkeypatch.setattr(main_module, "print_scan_summary", lambda *args, **kwargs: None)
    monkeypatch.setattr(main_module, "print_candidates", lambda *args, **kwargs: None)
    monkeypatch.setattr(sys, "argv", ["main.py", "--profile", "default", "--source", "stub", "--dry-run"])

    asyncio.run(main_module.run())

    refreshed_store = Store("data/default.db")
    assert refreshed_store.get_metadata("previous_collection_run_at") == previous_collection_run
    assert refreshed_store.get_metadata("last_collection_run_at") not in (None, previous_collection_run)


@pytest.mark.parametrize("complete", [False, True])
def test_complete_snapshot_archives_stale_aggregator_and_old_unattributed_jobs(monkeypatch, tmp_path, capsys, complete):
    _prepare_workspace(tmp_path, monkeypatch)
    store = Store("data/default.db")
    previous_sync = (datetime.utcnow() - timedelta(days=2)).isoformat()
    store.set_metadata("last_collection_run_at", previous_sync)
    store.set_metadata("aggregator_version", previous_sync)
    template = _make_raw_job()
    store.upsert_jobs([
        replace(template, job_id="aggregator-only", collection_provider="aggregator"),
        replace(template, job_id="local-only", collection_provider="local"),
        replace(template, job_id="both", collection_provider="aggregator"),
        replace(template, job_id="both", collection_provider="local"),
        replace(template, job_id="legacy-recent"),
        replace(template, job_id="legacy-stale"),
        replace(template, job_id="legacy-tracked"),
        template,
    ])
    tracked = next(job for job in store.get_unscored() if job.job_id == "legacy-tracked")
    store.update_application_status(tracked.db_id, "applied")
    with store._connect() as conn:
        conn.execute("UPDATE jobs SET last_seen_at = ?", ((datetime.utcnow() - timedelta(days=40)).isoformat(),))
        conn.execute(
            "UPDATE jobs SET last_seen_at = ? WHERE job_id IN (?, 'legacy-stale', 'legacy-tracked', 'local-only', 'both')",
            ((datetime.utcnow() - timedelta(days=150)).isoformat(), template.job_id),
        )

    provider = _StubProvider([template])
    provider.last_updated = datetime.utcnow().isoformat() if complete else "unknown"
    monkeypatch.setitem(main_module.PROVIDER_REGISTRY, "aggregator", provider)
    monkeypatch.setattr(main_module, "load_config", lambda _: {"keywords": {"title_patterns": ["Engineer"]}})
    monkeypatch.setattr(main_module, "load_companies", lambda _: {})
    monkeypatch.setattr(main_module, "load_profile_doc", lambda _: "Profile doc")
    monkeypatch.setattr(main_module, "should_hydrate_description", lambda _: False)
    monkeypatch.setattr(sys, "argv", ["main.py", "--source", "aggregator", "--dry-run", "--json-progress"])

    asyncio.run(main_module.run())

    archived = {job.job_id for job in store.get_archived(days=180)}
    assert archived == ({"aggregator-only", "legacy-stale"} if complete else set())
    done = json.loads(capsys.readouterr().out.splitlines()[-1])["progress"]
    assert done["name"] == "Done"
    assert done["stats"]["aggregator_sync"] == ("complete" if complete else "incomplete")
    if complete:
        assert store.get_metadata("aggregator_version") == provider.last_updated
        assert store.get_metadata("previous_collection_run_at") == previous_sync
        assert store.get_metadata("last_collection_run_at") != previous_sync
    else:
        assert "Aggregator refresh incomplete" in done["detail"]
        assert store.get_metadata("aggregator_version") == previous_sync
        assert store.get_metadata("last_collection_run_at") == previous_sync
        assert store.get_metadata("previous_collection_run_at") is None


def _prepare_workspace(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "profiles" / "default").mkdir(parents=True)
    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path)


def _make_raw_job() -> RawJob:
    return RawJob(
        ats_platform="greenhouse",
        company_slug="acme",
        company_name="Acme",
        job_id="job-1",
        title="Platform Engineer",
        location="Remote",
        url="https://example.com/jobs/1",
        description="Python platform engineering role with backend systems work.",
        posted_at="2026-04-10T08:00:00",
        fetched_at="2026-04-10T08:05:00",
    )


def _scoring_response(score: int) -> str:
    return (
        f'{{"fit_score": {score}, "reasoning": "ok", "breakdown": {{"tech_stack_match": {score}, '
        f'"seniority_match": {score}, "remote_location_fit": {score}, "growth_potential": {score}}}, '
        '"key_matches": [], "red_flags": [], "apply_priority": "medium", "skip_reason": "none", '
        '"missing_skills": [], "salary_info": {}, "is_sparse": false}'
    )


def _run_scored_pipeline(monkeypatch, tmp_path, capsys, jobs, scores):
    from src.llm import set_adapter_override
    from tests.fake_llm import FakeLLMAdapter

    _prepare_workspace(tmp_path, monkeypatch)
    monkeypatch.setitem(main_module.PROVIDER_REGISTRY, "stub", _StubProvider(jobs))
    config = {"keywords": {"title_patterns": ["Engineer"]}, "scoring": {"batch_size": 1, "min_request_interval_seconds": 0}}
    monkeypatch.setattr(main_module, "load_config", lambda _: config)
    monkeypatch.setattr(main_module, "load_companies", lambda _: {})
    monkeypatch.setattr(main_module, "load_profile_doc", lambda _: "Profile doc")
    monkeypatch.setattr(main_module, "should_hydrate_description", lambda _: False)
    monkeypatch.setattr(main_module, "check_scoring_config", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["main.py", "--profile", "default", "--source", "stub", "--json-progress"])
    set_adapter_override(FakeLLMAdapter([_scoring_response(s) for s in scores]))
    try:
        asyncio.run(main_module.run())
    finally:
        set_adapter_override(None)
    done = json.loads(capsys.readouterr().out.splitlines()[-1])["progress"]
    assert done["name"] == "Done"
    return done["stats"]


def test_final_stats_count_only_scored_postings_at_or_above_the_minimum_score(monkeypatch, tmp_path, capsys):
    template = _make_raw_job()
    # Distinct roles: identical copies would be collapsed as Duplicate Postings.
    jobs = [
        replace(template, job_id="a", title="Platform Engineer", description="Python platform engineering with backend systems."),
        replace(template, job_id="b", title="Data Engineer", description="Spark pipelines, warehouses and analytics tooling."),
    ]

    stats = _run_scored_pipeline(monkeypatch, tmp_path, capsys, jobs, scores=[80, 30])

    assert stats["scored"] == 2
    assert stats["good_matches"] == 1


def test_final_stats_have_zero_good_matches_when_there_are_no_candidates(monkeypatch, tmp_path, capsys):
    stats = _run_scored_pipeline(monkeypatch, tmp_path, capsys, [], scores=[])

    assert stats["scored"] == 0
    assert stats["good_matches"] == 0


def test_dry_run_final_stats_have_no_good_matches(monkeypatch, tmp_path, capsys):
    _prepare_workspace(tmp_path, monkeypatch)
    monkeypatch.setitem(main_module.PROVIDER_REGISTRY, "stub", _StubProvider([_make_raw_job()]))
    monkeypatch.setattr(main_module, "load_config", lambda _: {"keywords": {"title_patterns": ["Engineer"]}})
    monkeypatch.setattr(main_module, "load_companies", lambda _: {})
    monkeypatch.setattr(main_module, "load_profile_doc", lambda _: "Profile doc")
    monkeypatch.setattr(main_module, "should_hydrate_description", lambda _: False)
    monkeypatch.setattr(sys, "argv", ["main.py", "--source", "stub", "--dry-run", "--json-progress"])

    asyncio.run(main_module.run())

    done = json.loads(capsys.readouterr().out.splitlines()[-1])["progress"]
    assert "good_matches" not in done["stats"]
