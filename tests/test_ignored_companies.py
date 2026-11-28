"""Ignored Companies, tested through run()."""
from tests.test_duplicate_postings_run import DUPLICATE

IGNORED = "Ignored Company"


def _acme(duplicate_run, job_id, title="Backend Engineer", location="Remote", slug="acme", name="Acme Corp"):
    job = duplicate_run.job(job_id, title, location=location, slug=slug)
    job.company_name = name
    return job


def _seed(duplicate_run, jobs, score=None):
    duplicate_run.store.upsert_jobs(jobs)
    if score is not None:
        for job in jobs:
            duplicate_run.store.update_score(
                duplicate_run.row(job.job_id, slug=job.company_slug)["id"], score, "seeded", {"skills": score}
            )


def _row(duplicate_run, job_id, slug="acme"):
    return duplicate_run.row(job_id, slug=slug)


def test_new_posting_matched_by_company_name_is_dismissed_at_collection(duplicate_run):
    duplicate_run.keywords["company_exclusions"] = ["acme corp"]

    duplicate_run.run([_acme(duplicate_run, "n1"), _acme(duplicate_run, "o1", slug="other", name="Other Inc")])

    assert _row(duplicate_run, "n1")["status"] == "dismissed"
    assert _row(duplicate_run, "n1")["dismissal_reason"] == IGNORED
    assert _row(duplicate_run, "o1", slug="other")["status"] != "dismissed"
    assert duplicate_run.scored == ["o1"]


def test_matching_by_slug_trims_and_skips_blank_entries(duplicate_run):
    duplicate_run.keywords["company_exclusions"] = ["", "   ", "  ACME  "]

    duplicate_run.run([_acme(duplicate_run, "s1"), _acme(duplicate_run, "s2", slug="acmecorp", name="Acme Corp")])

    assert _row(duplicate_run, "s1")["dismissal_reason"] == IGNORED
    assert _row(duplicate_run, "s2", slug="acmecorp")["dismissal_reason"] != IGNORED


def test_entries_are_literal_not_regex(duplicate_run):
    duplicate_run.keywords["company_exclusions"] = ["A.B", "Foo.*"]

    duplicate_run.run([
        _acme(duplicate_run, "l1", slug="axb", name="AxB"),
        _acme(duplicate_run, "l2", slug="ab", name="A.B"),
        _acme(duplicate_run, "l3", slug="foobar", name="Foobar"),
    ])

    assert _row(duplicate_run, "l1", slug="axb")["dismissal_reason"] != IGNORED
    assert _row(duplicate_run, "l2", slug="ab")["dismissal_reason"] == IGNORED
    assert _row(duplicate_run, "l3", slug="foobar")["dismissal_reason"] != IGNORED


def test_ignored_company_check_runs_before_title_filter(duplicate_run):
    duplicate_run.keywords["company_exclusions"] = ["acme"]

    duplicate_run.run([_acme(duplicate_run, "t1", title="Chef")])

    assert _row(duplicate_run, "t1")["dismissal_reason"] == IGNORED


def test_saved_postings_are_dismissed_on_next_run_and_stats_refresh(duplicate_run):
    _seed(duplicate_run, [_acme(duplicate_run, "a1"), _acme(duplicate_run, "a2")], score=70)
    duplicate_run.store.update_status(_row(duplicate_run, "a2")["id"], "new")
    duplicate_run.store.set_metadata("last_job_status_change_at", "2000-01-01T00:00:00")
    duplicate_run.keywords["company_exclusions"] = ["Acme Corp"]

    duplicate_run.run([])

    for job_id in ("a1", "a2"):
        assert _row(duplicate_run, job_id)["status"] == "dismissed"
        assert _row(duplicate_run, job_id)["dismissal_reason"] == IGNORED
    assert _row(duplicate_run, "a1")["fit_score"] == 70
    assert duplicate_run.store.get_metadata("last_job_status_change_at") > "2000-01-01T00:00:00"
    assert duplicate_run.scored == []
    assert IGNORED in duplicate_run.store.get_dismissal_stats()["reasons"]


def test_removing_company_restores_scored_posting_to_scored(duplicate_run):
    _seed(duplicate_run, [_acme(duplicate_run, "r1")], score=70)
    duplicate_run.keywords["company_exclusions"] = ["acme"]
    duplicate_run.run([])
    assert _row(duplicate_run, "r1")["status"] == "dismissed"

    duplicate_run.keywords["company_exclusions"] = []
    duplicate_run.run([])

    row = _row(duplicate_run, "r1")
    assert row["status"] == "scored"
    assert row["dismissal_reason"] is None
    assert duplicate_run.scored == []


def test_removing_company_restores_unscored_posting_and_scores_it_this_run(duplicate_run):
    _seed(duplicate_run, [_acme(duplicate_run, "u1")])
    duplicate_run.keywords["company_exclusions"] = ["acme"]
    duplicate_run.run([])
    assert _row(duplicate_run, "u1")["dismissal_reason"] == IGNORED

    duplicate_run.keywords["company_exclusions"] = []
    duplicate_run.run([])

    assert _row(duplicate_run, "u1")["status"] == "new"
    assert _row(duplicate_run, "u1")["dismissal_reason"] is None
    assert duplicate_run.scored == ["u1"]


def test_restored_unscored_posting_still_goes_through_full_prefilter(duplicate_run):
    _seed(duplicate_run, [_acme(duplicate_run, "f1", title="Chef")])
    duplicate_run.keywords["company_exclusions"] = ["acme"]
    duplicate_run.run([])

    duplicate_run.keywords["company_exclusions"] = []
    duplicate_run.run([])

    assert duplicate_run.scored == []
    assert _row(duplicate_run, "f1")["dismissal_reason"] == "Failed Title Filter"


def test_still_ignored_company_postings_stay_dismissed(duplicate_run):
    _seed(duplicate_run, [_acme(duplicate_run, "k1")])
    duplicate_run.keywords["company_exclusions"] = ["acme"]
    duplicate_run.run([])
    duplicate_run.run([])

    assert _row(duplicate_run, "k1")["dismissal_reason"] == IGNORED
    assert duplicate_run.scored == []


def test_tracked_postings_and_manual_imports_are_never_touched(duplicate_run):
    _seed(duplicate_run, [_acme(duplicate_run, "tr1"), _acme(duplicate_run, "tr2"), _acme(duplicate_run, "pl1")], score=70)
    duplicate_run.store.update_application_status(_row(duplicate_run, "tr1")["id"], "applied")
    duplicate_run.store.add_application_event(
        _row(duplicate_run, "tr2")["id"],
        canonical_phase="screen",
        stage_label="Recruiter call",
        note=None,
        occurred_at="2026-04-10T08:00:00",
    )
    duplicate_run.store.import_job(
        ats_platform="ashby",
        company_slug="acme",
        external_job_id="mi1",
        company_name="Acme Corp",
        title="Backend Engineer",
        location="Remote",
        url="https://example.com/mi1",
        description=duplicate_run.description(),
        track_as_application=False,
    )
    duplicate_run.keywords["company_exclusions"] = ["acme"]

    duplicate_run.run([])

    assert _row(duplicate_run, "pl1")["dismissal_reason"] == IGNORED
    for job_id in ("tr1", "tr2", "mi1"):
        assert _row(duplicate_run, job_id)["status"] != "dismissed", job_id


def test_restored_scored_posting_takes_part_in_duplicate_detection_in_same_run(duplicate_run):
    _seed(duplicate_run, [_acme(duplicate_run, "d1", location="Germany")], score=60)
    duplicate_run.keywords["company_exclusions"] = ["acme"]
    duplicate_run.run([])
    assert _row(duplicate_run, "d1")["dismissal_reason"] == IGNORED

    duplicate_run.keywords["company_exclusions"] = []
    duplicate_run.run([_acme(duplicate_run, "d2", location="France")])

    assert duplicate_run.scored == []
    assert _row(duplicate_run, "d1")["status"] == "scored"
    assert _row(duplicate_run, "d2")["dismissal_reason"] == DUPLICATE
    assert _row(duplicate_run, "d2")["duplicate_of"] == _row(duplicate_run, "d1")["id"]


def test_postings_dismissed_as_ignored_company_are_not_grouped_as_duplicates(duplicate_run):
    _seed(duplicate_run, [_acme(duplicate_run, "g1", location="Germany"), _acme(duplicate_run, "g2", location="France")], score=60)
    duplicate_run.keywords["company_exclusions"] = ["acme"]

    duplicate_run.run([])

    for job_id in ("g1", "g2"):
        assert _row(duplicate_run, job_id)["dismissal_reason"] == IGNORED
        assert _row(duplicate_run, job_id)["duplicate_of"] is None


def test_rescore_never_selects_ignored_company_postings(duplicate_run):
    _seed(duplicate_run, [_acme(duplicate_run, "x1"), _acme(duplicate_run, "x2", slug="other", name="Other Inc")], score=70)
    duplicate_run.keywords["company_exclusions"] = ["acme"]
    duplicate_run.run([])

    for scope in ("all", "failed_recent", "unscored_new", "recent_scored"):
        duplicate_run.scored_batches.clear()
        duplicate_run.run([], "--rescore", "--rescore-scope", scope)
        assert "x1" not in duplicate_run.scored, scope
    duplicate_run.scored_batches.clear()
    duplicate_run.run([], "--rescore", "--rescore-scope", "all")
    assert duplicate_run.scored == ["x2"]


def test_tracked_posting_of_an_ignored_company_still_goes_through_the_title_filter(duplicate_run):
    duplicate_run.store.upsert_jobs([_acme(duplicate_run, "t1", title="Office Manager")])
    duplicate_run.store.update_application_status(_row(duplicate_run, "t1")["id"], "applied")
    duplicate_run.keywords["company_exclusions"] = ["acme"]

    duplicate_run.run([])

    assert _row(duplicate_run, "t1")["dismissal_reason"] == "Failed Title Filter"
    assert duplicate_run.scored == []


def test_tracked_posting_of_an_ignored_company_that_passes_the_filter_is_scored(duplicate_run):
    duplicate_run.store.upsert_jobs([_acme(duplicate_run, "t2", title="Backend Engineer")])
    duplicate_run.store.update_application_status(_row(duplicate_run, "t2")["id"], "applied")
    duplicate_run.keywords["company_exclusions"] = ["acme"]

    duplicate_run.run([])

    assert _row(duplicate_run, "t2")["status"] != "dismissed"
    assert duplicate_run.scored == ["t2"]


def test_run_log_reports_ignored_companies_changes(duplicate_run, caplog):
    _seed(duplicate_run, [_acme(duplicate_run, "l1"), _acme(duplicate_run, "l2")], score=70)
    duplicate_run.keywords["company_exclusions"] = ["acme"]

    with caplog.at_level("INFO"):
        duplicate_run.run([])

    assert "Ignored Companies: dismissed 2, restored 0" in caplog.text
