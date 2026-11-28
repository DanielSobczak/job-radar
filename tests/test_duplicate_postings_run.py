"""Duplicate Postings among a Run's new candidates, tested through run()."""
import asyncio
import random
import sqlite3
import sys

import pytest

import src.main as main_module
from src.models import RawJob
from src.store import Store

DUPLICATE = "Duplicate Posting"


class _StubProvider:
    name = "stub"
    display_name = "Stub"
    description = "Stub provider for tests"
    shows_aggregator_badge = False

    def __init__(self, jobs):
        self._jobs = jobs

    async def fetch_jobs(self, ctx, progress_callback=None):
        return list(self._jobs)


def _body(topic: str = "android") -> str:
    """A long description whose wording depends on `topic`."""
    if topic != "android":
        rng = random.Random(topic)
        vocab = [f"{topic}{n}" for n in range(400)]
        return " ".join(rng.choice(vocab) for _ in range(150))
    sentences = [
        f"You will build and ship {topic} features used by millions of people every day.",
        f"Our {topic} team owns the architecture, the release process and the quality bar.",
        "We value clear writing, small pull requests and honest code review.",
        "Day to day you will pair with designers, product managers and backend engineers.",
        "Strong candidates have shipped production software and enjoy mentoring others.",
        "You will help define the technical roadmap and break large goals into milestones.",
        "We run a blameless on-call rotation and invest heavily in observability.",
        "Our stack is modern, our deploys are boring and our users are loyal.",
    ]
    return " ".join(sentences * 3)


def _job(job_id, title, location="Remote", description=None, slug="acme", platform="ashby"):
    return RawJob(
        ats_platform=platform,
        company_slug=slug,
        company_name=slug.title(),
        job_id=job_id,
        title=title,
        location=location,
        url=f"https://example.com/{slug}/{job_id}",
        description=_body() if description is None else description,
        posted_at="2026-04-10T08:00:00",
        fetched_at="2026-04-10T08:05:00",
    )


class _Harness:
    def __init__(self, tmp_path, monkeypatch):
        (tmp_path / "profiles" / "default").mkdir(parents=True)
        (tmp_path / "data").mkdir()
        monkeypatch.chdir(tmp_path)
        self.monkeypatch = monkeypatch
        self.scored_batches: list[list[str]] = []
        self.keywords = {"title_patterns": ["Engineer", "Lead"]}
        monkeypatch.setattr(main_module, "load_companies", lambda profile_dir: {})
        monkeypatch.setattr(main_module, "load_profile_doc", lambda profile_dir: "Profile doc")
        monkeypatch.setattr(main_module, "should_hydrate_description", lambda job: False)
        monkeypatch.setattr(main_module, "print_scan_summary", lambda *a, **k: None)
        monkeypatch.setattr(main_module, "print_results", lambda *a, **k: None)
        monkeypatch.setattr(main_module, "print_candidates", lambda *a, **k: None)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")

        async def fake_score_jobs(candidates, *args, **kwargs):
            self.scored_batches.append([c.job_id for c in candidates])
            return []

        monkeypatch.setattr(main_module, "score_jobs", fake_score_jobs)

    @property
    def store(self) -> Store:
        return Store("data/default.db")

    @property
    def scored(self) -> list[str]:
        return sorted(job_id for batch in self.scored_batches for job_id in batch)

    def run(self, jobs, *flags):
        keywords = self.keywords
        self.monkeypatch.setitem(main_module.PROVIDER_REGISTRY, "stub", _StubProvider(jobs))
        self.monkeypatch.setattr(main_module, "load_config", lambda profile_dir: {"keywords": keywords})
        self.monkeypatch.setattr(
            sys, "argv", ["main.py", "--profile", "default", "--source", "stub", *flags]
        )
        asyncio.run(main_module.run())

    def row(self, job_id, slug="acme", platform="ashby") -> dict:
        row = self.store.get_job_by_identity(platform, slug, job_id)
        assert row is not None
        return row


@pytest.fixture
def h(tmp_path, monkeypatch):
    return _Harness(tmp_path, monkeypatch)


def _assert_duplicates_of(h, primary_id, duplicate_ids):
    primary = h.row(primary_id)
    assert primary["duplicate_of"] is None
    assert primary["status"] != "dismissed"
    for job_id in duplicate_ids:
        row = h.row(job_id)
        assert row["status"] == "dismissed"
        assert row["dismissal_reason"] == DUPLICATE
        assert row["duplicate_of"] == primary["id"]


def test_speechify_style_scores_only_the_polish_posting(h):
    h.keywords["location_patterns"] = ["Poland"]
    h.keywords["remote_patterns"] = ["Remote"]
    cities = ["Anaheim, CA, USA", "Wrocław, Poland", "Berlin, Germany"]
    jobs = [
        _job(
            f"s{i}",
            f"Team Lead, Android - {city}",
            description=_body() + f" Salary range for {city} is {50 + i} thousand per year.",
        )
        for i, city in enumerate(cities)
    ]

    h.run(jobs)

    assert h.scored == ["s1"]
    _assert_duplicates_of(h, "s1", ["s0", "s2"])


def test_elastic_style_identical_titles_pick_matching_location(h):
    h.keywords["location_patterns"] = ["Poland"]
    h.keywords["remote_patterns"] = ["^Remote"]
    jobs = [
        _job("e1", "Senior Engineer", location="Remote - EMEA"),
        _job("e2", "Senior Engineer", location="Poland"),
        _job("e3", "senior   engineer", location="Remote - US"),
    ]

    h.run(jobs)

    assert h.scored == ["e2"]
    _assert_duplicates_of(h, "e2", ["e1", "e3"])


def test_generic_titles_with_different_descriptions_are_all_scored(h):
    topics = ["compilers", "databases", "networking", "graphics"]
    jobs = [
        _job(f"d{i}", "Staff Software Engineer", description=_body(topic))
        for i, topic in enumerate(topics)
    ]

    h.run(jobs)

    assert h.scored == ["d0", "d1", "d2", "d3"]
    for i in range(4):
        assert h.row(f"d{i}")["status"] != "dismissed"


def test_team_and_product_titles_with_different_descriptions_are_all_scored(h):
    jobs = [
        _job("t1", "Principal Engineer - Performance Tuning - Elasticsearch", description=_body("tuning")),
        _job("t2", "Principal Engineer - Query Engine - Elasticsearch", description=_body("queries")),
    ]

    h.run(jobs)

    assert h.scored == ["t1", "t2"]


def _escaped_markup_body(topic: str) -> str:
    """Greenhouse-style description: HTML stored escaped, mostly markup around few words."""
    words = [f"{topic}{n}" for n in range(40)]
    return " ".join(f"{word}" + " &lt;br&gt;" * 25 for word in words)


def test_roles_sharing_escaped_html_markup_stay_apart(h):
    h.run([
        _job("a", "Engineer - Paris", description=_escaped_markup_body("alpha")),
        _job("b", "Engineer - Berlin", description=_escaped_markup_body("omega")),
    ])

    assert h.scored == ["a", "b"]


def test_same_role_with_escaped_html_is_still_a_duplicate(h):
    body = _escaped_markup_body("alpha")
    h.run([
        _job("a", "Engineer - Paris", description=body),
        _job("b", "Engineer - Berlin", description=body),
    ])

    assert len(h.scored) == 1


def test_similar_titles_form_separate_groups(h):
    h.keywords["location_patterns"] = ["Poland"]
    h.keywords["remote_patterns"] = ["^Remote$"]
    jobs = [
        _job("a1", "Tech Lead, Android", location="Poland"),
        _job("a2", "Tech Lead, Android - Berlin", location="Remote"),
        _job("b1", "Team Lead, Android", location="Poland"),
        _job("b2", "Team Lead, Android - Berlin", location="Remote"),
    ]

    h.run(jobs)

    assert h.scored == ["a1", "b1"]
    _assert_duplicates_of(h, "a1", ["a2"])
    _assert_duplicates_of(h, "b1", ["b2"])


def test_remote_posting_wins_when_no_location_matches(h):
    h.keywords["location_patterns"] = ["Poland"]
    h.keywords["remote_patterns"] = ["^Remote$"]
    jobs = [
        _job("r1", "Backend Engineer - Berlin", location=""),
        _job("r2", "Backend Engineer", location="Remote"),
        _job("r3", "Backend Engineer - Paris", location=""),
    ]

    h.run(jobs)

    assert h.scored == ["r2"]
    _assert_duplicates_of(h, "r2", ["r1", "r3"])


def test_earliest_seen_wins_when_neither_pattern_matches(h):
    h.keywords["location_patterns"] = ["Poland"]
    h.keywords["remote_patterns"] = ["^Remote$"]
    jobs = [
        _job("f1", "Backend Engineer - Berlin", location=""),
        _job("f2", "Backend Engineer - Paris", location=""),
    ]

    h.run(jobs)

    assert h.scored == ["f1"]
    _assert_duplicates_of(h, "f1", ["f2"])


def test_candidates_without_description_are_never_grouped(h):
    # Tags and entities only: long enough to survive the missing-description
    # dismissal, but empty once cleaned for comparison.
    blank = "<p>&nbsp;</p><p>&nbsp;</p>"
    jobs = [
        _job("n1", "Backend Engineer", location="Germany", description=blank),
        _job("n2", "Backend Engineer", location="France", description=blank),
    ]

    h.run(jobs)

    assert h.scored == ["n1", "n2"]
    assert h.row("n2")["duplicate_of"] is None


def test_tracked_candidate_is_never_dismissed_and_becomes_primary(h):
    h.keywords["location_patterns"] = ["Poland"]
    h.keywords["remote_patterns"] = ["^Remote$"]
    seed = _job("k1", "Backend Engineer", location="Remote")
    h.store.upsert_jobs([seed])
    h.store.update_application_status(h.row("k1")["id"], "applied")
    jobs = [seed, _job("k2", "Backend Engineer", location="Poland")]

    h.run(jobs)

    assert h.row("k1")["status"] == "new"
    assert "k1" in h.scored
    _assert_duplicates_of(h, "k1", ["k2"])


def test_two_tracked_candidates_are_both_left_alone(h):
    seed = [
        _job("k1", "Backend Engineer", location="Germany"),
        _job("k2", "Backend Engineer", location="France"),
    ]
    h.store.upsert_jobs(seed)
    for job in seed:
        h.store.update_application_status(h.row(job.job_id)["id"], "applied")

    h.run(seed)

    for job_id in ("k1", "k2"):
        assert h.row(job_id)["status"] != "dismissed"
        assert h.row(job_id)["duplicate_of"] is None


def test_manual_import_is_never_dismissed(h):
    h.store.import_job(
        ats_platform="ashby",
        company_slug="acme",
        external_job_id="m1",
        company_name="Acme",
        title="Backend Engineer",
        location="Spain",
        url="https://example.com/m1",
        description=_body(),
        track_as_application=False,
    )
    # The manual import is the earliest seen, so no rule would pick the new posting over it.
    h.run([_job("p1", "Backend Engineer", location="Germany")])

    manual = h.row("m1")
    assert manual["status"] != "dismissed"
    assert manual["duplicate_of"] is None


def test_dry_run_applies_duplicate_dismissals(h):
    jobs = [
        _job("x1", "Backend Engineer", location="Germany"),
        _job("x2", "Backend Engineer", location="France"),
    ]

    h.run(jobs, "--dry-run")

    assert h.scored == []
    _assert_duplicates_of(h, "x1", ["x2"])


def test_duplicate_marking_updates_last_job_status_change(h):
    jobs = [
        _job("u1", "Backend Engineer", location="Germany"),
        _job("u2", "Backend Engineer", location="France"),
    ]
    h.store.set_metadata("last_job_status_change_at", "2000-01-01T00:00:00")

    h.run(jobs)

    assert h.store.get_metadata("last_job_status_change_at") > "2000-01-01T00:00:00"


def test_run_log_reports_duplicates_found_among_candidates(h, caplog):
    jobs = [
        _job("l1", "Backend Engineer", location="Germany"),
        _job("l2", "Backend Engineer", location="France"),
        _job("l3", "Backend Engineer", location="Spain"),
    ]

    with caplog.at_level("INFO"):
        h.run(jobs)

    assert any("2 Duplicate Postings" in rec.getMessage() for rec in caplog.records)


def test_deleting_a_primary_clears_links_but_keeps_duplicates_dismissed(h):
    jobs = [
        _job("g1", "Backend Engineer", location="Germany"),
        _job("g2", "Backend Engineer", location="France"),
    ]
    h.run(jobs)

    assert h.store.delete_job(h.row("g1")["id"])

    dup = h.row("g2")
    assert dup["duplicate_of"] is None
    assert dup["status"] == "dismissed"
    assert dup["dismissal_reason"] == DUPLICATE


def test_job_id_run_skips_duplicate_detection(h):
    jobs = [
        _job("j1", "Backend Engineer", location="Germany"),
        _job("j2", "Backend Engineer", location="France"),
    ]
    h.store.upsert_jobs(jobs)

    h.run([], "--job-id", str(h.row("j2")["id"]))

    assert h.row("j1")["duplicate_of"] is None
    assert h.row("j2")["duplicate_of"] is None
    assert h.row("j2")["status"] != "dismissed"


def test_rescore_run_skips_duplicate_detection(h):
    jobs = [
        _job("c1", "Backend Engineer", location="Germany"),
        _job("c2", "Backend Engineer", location="France"),
    ]
    h.store.upsert_jobs(jobs)

    h.run([], "--rescore")

    assert h.row("c1")["duplicate_of"] is None
    assert h.row("c2")["duplicate_of"] is None
    assert h.scored == ["c1", "c2"]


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
