import pytest

from api.routers import jobs as jobs_router


pytestmark = pytest.mark.api


def _seed_primary_with_duplicates(store, raw_job_factory):
    """A scored Primary plus two Duplicate Postings (one with a title suffix, one without)."""
    base = {"company_slug": "speechify", "company_name": "Speechify", "description": "Lead Android."}
    store.upsert_jobs(
        [
            raw_job_factory(
                job_id="p", title="Team Lead - Wroclaw, Poland", location="Remote",
                url="https://example.com/p", **base,
            ),
            raw_job_factory(
                job_id="d1", title="Team Lead - Anaheim, CA", location="Remote",
                url="https://example.com/d1", **base,
            ),
            raw_job_factory(
                job_id="d2", title="Team Lead", location="Berlin",
                url="https://example.com/d2", **base,
            ),
        ]
    )
    ids = {c.job_id: c.db_id for c in store.get_unscored()}
    store.update_score(
        db_id=ids["p"], fit_score=80, reasoning="ok",
        breakdown={"tech_stack_match": 80}, fit_category="core_fit", apply_priority="medium",
    )
    assert store.mark_duplicate_postings(ids["p"], [ids["d1"], ids["d2"]]) == 2
    return ids


def test_board_list_returns_primary_with_count_and_without_duplicates(store, raw_job_factory, bind_store, client):
    ids = _seed_primary_with_duplicates(store, raw_job_factory)
    bind_store(jobs_router)

    board = client.get("/api/jobs", params={"status": "new,scored"}).json()

    assert [job["id"] for job in board["jobs"]] == [ids["p"]]
    assert board["jobs"][0]["duplicate_count"] == 2
    assert board["jobs"][0]["primary_posting_id"] is None

    dismissed = client.get("/api/jobs", params={"status": "dismissed"}).json()
    by_id = {job["id"]: job for job in dismissed["jobs"]}
    assert set(by_id) == {ids["d1"], ids["d2"]}
    assert by_id[ids["d1"]]["duplicate_count"] == 0
    assert by_id[ids["d1"]]["primary_posting_id"] == ids["p"]


def test_primary_detail_lists_duplicates_with_location_labels(store, raw_job_factory, bind_store, client):
    ids = _seed_primary_with_duplicates(store, raw_job_factory)
    bind_store(jobs_router)

    detail = client.get(f"/api/jobs/{ids['p']}").json()

    assert detail["duplicate_count"] == 2
    assert detail["duplicates"] == [
        {"id": ids["d1"], "title": "Team Lead - Anaheim, CA", "location": "Anaheim, CA", "url": "https://example.com/d1"},
        {"id": ids["d2"], "title": "Team Lead", "location": "Berlin", "url": "https://example.com/d2"},
    ]


def test_duplicate_posting_detail_links_to_primary(store, raw_job_factory, bind_store, client):
    ids = _seed_primary_with_duplicates(store, raw_job_factory)
    bind_store(jobs_router)

    detail = client.get(f"/api/jobs/{ids['d1']}").json()

    assert detail["primary_posting_id"] == ids["p"]
    assert detail["duplicate_count"] == 0
    assert detail["duplicates"] == []


def test_ordinary_posting_has_no_duplicate_fields(store, seed_sample_jobs, bind_store, client):
    job_id = seed_sample_jobs()["job-1"]
    bind_store(jobs_router)

    detail = client.get(f"/api/jobs/{job_id}").json()

    assert detail["duplicate_count"] == 0
    assert detail["primary_posting_id"] is None
    assert detail["duplicates"] == []
