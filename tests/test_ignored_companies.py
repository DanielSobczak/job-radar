"""Ignored Companies, tested through run()."""
from tests.test_duplicate_postings_run import (  # noqa: F401  (h is a fixture)
    DUPLICATE,
    _body,
    _job,
    h,
)

IGNORED = "Ignored Company"


def _acme(job_id, title="Backend Engineer", location="Remote", slug="acme", name="Acme Corp"):
    job = _job(job_id, title, location=location, slug=slug)
    job.company_name = name
    return job


def _seed(h, jobs, score=None):
    h.store.upsert_jobs(jobs)
    if score is not None:
        for job in jobs:
            h.store.update_score(
                h.row(job.job_id, slug=job.company_slug)["id"], score, "seeded", {"skills": score}
            )


def _row(h, job_id, slug="acme"):
    return h.row(job_id, slug=slug)


def test_new_posting_matched_by_company_name_is_dismissed_at_collection(h):
    h.keywords["company_exclusions"] = ["acme corp"]

    h.run([_acme("n1"), _acme("o1", slug="other", name="Other Inc")])

    assert _row(h, "n1")["status"] == "dismissed"
    assert _row(h, "n1")["dismissal_reason"] == IGNORED
    assert _row(h, "o1", slug="other")["status"] != "dismissed"
    assert h.scored == ["o1"]


def test_matching_by_slug_trims_and_skips_blank_entries(h):
    h.keywords["company_exclusions"] = ["", "   ", "  ACME  "]

    h.run([_acme("s1"), _acme("s2", slug="acmecorp", name="Acme Corp")])

    assert _row(h, "s1")["dismissal_reason"] == IGNORED
    assert _row(h, "s2", slug="acmecorp")["dismissal_reason"] != IGNORED


def test_entries_are_literal_not_regex(h):
    h.keywords["company_exclusions"] = ["A.B", "Foo.*"]

    h.run([
        _acme("l1", slug="axb", name="AxB"),
        _acme("l2", slug="ab", name="A.B"),
        _acme("l3", slug="foobar", name="Foobar"),
    ])

    assert _row(h, "l1", slug="axb")["dismissal_reason"] != IGNORED
    assert _row(h, "l2", slug="ab")["dismissal_reason"] == IGNORED
    assert _row(h, "l3", slug="foobar")["dismissal_reason"] != IGNORED


def test_ignored_company_check_runs_before_title_filter(h):
    h.keywords["company_exclusions"] = ["acme"]

    h.run([_acme("t1", title="Chef")])

    assert _row(h, "t1")["dismissal_reason"] == IGNORED


def test_saved_postings_are_dismissed_on_next_run_and_stats_refresh(h):
    _seed(h, [_acme("a1"), _acme("a2")], score=70)
    h.store.update_status(_row(h, "a2")["id"], "new")
    h.store.set_metadata("last_job_status_change_at", "2000-01-01T00:00:00")
    h.keywords["company_exclusions"] = ["Acme Corp"]

    h.run([])

    for job_id in ("a1", "a2"):
        assert _row(h, job_id)["status"] == "dismissed"
        assert _row(h, job_id)["dismissal_reason"] == IGNORED
    assert _row(h, "a1")["fit_score"] == 70
    assert h.store.get_metadata("last_job_status_change_at") > "2000-01-01T00:00:00"
    assert h.scored == []
    assert IGNORED in h.store.get_dismissal_stats()["reasons"]


def test_removing_company_restores_scored_posting_to_scored(h):
    _seed(h, [_acme("r1")], score=70)
    h.keywords["company_exclusions"] = ["acme"]
    h.run([])
    assert _row(h, "r1")["status"] == "dismissed"

    h.keywords["company_exclusions"] = []
    h.run([])

    row = _row(h, "r1")
    assert row["status"] == "scored"
    assert row["dismissal_reason"] is None
    assert h.scored == []


def test_removing_company_restores_unscored_posting_and_scores_it_this_run(h):
    _seed(h, [_acme("u1")])
    h.keywords["company_exclusions"] = ["acme"]
    h.run([])
    assert _row(h, "u1")["dismissal_reason"] == IGNORED

    h.keywords["company_exclusions"] = []
    h.run([])

    assert _row(h, "u1")["status"] == "new"
    assert _row(h, "u1")["dismissal_reason"] is None
    assert h.scored == ["u1"]


def test_restored_unscored_posting_still_goes_through_full_prefilter(h):
    _seed(h, [_acme("f1", title="Chef")])
    h.keywords["company_exclusions"] = ["acme"]
    h.run([])

    h.keywords["company_exclusions"] = []
    h.run([])

    assert h.scored == []
    assert _row(h, "f1")["dismissal_reason"] == "Failed Title Filter"


def test_still_ignored_company_postings_stay_dismissed(h):
    _seed(h, [_acme("k1")])
    h.keywords["company_exclusions"] = ["acme"]
    h.run([])
    h.run([])

    assert _row(h, "k1")["dismissal_reason"] == IGNORED
    assert h.scored == []


def test_tracked_postings_and_manual_imports_are_never_touched(h):
    _seed(h, [_acme("tr1"), _acme("tr2"), _acme("pl1")], score=70)
    h.store.update_application_status(_row(h, "tr1")["id"], "applied")
    h.store.add_application_event(
        _row(h, "tr2")["id"],
        canonical_phase="screen",
        stage_label="Recruiter call",
        note=None,
        occurred_at="2026-04-10T08:00:00",
    )
    h.store.import_job(
        ats_platform="ashby",
        company_slug="acme",
        external_job_id="mi1",
        company_name="Acme Corp",
        title="Backend Engineer",
        location="Remote",
        url="https://example.com/mi1",
        description=_body(),
        track_as_application=False,
    )
    h.keywords["company_exclusions"] = ["acme"]

    h.run([])

    assert _row(h, "pl1")["dismissal_reason"] == IGNORED
    for job_id in ("tr1", "tr2", "mi1"):
        assert _row(h, job_id)["status"] != "dismissed", job_id


def test_restored_scored_posting_takes_part_in_duplicate_detection_in_same_run(h):
    _seed(h, [_acme("d1", location="Germany")], score=60)
    h.keywords["company_exclusions"] = ["acme"]
    h.run([])
    assert _row(h, "d1")["dismissal_reason"] == IGNORED

    h.keywords["company_exclusions"] = []
    h.run([_acme("d2", location="France")])

    assert h.scored == []
    assert _row(h, "d1")["status"] == "scored"
    assert _row(h, "d2")["dismissal_reason"] == DUPLICATE
    assert _row(h, "d2")["duplicate_of"] == _row(h, "d1")["id"]


def test_postings_dismissed_as_ignored_company_are_not_grouped_as_duplicates(h):
    _seed(h, [_acme("g1", location="Germany"), _acme("g2", location="France")], score=60)
    h.keywords["company_exclusions"] = ["acme"]

    h.run([])

    for job_id in ("g1", "g2"):
        assert _row(h, job_id)["dismissal_reason"] == IGNORED
        assert _row(h, job_id)["duplicate_of"] is None


def test_rescore_never_selects_ignored_company_postings(h):
    _seed(h, [_acme("x1"), _acme("x2", slug="other", name="Other Inc")], score=70)
    h.keywords["company_exclusions"] = ["acme"]
    h.run([])

    for scope in ("all", "failed_recent", "unscored_new", "recent_scored"):
        h.scored_batches.clear()
        h.run([], "--rescore", "--rescore-scope", scope)
        assert "x1" not in h.scored, scope
    h.scored_batches.clear()
    h.run([], "--rescore", "--rescore-scope", "all")
    assert h.scored == ["x2"]


def test_tracked_posting_of_an_ignored_company_still_goes_through_the_title_filter(h):
    h.store.upsert_jobs([_acme("t1", title="Office Manager")])
    h.store.update_application_status(_row(h, "t1")["id"], "applied")
    h.keywords["company_exclusions"] = ["acme"]

    h.run([])

    assert _row(h, "t1")["dismissal_reason"] == "Failed Title Filter"
    assert h.scored == []


def test_tracked_posting_of_an_ignored_company_that_passes_the_filter_is_scored(h):
    h.store.upsert_jobs([_acme("t2", title="Backend Engineer")])
    h.store.update_application_status(_row(h, "t2")["id"], "applied")
    h.keywords["company_exclusions"] = ["acme"]

    h.run([])

    assert _row(h, "t2")["status"] != "dismissed"
    assert h.scored == ["t2"]


def test_run_log_reports_ignored_companies_changes(h, caplog):
    _seed(h, [_acme("l1"), _acme("l2")], score=70)
    h.keywords["company_exclusions"] = ["acme"]

    with caplog.at_level("INFO"):
        h.run([])

    assert "Ignored Companies: dismissed 2, restored 0" in caplog.text
