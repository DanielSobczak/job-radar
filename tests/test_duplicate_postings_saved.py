"""Duplicate Postings among saved postings, tested through run()."""
from tests.test_duplicate_postings_run import (  # noqa: F401  (h is a fixture)
    DUPLICATE,
    _assert_duplicates_of,
    _body,
    _job,
    h,
)


def _seed(h, jobs, score=None, status=None):
    """Save postings from an earlier Run, optionally scored or with a candidate status."""
    h.store.upsert_jobs(jobs)
    for job in jobs:
        db_id = h.row(job.job_id, slug=job.company_slug)["id"]
        if score is not None:
            h.store.update_score(db_id, score, "seeded", {"skills": score}, missing_skills=["rust"])
        if status is not None:
            h.store.update_status(db_id, status)


def _seed_scores(h, jobs_and_scores):
    for job, score in jobs_and_scores:
        _seed(h, [job], score=score)


def test_new_duplicate_of_scored_primary_is_dismissed_without_scoring(h):
    h.keywords["location_patterns"] = ["Poland"]
    _seed(h, [_job("s1", "Backend Engineer", location="Germany")], score=60)

    h.run([_job("s2", "Backend Engineer", location="Poland")])

    assert h.scored == []
    _assert_duplicates_of(h, "s1", ["s2"])
    assert h.row("s1")["status"] == "scored"
    assert h.row("s1")["fit_score"] == 60


def test_new_duplicate_of_candidate_dismissed_role_is_dismissed_without_scoring(h):
    _seed(h, [_job("d1", "Backend Engineer", location="Germany")], score=60, status="dismissed")

    h.run([_job("d2", "Backend Engineer", location="France")])

    assert h.scored == []
    assert h.row("d2")["status"] == "dismissed"
    assert h.row("d2")["dismissal_reason"] == DUPLICATE
    assert h.row("d2")["duplicate_of"] == h.row("d1")["id"]
    assert h.row("d1")["dismissal_reason"] != DUPLICATE
    assert h.row("d1")["duplicate_of"] is None


def test_new_duplicate_of_archived_scored_role_is_dismissed_without_scoring(h):
    _seed(h, [_job("a1", "Backend Engineer", location="Germany")], score=60, status="archived")

    h.run([_job("a2", "Backend Engineer", location="France")])

    assert h.scored == []
    assert h.row("a1")["status"] == "archived"
    assert h.row("a2")["duplicate_of"] == h.row("a1")["id"]


def test_run_without_new_postings_collapses_saved_copies_keeping_highest_score(h):
    duplicates = [
        _job("c1", "Backend Engineer", location="Germany"),
        _job("c2", "Backend Engineer", location="France"),
        _job("c3", "Backend Engineer", location="Spain"),
    ]
    _seed_scores(h, zip(duplicates, [70, 85, 60]))

    h.run([])

    assert h.scored == []
    _assert_duplicates_of(h, "c2", ["c1", "c3"])
    assert h.row("c1")["fit_score"] == 70
    assert h.row("c1")["score_breakdown"] is not None
    assert h.row("c3")["fit_score"] == 60


def test_saved_copies_with_equal_scores_are_tied_by_location_match(h):
    h.keywords["location_patterns"] = ["Poland"]
    duplicates = [
        _job("t1", "Backend Engineer", location="Germany"),
        _job("t2", "Backend Engineer", location="Poland"),
    ]
    _seed_scores(h, zip(duplicates, [75, 75]))

    h.run([])

    _assert_duplicates_of(h, "t2", ["t1"])


def test_further_run_with_nothing_new_changes_nothing(h):
    duplicates = [
        _job("i1", "Backend Engineer", location="Germany"),
        _job("i2", "Backend Engineer", location="France"),
    ]
    _seed_scores(h, zip(duplicates, [70, 85]))
    h.run([])
    before = {j: dict(h.row(j)) for j in ("i1", "i2")}
    h.store.set_metadata("last_job_status_change_at", "2000-01-01T00:00:00")

    h.run([])

    assert {j: dict(h.row(j)) for j in ("i1", "i2")} == before
    assert h.store.get_metadata("last_job_status_change_at") == "2000-01-01T00:00:00"
    assert h.scored == []


def test_run_log_reports_duplicates_found_among_saved_postings(h, caplog):
    duplicates = [
        _job("r1", "Backend Engineer", location="Germany"),
        _job("r2", "Backend Engineer", location="France"),
        _job("r3", "Backend Engineer", location="Spain"),
    ]
    _seed_scores(h, zip(duplicates, [70, 85, 60]))

    with caplog.at_level("INFO"):
        h.run([])

    messages = [rec.getMessage() for rec in caplog.records]
    assert any("2 Duplicate Postings among saved postings" in m for m in messages)
    assert any("0 Duplicate Postings among this Run's candidates" in m for m in messages)


def test_saved_candidate_dismissed_and_archived_copies_are_never_changed(h):
    duplicates = [
        _job("m1", "Backend Engineer", location="Germany"),
        _job("m2", "Backend Engineer", location="France"),
        _job("m3", "Backend Engineer", location="Spain"),
        _job("m4", "Backend Engineer", location="Italy"),
    ]
    _seed_scores(h, zip(duplicates, [90, 80, 70, 60]))
    h.store.update_status(h.row("m2")["id"], "dismissed")
    h.store.update_status(h.row("m3")["id"], "archived")

    h.run([])

    _assert_duplicates_of(h, "m1", ["m4"])
    assert h.row("m2")["dismissal_reason"] != DUPLICATE
    assert h.row("m2")["duplicate_of"] is None
    assert h.row("m3")["status"] == "archived"
    assert h.row("m3")["duplicate_of"] is None


def test_saved_scored_posting_beats_better_located_new_copies(h):
    h.keywords["location_patterns"] = ["Poland"]
    _seed(h, [_job("b1", "Backend Engineer", location="Germany")], score=40)

    h.run(
        [
            _job("b2", "Backend Engineer", location="Poland"),
            _job("b3", "Backend Engineer", location="Poland"),
        ]
    )

    assert h.scored == []
    _assert_duplicates_of(h, "b1", ["b2", "b3"])


def test_tracked_saved_posting_is_primary_even_with_lower_score(h):
    duplicates = [
        _job("p1", "Backend Engineer", location="Germany"),
        _job("p2", "Backend Engineer", location="France"),
        _job("p3", "Backend Engineer", location="Spain"),
        _job("p4", "Backend Engineer", location="Italy"),
    ]
    _seed_scores(h, zip(duplicates, [30, 95, 50, 80]))
    h.store.update_application_status(h.row("p1")["id"], "applied")
    h.store.update_application_status(h.row("p3")["id"], "applied")

    h.run([])

    # Among the tracked postings the highest score wins (p3). p1 is tracked too and stays as is.
    _assert_duplicates_of(h, "p3", ["p2", "p4"])
    assert h.row("p1")["status"] != "dismissed"
    assert h.row("p1")["duplicate_of"] is None


def test_manual_import_is_primary_over_scored_pipeline_copies(h):
    h.store.import_job(
        ats_platform="ashby",
        company_slug="acme",
        external_job_id="mi1",
        company_name="Acme",
        title="Backend Engineer",
        location="Spain",
        url="https://example.com/mi1",
        description=_body(),
        track_as_application=False,
    )
    _seed(h, [_job("mi2", "Backend Engineer", location="Germany")], score=99)

    h.run([])

    assert h.row("mi1")["status"] != "dismissed"
    _assert_duplicates_of(h, "mi1", ["mi2"])


def test_existing_duplicate_postings_do_not_take_part(h):
    _seed(h, [_job("o2", "Backend Engineer", location="France")], score=10, status="dismissed")
    _seed(h, [_job("o3", "Backend Engineer", location="Spain")], score=90)
    h.store.mark_duplicate_postings(h.row("o2")["id"], [h.row("o3")["id"]])

    h.run([_job("o4", "Backend Engineer", location="Italy")])

    # o3 has the best score but is a Duplicate Posting, so it can't become the Primary.
    assert h.scored == []
    assert h.row("o3")["duplicate_of"] == h.row("o2")["id"]
    assert h.row("o4")["duplicate_of"] == h.row("o2")["id"]


def test_unscored_prefilter_dismissal_does_not_take_part(h):
    h.store.upsert_jobs([_job("q1", "Backend Engineer", location="Germany")])
    h.store.bulk_update_status_with_reasons([(h.row("q1")["id"], "Location Mismatch: Germany")])

    h.run([_job("q2", "Backend Engineer", location="France")])

    assert h.scored == ["q2"]
    assert h.row("q2")["duplicate_of"] is None
    assert h.row("q1")["duplicate_of"] is None


def test_saved_copies_of_other_companies_and_roles_are_left_alone(h):
    _seed_scores(
        h,
        [
            (_job("z1", "Backend Engineer", slug="acme"), 70),
            (_job("z2", "Backend Engineer", slug="globex"), 80),
            (_job("z3", "Data Engineer", slug="acme", description=_body("data")), 60),
        ],
    )

    h.run([])

    for job_id, slug in (("z1", "acme"), ("z2", "globex"), ("z3", "acme")):
        assert h.row(job_id, slug=slug)["duplicate_of"] is None
        assert h.row(job_id, slug=slug)["status"] == "scored"
