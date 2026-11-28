"""Duplicate Postings among a Run's new candidates, tested through run()."""
import sqlite3

from src.store import Store

DUPLICATE = "Duplicate Posting"


def _assert_duplicates_of(duplicate_run, primary_id, duplicate_ids):
    primary = duplicate_run.row(primary_id)
    assert primary["duplicate_of"] is None
    assert primary["status"] != "dismissed"
    for job_id in duplicate_ids:
        row = duplicate_run.row(job_id)
        assert row["status"] == "dismissed"
        assert row["dismissal_reason"] == DUPLICATE
        assert row["duplicate_of"] == primary["id"]


def test_speechify_style_scores_only_the_polish_posting(duplicate_run):
    duplicate_run.keywords["location_patterns"] = ["Poland"]
    duplicate_run.keywords["remote_patterns"] = ["Remote"]
    cities = ["Anaheim, CA, USA", "Wrocław, Poland", "Berlin, Germany"]
    jobs = [
        duplicate_run.job(
            f"s{i}",
            f"Team Lead, Android - {city}",
            description=duplicate_run.description() + f" Salary range for {city} is {50 + i} thousand per year.",
        )
        for i, city in enumerate(cities)
    ]

    duplicate_run.run(jobs)

    assert duplicate_run.scored == ["s1"]
    _assert_duplicates_of(duplicate_run, "s1", ["s0", "s2"])


def test_elastic_style_identical_titles_pick_matching_location(duplicate_run):
    duplicate_run.keywords["location_patterns"] = ["Poland"]
    duplicate_run.keywords["remote_patterns"] = ["^Remote"]
    jobs = [
        duplicate_run.job("e1", "Senior Engineer", location="Remote - EMEA"),
        duplicate_run.job("e2", "Senior Engineer", location="Poland"),
        duplicate_run.job("e3", "senior   engineer", location="Remote - US"),
    ]

    duplicate_run.run(jobs)

    assert duplicate_run.scored == ["e2"]
    _assert_duplicates_of(duplicate_run, "e2", ["e1", "e3"])


def test_generic_titles_with_different_descriptions_are_all_scored(duplicate_run):
    topics = ["compilers", "databases", "networking", "graphics"]
    jobs = [
        duplicate_run.job(f"d{i}", "Staff Software Engineer", description=duplicate_run.description(topic))
        for i, topic in enumerate(topics)
    ]

    duplicate_run.run(jobs)

    assert duplicate_run.scored == ["d0", "d1", "d2", "d3"]
    for i in range(4):
        assert duplicate_run.row(f"d{i}")["status"] != "dismissed"


def test_team_and_product_titles_with_different_descriptions_are_all_scored(duplicate_run):
    jobs = [
        duplicate_run.job("t1", "Principal Engineer - Performance Tuning - Elasticsearch", description=duplicate_run.description("tuning")),
        duplicate_run.job("t2", "Principal Engineer - Query Engine - Elasticsearch", description=duplicate_run.description("queries")),
    ]

    duplicate_run.run(jobs)

    assert duplicate_run.scored == ["t1", "t2"]


def _escaped_markup_body(topic: str) -> str:
    """Greenhouse-style description: HTML stored escaped, mostly markup around few words."""
    words = [f"{topic}{n}" for n in range(40)]
    return " ".join(f"{word}" + " &lt;br&gt;" * 25 for word in words)


def test_roles_sharing_escaped_html_markup_stay_apart(duplicate_run):
    duplicate_run.run([
        duplicate_run.job("a", "Engineer - Paris", description=_escaped_markup_body("alpha")),
        duplicate_run.job("b", "Engineer - Berlin", description=_escaped_markup_body("omega")),
    ])

    assert duplicate_run.scored == ["a", "b"]


def test_same_role_with_escaped_html_is_still_a_duplicate(duplicate_run):
    body = _escaped_markup_body("alpha")
    duplicate_run.run([
        duplicate_run.job("a", "Engineer - Paris", description=body),
        duplicate_run.job("b", "Engineer - Berlin", description=body),
    ])

    assert len(duplicate_run.scored) == 1


def test_similar_titles_form_separate_groups(duplicate_run):
    duplicate_run.keywords["location_patterns"] = ["Poland"]
    duplicate_run.keywords["remote_patterns"] = ["^Remote$"]
    jobs = [
        duplicate_run.job("a1", "Tech Lead, Android", location="Poland"),
        duplicate_run.job("a2", "Tech Lead, Android - Berlin", location="Remote"),
        duplicate_run.job("b1", "Team Lead, Android", location="Poland"),
        duplicate_run.job("b2", "Team Lead, Android - Berlin", location="Remote"),
    ]

    duplicate_run.run(jobs)

    assert duplicate_run.scored == ["a1", "b1"]
    _assert_duplicates_of(duplicate_run, "a1", ["a2"])
    _assert_duplicates_of(duplicate_run, "b1", ["b2"])


def test_remote_posting_wins_when_no_location_matches(duplicate_run):
    duplicate_run.keywords["location_patterns"] = ["Poland"]
    duplicate_run.keywords["remote_patterns"] = ["^Remote$"]
    jobs = [
        duplicate_run.job("r1", "Backend Engineer - Berlin", location=""),
        duplicate_run.job("r2", "Backend Engineer", location="Remote"),
        duplicate_run.job("r3", "Backend Engineer - Paris", location=""),
    ]

    duplicate_run.run(jobs)

    assert duplicate_run.scored == ["r2"]
    _assert_duplicates_of(duplicate_run, "r2", ["r1", "r3"])


def test_earliest_seen_wins_when_neither_pattern_matches(duplicate_run):
    duplicate_run.keywords["location_patterns"] = ["Poland"]
    duplicate_run.keywords["remote_patterns"] = ["^Remote$"]
    jobs = [
        duplicate_run.job("f1", "Backend Engineer - Berlin", location=""),
        duplicate_run.job("f2", "Backend Engineer - Paris", location=""),
    ]

    duplicate_run.run(jobs)

    assert duplicate_run.scored == ["f1"]
    _assert_duplicates_of(duplicate_run, "f1", ["f2"])


def test_candidates_without_description_are_never_grouped(duplicate_run):
    # Tags and entities only: long enough to survive the missing-description
    # dismissal, but empty once cleaned for comparison.
    blank = "<p>&nbsp;</p><p>&nbsp;</p>"
    jobs = [
        duplicate_run.job("n1", "Backend Engineer", location="Germany", description=blank),
        duplicate_run.job("n2", "Backend Engineer", location="France", description=blank),
    ]

    duplicate_run.run(jobs)

    assert duplicate_run.scored == ["n1", "n2"]
    assert duplicate_run.row("n2")["duplicate_of"] is None


def test_tracked_candidate_is_never_dismissed_and_becomes_primary(duplicate_run):
    duplicate_run.keywords["location_patterns"] = ["Poland"]
    duplicate_run.keywords["remote_patterns"] = ["^Remote$"]
    seed = duplicate_run.job("k1", "Backend Engineer", location="Remote")
    duplicate_run.store.upsert_jobs([seed])
    duplicate_run.store.update_application_status(duplicate_run.row("k1")["id"], "applied")
    jobs = [seed, duplicate_run.job("k2", "Backend Engineer", location="Poland")]

    duplicate_run.run(jobs)

    assert duplicate_run.row("k1")["status"] == "new"
    assert "k1" in duplicate_run.scored
    _assert_duplicates_of(duplicate_run, "k1", ["k2"])


def test_two_tracked_candidates_are_both_left_alone(duplicate_run):
    seed = [
        duplicate_run.job("k1", "Backend Engineer", location="Germany"),
        duplicate_run.job("k2", "Backend Engineer", location="France"),
    ]
    duplicate_run.store.upsert_jobs(seed)
    for job in seed:
        duplicate_run.store.update_application_status(duplicate_run.row(job.job_id)["id"], "applied")

    duplicate_run.run(seed)

    for job_id in ("k1", "k2"):
        assert duplicate_run.row(job_id)["status"] != "dismissed"
        assert duplicate_run.row(job_id)["duplicate_of"] is None


def test_manual_import_is_never_dismissed(duplicate_run):
    duplicate_run.store.import_job(
        ats_platform="ashby",
        company_slug="acme",
        external_job_id="m1",
        company_name="Acme",
        title="Backend Engineer",
        location="Spain",
        url="https://example.com/m1",
        description=duplicate_run.description(),
        track_as_application=False,
    )
    # The manual import is the earliest seen, so no rule would pick the new posting over it.
    duplicate_run.run([duplicate_run.job("p1", "Backend Engineer", location="Germany")])

    manual = duplicate_run.row("m1")
    assert manual["status"] != "dismissed"
    assert manual["duplicate_of"] is None


def test_dry_run_applies_duplicate_dismissals(duplicate_run):
    jobs = [
        duplicate_run.job("x1", "Backend Engineer", location="Germany"),
        duplicate_run.job("x2", "Backend Engineer", location="France"),
    ]

    duplicate_run.run(jobs, "--dry-run")

    assert duplicate_run.scored == []
    _assert_duplicates_of(duplicate_run, "x1", ["x2"])


def test_duplicate_marking_updates_last_job_status_change(duplicate_run):
    jobs = [
        duplicate_run.job("u1", "Backend Engineer", location="Germany"),
        duplicate_run.job("u2", "Backend Engineer", location="France"),
    ]
    duplicate_run.store.set_metadata("last_job_status_change_at", "2000-01-01T00:00:00")

    duplicate_run.run(jobs)

    assert duplicate_run.store.get_metadata("last_job_status_change_at") > "2000-01-01T00:00:00"


def test_run_log_reports_duplicates_found_among_candidates(duplicate_run, caplog):
    jobs = [
        duplicate_run.job("l1", "Backend Engineer", location="Germany"),
        duplicate_run.job("l2", "Backend Engineer", location="France"),
        duplicate_run.job("l3", "Backend Engineer", location="Spain"),
    ]

    with caplog.at_level("INFO"):
        duplicate_run.run(jobs)

    assert any("2 Duplicate Postings" in rec.getMessage() for rec in caplog.records)


def test_deleting_a_primary_clears_links_but_keeps_duplicates_dismissed(duplicate_run):
    jobs = [
        duplicate_run.job("g1", "Backend Engineer", location="Germany"),
        duplicate_run.job("g2", "Backend Engineer", location="France"),
    ]
    duplicate_run.run(jobs)

    assert duplicate_run.store.delete_job(duplicate_run.row("g1")["id"])

    dup = duplicate_run.row("g2")
    assert dup["duplicate_of"] is None
    assert dup["status"] == "dismissed"
    assert dup["dismissal_reason"] == DUPLICATE


def test_job_id_run_skips_duplicate_detection(duplicate_run):
    jobs = [
        duplicate_run.job("j1", "Backend Engineer", location="Germany"),
        duplicate_run.job("j2", "Backend Engineer", location="France"),
    ]
    duplicate_run.store.upsert_jobs(jobs)

    duplicate_run.run([], "--job-id", str(duplicate_run.row("j2")["id"]))

    assert duplicate_run.row("j1")["duplicate_of"] is None
    assert duplicate_run.row("j2")["duplicate_of"] is None
    assert duplicate_run.row("j2")["status"] != "dismissed"


def test_rescore_run_skips_duplicate_detection(duplicate_run):
    jobs = [
        duplicate_run.job("c1", "Backend Engineer", location="Germany"),
        duplicate_run.job("c2", "Backend Engineer", location="France"),
    ]
    duplicate_run.store.upsert_jobs(jobs)

    duplicate_run.run([], "--rescore")

    assert duplicate_run.row("c1")["duplicate_of"] is None
    assert duplicate_run.row("c2")["duplicate_of"] is None
    assert duplicate_run.scored == ["c1", "c2"]


def test_existing_database_without_link_column_upgrades(tmp_path):
    db_path = str(tmp_path / "old.db")
    Store(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP INDEX IF EXISTS idx_jobs_duplicate_of")
        conn.execute("ALTER TABLE jobs DROP COLUMN duplicate_of")
        conn.execute(
            "INSERT INTO jobs (ats_platform, company_slug, job_id, company_name, title, location,"
            " url, description, first_seen_at, last_seen_at, status)"
            " VALUES ('a','b','c','B','T','L','u','d','2026-01-01','2026-01-01','new')"
        )
    Store._initialized_paths.discard(db_path)

    upgraded = Store(db_path)

    row = upgraded.get_job_by_identity("a", "b", "c")
    assert row is not None
    assert row["duplicate_of"] is None
