"""Duplicate Postings stay out of rescore selection and score-based stats."""
import pytest

from api.routers import stats as stats_router
from src.models import RawJob
from src.store import Store


def _raw(job_id: str, title: str) -> RawJob:
    return RawJob(
        ats_platform="ashby",
        company_slug="acme",
        company_name="Acme",
        job_id=job_id,
        title=title,
        location="Berlin, Germany",
        url=f"https://example.com/{job_id}",
        description="Identical description for the role.",
        posted_at="2026-04-08T00:00:00Z",
        fetched_at="2026-04-08T00:00:00Z",
        salary="$100k - $120k",
    )


def _score(store: Store, db_id: int) -> None:
    store.update_score(
        db_id=db_id,
        fit_score=80,
        reasoning="Good",
        breakdown={"tech_stack_match": 4, "remote_location_fit": 40},
        key_matches=["Python"],
        missing_skills=["Rust"],
    )


@pytest.fixture
def scored_pair(store: Store):
    """A scored Primary and a second scored posting of the role, not yet marked as a Duplicate Posting."""
    store.upsert_jobs([_raw("primary", "Engineer"), _raw("duplicate", "Engineer - Paris")])
    ids = {c.job_id: c.db_id for c in store.get_unscored()}
    for db_id in ids.values():
        _score(store, db_id)
    return ids


def _mark(store: Store, ids: dict[str, int]) -> None:
    assert store.mark_duplicate_postings(ids["primary"], [ids["duplicate"]]) == 1


SCOPES = ["all", "failed_recent", "unscored_new", "recent_scored"]


@pytest.mark.parametrize("scope", ["all", "recent_scored"])
def test_rescore_selection_skips_duplicate_postings(store, scored_pair, scope):
    assert {j.job_id for j in store.get_jobs_for_rescore(scope=scope)} == {"primary", "duplicate"}
    _mark(store, scored_pair)
    assert {j.job_id for j in store.get_jobs_for_rescore(scope=scope)} == {"primary"}


def test_rescore_selection_skips_duplicate_postings_in_every_scope(store):
    store.upsert_jobs([_raw("primary", "Engineer"), _raw("duplicate", "Engineer - Paris")])
    ids = {c.job_id: c.db_id for c in store.get_unscored()}
    # A Duplicate Posting that looks eligible under every scope: unscored/new, and a failed score.
    with store._connect() as conn:
        conn.execute(
            "UPDATE jobs SET duplicate_of = ?, fit_score = 0, score_reasoning = 'API_ERROR: x' WHERE id = ?",
            (ids["primary"], ids["duplicate"]),
        )
    for scope in SCOPES:
        selected = {j.job_id for j in store.get_jobs_for_rescore(scope=scope)}
        assert "duplicate" not in selected, scope
    assert {j.job_id for j in store.get_jobs_for_rescore(scope="unscored_new")} == {"primary"}


def test_rescore_preview_count_skips_duplicate_postings(store, scored_pair):
    _mark(store, scored_pair)
    preview = store.get_rescore_preview(scope="all")
    assert preview["count"] == 1
    assert [s["id"] for s in preview["sample_jobs"]] == [scored_pair["primary"]]


def test_trends_exclude_duplicate_postings_from_scored_stats_but_not_collection(store, scored_pair):
    before = store.get_trends(days=30)
    assert before["top_skills"] == [{"skill": "Python", "count": 2}]

    _mark(store, scored_pair)
    after = store.get_trends(days=30)

    assert after["top_skills"] == [{"skill": "Python", "count": 1}]
    assert sum(d["scored"] for d in after["daily_counts"]) == 1
    assert sum(d["new_jobs"] for d in after["daily_counts"]) == 2
    assert after["pipeline_funnel"]["collected"] == 2
    assert [p["avg_score"] for p in after["score_trend"]] == [80.0]


def test_market_intelligence_excludes_duplicate_postings(store, scored_pair):
    before = store.get_market_intelligence(days=30)
    assert before["total_scored"] == 2
    assert before["missing_skills"] == [{"skill": "Rust", "count": 2}]

    _mark(store, scored_pair)
    after = store.get_market_intelligence(days=30)

    assert after["total_scored"] == 1
    assert after["missing_skills"] == [{"skill": "Rust", "count": 1}]
    assert after["country_distribution"] == [{"country": "Germany", "count": 1}]
    assert sum(s["count"] for s in after["salary_distribution"]) == 1
    assert sum(after["skip_reason_distribution"].values()) == 1


def test_dashboard_stats_exclude_duplicate_postings_from_score_aggregates(store, scored_pair):
    before = store.get_stats()
    assert before["score_distribution"]["80-89"] == 2
    assert sum(before["apply_priority_counts"].values()) == 2
    assert before["high_priority_today"] == 2

    _mark(store, scored_pair)
    after = store.get_stats()

    assert after["score_distribution"]["80-89"] == 1
    assert sum(after["apply_priority_counts"].values()) == 1
    assert after["high_priority_today"] == 1
    assert after["total_jobs"] == 2


@pytest.mark.api
def test_stats_caches_refresh_after_duplicate_postings_are_marked(bind_store, scored_pair):
    store = bind_store(stats_router)

    assert stats_router.get_trends(profile="default", days=30).top_skills[0].count == 2
    assert stats_router.get_market_intelligence(profile="default", days=30).total_scored == 2

    _mark(store, scored_pair)

    assert stats_router.get_trends(profile="default", days=30).top_skills[0].count == 1
    assert stats_router.get_market_intelligence(profile="default", days=30).total_scored == 1


@pytest.mark.api
def test_dismissal_stats_endpoint_lists_duplicate_posting_reason(client, bind_store, scored_pair):
    store = bind_store(stats_router)
    _mark(store, scored_pair)

    body = client.get("/api/stats/dismissed").json()

    assert body["reasons"]["Duplicate Posting"] == 1


@pytest.mark.api
def test_dismissal_stats_endpoint_lists_ignored_company_reason(client, bind_store, scored_pair):
    store = bind_store(stats_router)
    assert store.apply_ignored_companies(frozenset({"acme"})) == {"dismissed": 2, "restored": 0}

    body = client.get("/api/stats/dismissed").json()

    assert body["reasons"]["Ignored Company"] == 2
