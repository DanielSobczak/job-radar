"""Duplicate Postings among saved postings, tested through run()."""
from tests.test_duplicate_postings_run import DUPLICATE, _assert_duplicates_of


def _seed(duplicate_run, jobs, score=None, status=None):
    """Save postings from an earlier Run, optionally scored or with a candidate status."""
    duplicate_run.store.upsert_jobs(jobs)
    for job in jobs:
        db_id = duplicate_run.row(job.job_id, slug=job.company_slug)["id"]
        if score is not None:
            duplicate_run.store.update_score(db_id, score, "seeded", {"skills": score}, missing_skills=["rust"])
        if status is not None:
            duplicate_run.store.update_status(db_id, status)


def _seed_scores(duplicate_run, jobs_and_scores):
    for job, score in jobs_and_scores:
        _seed(duplicate_run, [job], score=score)


def test_new_duplicate_of_scored_primary_is_dismissed_without_scoring(duplicate_run):
    duplicate_run.keywords["location_patterns"] = ["Poland"]
    _seed(duplicate_run, [duplicate_run.job("s1", "Backend Engineer", location="Germany")], score=60)

    duplicate_run.run([duplicate_run.job("s2", "Backend Engineer", location="Poland")])

    assert duplicate_run.scored == []
    _assert_duplicates_of(duplicate_run, "s1", ["s2"])
    assert duplicate_run.row("s1")["status"] == "scored"
    assert duplicate_run.row("s1")["fit_score"] == 60


def test_new_duplicate_of_candidate_dismissed_role_is_dismissed_without_scoring(duplicate_run):
    _seed(duplicate_run, [duplicate_run.job("d1", "Backend Engineer", location="Germany")], score=60, status="dismissed")

    duplicate_run.run([duplicate_run.job("d2", "Backend Engineer", location="France")])

    assert duplicate_run.scored == []
    assert duplicate_run.row("d2")["status"] == "dismissed"
    assert duplicate_run.row("d2")["dismissal_reason"] == DUPLICATE
    assert duplicate_run.row("d2")["duplicate_of"] == duplicate_run.row("d1")["id"]
    assert duplicate_run.row("d1")["dismissal_reason"] != DUPLICATE
    assert duplicate_run.row("d1")["duplicate_of"] is None


def test_new_duplicate_of_archived_scored_role_is_dismissed_without_scoring(duplicate_run):
    _seed(duplicate_run, [duplicate_run.job("a1", "Backend Engineer", location="Germany")], score=60, status="archived")

    duplicate_run.run([duplicate_run.job("a2", "Backend Engineer", location="France")])

    assert duplicate_run.scored == []
    assert duplicate_run.row("a1")["status"] == "archived"
    assert duplicate_run.row("a2")["duplicate_of"] == duplicate_run.row("a1")["id"]


def test_run_without_new_postings_collapses_saved_copies_keeping_highest_score(duplicate_run):
    duplicates = [
        duplicate_run.job("c1", "Backend Engineer", location="Germany"),
        duplicate_run.job("c2", "Backend Engineer", location="France"),
        duplicate_run.job("c3", "Backend Engineer", location="Spain"),
    ]
    _seed_scores(duplicate_run, zip(duplicates, [70, 85, 60]))

    duplicate_run.run([])

    assert duplicate_run.scored == []
    _assert_duplicates_of(duplicate_run, "c2", ["c1", "c3"])
    assert duplicate_run.row("c1")["fit_score"] == 70
    assert duplicate_run.row("c1")["score_breakdown"] is not None
    assert duplicate_run.row("c3")["fit_score"] == 60


def test_saved_copies_with_equal_scores_are_tied_by_location_match(duplicate_run):
    duplicate_run.keywords["location_patterns"] = ["Poland"]
    duplicates = [
        duplicate_run.job("t1", "Backend Engineer", location="Germany"),
        duplicate_run.job("t2", "Backend Engineer", location="Poland"),
    ]
    _seed_scores(duplicate_run, zip(duplicates, [75, 75]))

    duplicate_run.run([])

    _assert_duplicates_of(duplicate_run, "t2", ["t1"])


def test_further_run_with_nothing_new_changes_nothing(duplicate_run):
    duplicates = [
        duplicate_run.job("i1", "Backend Engineer", location="Germany"),
        duplicate_run.job("i2", "Backend Engineer", location="France"),
    ]
    _seed_scores(duplicate_run, zip(duplicates, [70, 85]))
    duplicate_run.run([])
    before = {j: dict(duplicate_run.row(j)) for j in ("i1", "i2")}
    duplicate_run.store.set_metadata("last_job_status_change_at", "2000-01-01T00:00:00")

    duplicate_run.run([])

    assert {j: dict(duplicate_run.row(j)) for j in ("i1", "i2")} == before
    assert duplicate_run.store.get_metadata("last_job_status_change_at") == "2000-01-01T00:00:00"
    assert duplicate_run.scored == []


def test_run_log_reports_duplicates_found_among_saved_postings(duplicate_run, caplog):
    duplicates = [
        duplicate_run.job("r1", "Backend Engineer", location="Germany"),
        duplicate_run.job("r2", "Backend Engineer", location="France"),
        duplicate_run.job("r3", "Backend Engineer", location="Spain"),
    ]
    _seed_scores(duplicate_run, zip(duplicates, [70, 85, 60]))

    with caplog.at_level("INFO"):
        duplicate_run.run([])

    messages = [rec.getMessage() for rec in caplog.records]
    assert any("2 Duplicate Postings among saved postings" in m for m in messages)
    assert any("0 Duplicate Postings among this Run's candidates" in m for m in messages)


def test_saved_candidate_dismissed_and_archived_copies_are_never_changed(duplicate_run):
    duplicates = [
        duplicate_run.job("m1", "Backend Engineer", location="Germany"),
        duplicate_run.job("m2", "Backend Engineer", location="France"),
        duplicate_run.job("m3", "Backend Engineer", location="Spain"),
        duplicate_run.job("m4", "Backend Engineer", location="Italy"),
    ]
    _seed_scores(duplicate_run, zip(duplicates, [90, 80, 70, 60]))
    duplicate_run.store.update_status(duplicate_run.row("m2")["id"], "dismissed")
    duplicate_run.store.update_status(duplicate_run.row("m3")["id"], "archived")

    duplicate_run.run([])

    _assert_duplicates_of(duplicate_run, "m1", ["m4"])
    assert duplicate_run.row("m2")["dismissal_reason"] != DUPLICATE
    assert duplicate_run.row("m2")["duplicate_of"] is None
    assert duplicate_run.row("m3")["status"] == "archived"
    assert duplicate_run.row("m3")["duplicate_of"] is None


def test_saved_scored_posting_beats_better_located_new_copies(duplicate_run):
    duplicate_run.keywords["location_patterns"] = ["Poland"]
    _seed(duplicate_run, [duplicate_run.job("b1", "Backend Engineer", location="Germany")], score=40)

    duplicate_run.run(
        [
            duplicate_run.job("b2", "Backend Engineer", location="Poland"),
            duplicate_run.job("b3", "Backend Engineer", location="Poland"),
        ]
    )

    assert duplicate_run.scored == []
    _assert_duplicates_of(duplicate_run, "b1", ["b2", "b3"])


def test_tracked_saved_posting_is_primary_even_with_lower_score(duplicate_run):
    duplicates = [
        duplicate_run.job("p1", "Backend Engineer", location="Germany"),
        duplicate_run.job("p2", "Backend Engineer", location="France"),
        duplicate_run.job("p3", "Backend Engineer", location="Spain"),
        duplicate_run.job("p4", "Backend Engineer", location="Italy"),
    ]
    _seed_scores(duplicate_run, zip(duplicates, [30, 95, 50, 80]))
    duplicate_run.store.update_application_status(duplicate_run.row("p1")["id"], "applied")
    duplicate_run.store.update_application_status(duplicate_run.row("p3")["id"], "applied")

    duplicate_run.run([])

    # Among the tracked postings the highest score wins (p3). p1 is tracked too and stays as is.
    _assert_duplicates_of(duplicate_run, "p3", ["p2", "p4"])
    assert duplicate_run.row("p1")["status"] != "dismissed"
    assert duplicate_run.row("p1")["duplicate_of"] is None


def test_manual_import_is_primary_over_scored_pipeline_copies(duplicate_run):
    duplicate_run.store.import_job(
        ats_platform="ashby",
        company_slug="acme",
        external_job_id="mi1",
        company_name="Acme",
        title="Backend Engineer",
        location="Spain",
        url="https://example.com/mi1",
        description=duplicate_run.description(),
        track_as_application=False,
    )
    _seed(duplicate_run, [duplicate_run.job("mi2", "Backend Engineer", location="Germany")], score=99)

    duplicate_run.run([])

    assert duplicate_run.row("mi1")["status"] != "dismissed"
    _assert_duplicates_of(duplicate_run, "mi1", ["mi2"])


def test_existing_duplicate_postings_do_not_take_part(duplicate_run):
    _seed(duplicate_run, [duplicate_run.job("o2", "Backend Engineer", location="France")], score=10, status="dismissed")
    _seed(duplicate_run, [duplicate_run.job("o3", "Backend Engineer", location="Spain")], score=90)
    duplicate_run.store.mark_duplicate_postings(duplicate_run.row("o2")["id"], [duplicate_run.row("o3")["id"]])

    duplicate_run.run([duplicate_run.job("o4", "Backend Engineer", location="Italy")])

    # o3 has the best score but is a Duplicate Posting, so it can't become the Primary.
    assert duplicate_run.scored == []
    assert duplicate_run.row("o3")["duplicate_of"] == duplicate_run.row("o2")["id"]
    assert duplicate_run.row("o4")["duplicate_of"] == duplicate_run.row("o2")["id"]


def test_unscored_prefilter_dismissal_does_not_take_part(duplicate_run):
    duplicate_run.store.upsert_jobs([duplicate_run.job("q1", "Backend Engineer", location="Germany")])
    duplicate_run.store.bulk_update_status_with_reasons([(duplicate_run.row("q1")["id"], "Location Mismatch: Germany")])

    duplicate_run.run([duplicate_run.job("q2", "Backend Engineer", location="France")])

    assert duplicate_run.scored == ["q2"]
    assert duplicate_run.row("q2")["duplicate_of"] is None
    assert duplicate_run.row("q1")["duplicate_of"] is None


def test_saved_copies_of_other_companies_and_roles_are_left_alone(duplicate_run):
    _seed_scores(
        duplicate_run,
        [
            (duplicate_run.job("z1", "Backend Engineer", slug="acme"), 70),
            (duplicate_run.job("z2", "Backend Engineer", slug="globex"), 80),
            (duplicate_run.job("z3", "Data Engineer", slug="acme", description=duplicate_run.description("data")), 60),
        ],
    )

    duplicate_run.run([])

    for job_id, slug in (("z1", "acme"), ("z2", "globex"), ("z3", "acme")):
        assert duplicate_run.row(job_id, slug=slug)["duplicate_of"] is None
        assert duplicate_run.row(job_id, slug=slug)["status"] == "scored"
