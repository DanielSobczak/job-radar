"""Weekly Schedule: the HTTP schedule endpoints and the scheduler's tick(now).

Time is always passed in explicitly. The background launcher is a fake with
scripted statuses; the stores are real SQLite files in a temp data dir.
"""
import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import api.deps as deps
from api import scheduler as scheduler_module
from api.main import app
from api.routers import pipeline as pipeline_router
from api.routers import profile as profile_router
from api.scheduler import Scheduler
from src.store import Store

pytestmark = pytest.mark.api

UTC = timezone.utc
WARSAW = "Europe/Warsaw"


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


# Friday; the next Monday 07:00 Warsaw (winter) is 2026-11-30 06:00Z.
FRIDAY = utc(2026, 11, 27, 12, 0)
MONDAY_SLOT = utc(2026, 11, 30, 6, 0)


class FakeLauncher:
    """Stands in for api.background with scripted Run statuses."""

    def __init__(self):
        self.launches: list[dict] = []
        self.states: dict[str, dict] = {}
        self.run_profile: dict[str, str] = {}
        self.cancelled: list[str] = []
        self.fail_for: set[str] = set()

    async def launch_pipeline(self, **kwargs):
        profile = kwargs["profile"]
        if profile in self.fail_for:
            raise OSError("cannot spawn")
        if self.get_active(profile):
            raise RuntimeError(f"Pipeline already running for profile '{profile}'")
        run_id = f"run-{len(self.launches) + 1}"
        self.launches.append(kwargs)
        self.states[run_id] = {"status": "running", "stats": None, "error": None}
        self.run_profile[run_id] = profile
        return run_id

    def get_active(self, profile):
        for run_id, state in self.states.items():
            if self.run_profile[run_id] == profile and state["status"] == "running":
                return run_id
        return None

    def get_status(self, run_id):
        return self.states.get(run_id)

    async def cancel_pipeline(self, run_id):
        self.cancelled.append(run_id)
        return True

    def start_manual_run(self, profile):
        run_id = f"manual-{profile}"
        self.states[run_id] = {"status": "running", "stats": None, "error": None}
        self.run_profile[run_id] = profile
        return run_id

    def finish(self, run_id, status="done", error=None, stats=None):
        stats = {"new_jobs": 1} if stats is None else stats
        self.states[run_id] = {"status": status, "stats": stats, "error": error}

    def forget_all_runs(self):
        """Simulates a server restart: in-memory Run state is gone."""
        self.states.clear()


@pytest.fixture
def launcher(monkeypatch, fake_ai):
    fake = FakeLauncher()
    for name in ("launch_pipeline", "get_active", "get_status", "cancel_pipeline"):
        monkeypatch.setattr(f"api.background.{name}", getattr(fake, name))
    return fake


@pytest.fixture
def profiles(tmp_path, monkeypatch):
    base = tmp_path / "profiles"
    base.mkdir()
    monkeypatch.setattr(profile_router, "PROFILES_DIR", base)
    monkeypatch.setattr(pipeline_router, "PROFILES_DIR", base)
    monkeypatch.setattr(deps, "PROFILES_DIR", base)
    return base


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        value = FRIDAY

    c = Clock()
    monkeypatch.setattr(scheduler_module, "_now", lambda: c.value)
    return c


def add_profile(profiles, name, *, db=True, config="keywords: {}\n"):
    folder = profiles / name
    folder.mkdir()
    (folder / "search_config.yaml").write_text(config, encoding="utf-8")
    if db:
        Store(str(deps.DATA_DIR / f"{name}.db"))
    return name


@pytest.fixture
def api_client(profiles):
    with TestClient(app) as test_client:
        yield test_client


def schedule_body(**overrides):
    body = {"enabled": True, "weekday": "monday", "time": "07:00", "timezone": WARSAW}
    body.update(overrides)
    return body


def save(api_client, profile="default", **overrides):
    response = api_client.put(f"/api/profile/{profile}/schedule", json=schedule_body(**overrides))
    assert response.status_code == 200, response.text
    return response.json()


def tick(scheduler, now):
    asyncio.run(scheduler.tick(now))


@pytest.fixture
def default_profile(profiles, launcher):
    return add_profile(profiles, "default")


# --- GET / PUT -----------------------------------------------------------


def test_never_saved_schedule_reads_as_disabled_defaults_and_creates_no_database(api_client, profiles):
    add_profile(profiles, "demo", db=False)

    response = api_client.get("/api/profile/demo/schedule")

    assert response.status_code == 200
    body = response.json()
    assert {k: body[k] for k in ("enabled", "weekday", "time", "timezone", "next_run_at")} == {
        "enabled": False,
        "weekday": "monday",
        "time": "07:00",
        "timezone": None,
        "next_run_at": None,
    }
    assert not (deps.DATA_DIR / "demo.db").exists()


def test_put_returns_the_get_body_and_it_persists(api_client, default_profile, clock):
    saved = save(api_client, weekday="tuesday", time="08:30")

    assert saved["enabled"] is True
    assert (saved["weekday"], saved["time"], saved["timezone"]) == ("tuesday", "08:30", WARSAW)
    assert api_client.get("/api/profile/default/schedule").json() == saved


def test_put_validation_rejects_bad_weekday_time_and_timezone(api_client, default_profile, clock):
    invalid = [
        schedule_body(weekday="someday"),
        schedule_body(time="7:00"),
        schedule_body(time="24:00"),
        schedule_body(time="07:60"),
        schedule_body(timezone="Nope/Zone"),
        schedule_body(timezone=""),
        schedule_body(timezone="../etc/passwd"),
    ]

    codes = [api_client.put("/api/profile/default/schedule", json=body).status_code for body in invalid]

    assert codes == [422] * len(invalid)


def test_put_for_unknown_profile_is_404_and_creates_nothing(api_client, profiles):
    response = api_client.put("/api/profile/ghost/schedule", json=schedule_body())

    assert response.status_code == 404
    assert not (profiles / "ghost").exists()
    assert not (deps.DATA_DIR / "ghost.db").exists()


def test_get_for_unknown_profile_is_404(api_client):
    assert api_client.get("/api/profile/ghost/schedule").status_code == 404


def test_next_run_at_is_null_when_disabled_and_the_next_slot_when_enabled(api_client, default_profile, clock):
    disabled = save(api_client, enabled=False)
    assert disabled["next_run_at"] is None

    enabled = save(api_client, enabled=True)
    assert datetime.fromisoformat(enabled["next_run_at"]) == MONDAY_SLOT


def test_next_run_at_reports_the_pending_catch_up_slot_in_the_past(api_client, default_profile, clock):
    save(api_client)
    clock.value = utc(2026, 12, 9, 12, 0)  # Wednesday, a slot passed with the server down

    body = api_client.get("/api/profile/default/schedule").json()

    assert datetime.fromisoformat(body["next_run_at"]) == utc(2026, 12, 7, 6, 0)


def test_schedule_survives_saving_the_cv_wizard_config(api_client, default_profile, clock, profiles):
    save(api_client)
    (profiles / "default" / "search_config.yaml").write_text("keywords: {}\nscoring: {}\n", encoding="utf-8")

    assert api_client.get("/api/profile/default/schedule").json()["enabled"] is True


# --- tick: starting Scheduled Runs ---------------------------------------


def test_enabling_mid_week_starts_nothing_and_the_first_tick_at_the_slot_starts_one_run(
    api_client, default_profile, clock, launcher
):
    save(api_client)
    scheduler = Scheduler()

    tick(scheduler, FRIDAY)
    tick(scheduler, MONDAY_SLOT - timedelta(minutes=1))
    assert launcher.launches == []

    tick(scheduler, MONDAY_SLOT)
    tick(scheduler, MONDAY_SLOT + timedelta(seconds=60))  # still running: no second Run

    assert len(launcher.launches) == 1


def test_scheduled_run_uses_the_providers_the_endpoint_selects_by_default_and_is_not_a_dry_run(
    api_client, default_profile, clock, launcher, monkeypatch
):
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    save(api_client)
    providers = api_client.get("/api/pipeline/providers", params={"profile": "default"}).json()
    expected = [p["name"] for p in providers if p["selected_by_default"]]

    tick(Scheduler(), MONDAY_SLOT)

    assert launcher.launches == [{"profile": "default", "sources": expected, "dry_run": False}]
    assert "web_search" not in expected and len(expected) > 1


def test_web_search_runs_only_when_the_profile_opts_in(api_client, profiles, launcher, clock, monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-test")
    add_profile(profiles, "default", config="providers:\n  web_search:\n    enabled: true\n")
    save(api_client)

    tick(Scheduler(), MONDAY_SLOT)

    assert "web_search" in launcher.launches[0]["sources"]


@pytest.mark.parametrize(
    "slot_utc, expected",
    [
        (utc(2026, 11, 30, 6, 0), "winter: 07:00 Warsaw is 06:00Z"),
        (utc(2027, 6, 7, 5, 0), "summer: 07:00 Warsaw is 05:00Z"),
    ],
)
def test_slots_follow_warsaw_wall_clock_time(api_client, default_profile, clock, launcher, slot_utc, expected):
    clock.value = slot_utc - timedelta(days=3)
    save(api_client)
    scheduler = Scheduler()

    tick(scheduler, slot_utc - timedelta(minutes=1))
    assert launcher.launches == [], expected
    tick(scheduler, slot_utc)

    assert len(launcher.launches) == 1, expected


def test_a_dst_week_has_exactly_one_slot_at_the_shifted_utc_time(api_client, default_profile, clock, launcher):
    clock.value = utc(2027, 3, 20, 12, 0)
    save(api_client)
    scheduler = Scheduler()
    tick(scheduler, utc(2027, 3, 22, 6, 0))
    launcher.finish("run-1")
    tick(scheduler, utc(2027, 3, 28, 23, 0))
    tick(scheduler, utc(2027, 3, 29, 4, 59))
    assert len(launcher.launches) == 1

    tick(scheduler, utc(2027, 3, 29, 5, 0))

    assert len(launcher.launches) == 2


def test_a_slot_that_comes_up_during_an_active_run_waits_for_it(api_client, default_profile, clock, launcher):
    save(api_client)
    manual = launcher.start_manual_run("default")
    scheduler = Scheduler()

    tick(scheduler, MONDAY_SLOT)
    tick(scheduler, MONDAY_SLOT + timedelta(hours=2))
    assert launcher.launches == []

    launcher.finish(manual)
    tick(scheduler, MONDAY_SLOT + timedelta(hours=3))

    assert len(launcher.launches) == 1


def test_three_missed_weeks_give_one_catch_up_run(api_client, default_profile, clock, launcher):
    save(api_client)
    scheduler = Scheduler()
    late = MONDAY_SLOT + timedelta(days=15, hours=3)  # Mondays 11-30, 12-07, 12-14 all missed

    tick(scheduler, late)
    launcher.finish("run-1")
    tick(scheduler, late + timedelta(hours=1))
    tick(scheduler, late + timedelta(days=3))

    assert len(launcher.launches) == 1


@pytest.mark.parametrize("status", ["done", "error", "cancelled"])
def test_each_end_state_marks_the_slot_done_with_no_retry(api_client, default_profile, clock, launcher, status):
    save(api_client)
    scheduler = Scheduler()
    tick(scheduler, MONDAY_SLOT)

    launcher.finish("run-1", status=status, error="boom" if status == "error" else None)
    tick(scheduler, MONDAY_SLOT + timedelta(minutes=5))
    tick(scheduler, MONDAY_SLOT + timedelta(days=6))
    assert len(launcher.launches) == 1

    tick(scheduler, MONDAY_SLOT + timedelta(days=7))
    assert len(launcher.launches) == 2


def test_an_interrupted_run_is_caught_up_by_a_fresh_scheduler_on_the_same_store(
    api_client, default_profile, clock, launcher
):
    save(api_client)
    tick(Scheduler(), MONDAY_SLOT)
    assert len(launcher.launches) == 1

    launcher.forget_all_runs()  # the server stopped mid-Run; nothing was finished
    tick(Scheduler(), MONDAY_SLOT + timedelta(minutes=10))

    assert len(launcher.launches) == 2


def test_changing_the_weekday_or_time_drops_slots_before_the_change(api_client, default_profile, clock, launcher):
    save(api_client)
    clock.value = utc(2026, 12, 9, 12, 0)  # Monday 12-07 slot was missed
    save(api_client, weekday="tuesday")
    scheduler = Scheduler()

    tick(scheduler, utc(2026, 12, 9, 13, 0))
    assert launcher.launches == []

    tick(scheduler, utc(2026, 12, 15, 6, 0))  # next Tuesday 07:00 Warsaw

    assert len(launcher.launches) == 1


def test_changing_the_time_drops_a_pending_catch_up(api_client, default_profile, clock, launcher):
    save(api_client)
    clock.value = utc(2026, 12, 9, 12, 0)
    save(api_client, time="08:00")

    tick(Scheduler(), utc(2026, 12, 9, 13, 0))

    assert launcher.launches == []


def test_saving_identical_values_keeps_a_pending_catch_up(api_client, default_profile, clock, launcher):
    save(api_client)
    clock.value = utc(2026, 12, 9, 12, 0)

    save(api_client)  # identical values
    tick(Scheduler(), clock.value)

    assert len(launcher.launches) == 1


def test_turning_a_schedule_off_lets_a_running_scheduled_run_finish(api_client, default_profile, clock, launcher):
    save(api_client)
    scheduler = Scheduler()
    tick(scheduler, MONDAY_SLOT)

    clock.value = MONDAY_SLOT + timedelta(minutes=5)
    save(api_client, enabled=False)
    tick(scheduler, MONDAY_SLOT + timedelta(minutes=6))
    launcher.finish("run-1")
    tick(scheduler, MONDAY_SLOT + timedelta(days=7))

    assert launcher.cancelled == []
    assert len(launcher.launches) == 1


def test_a_disabled_schedule_never_starts_a_run(api_client, default_profile, clock, launcher):
    save(api_client, enabled=False)

    tick(Scheduler(), MONDAY_SLOT + timedelta(days=30))

    assert launcher.launches == []


def test_two_profiles_due_in_the_same_tick_both_start(api_client, profiles, clock, launcher):
    add_profile(profiles, "default")
    add_profile(profiles, "other")
    save(api_client, "default")
    save(api_client, "other")

    tick(Scheduler(), MONDAY_SLOT)

    assert sorted(call["profile"] for call in launcher.launches) == ["default", "other"]


def test_a_profile_without_a_database_is_skipped_and_none_is_created(api_client, profiles, clock, launcher):
    add_profile(profiles, "default")
    add_profile(profiles, "demo", db=False)
    save(api_client, "default")

    tick(Scheduler(), MONDAY_SLOT)

    assert [call["profile"] for call in launcher.launches] == ["default"]
    assert not (deps.DATA_DIR / "demo.db").exists()


def test_an_error_for_one_profile_does_not_stop_the_others(api_client, profiles, clock, launcher):
    add_profile(profiles, "aaa")
    add_profile(profiles, "bbb")
    save(api_client, "aaa")
    save(api_client, "bbb")
    launcher.fail_for.add("aaa")

    tick(Scheduler(), MONDAY_SLOT)

    assert [call["profile"] for call in launcher.launches] == ["bbb"]


def test_a_failed_ai_check_launches_nothing_and_the_slot_counts_as_done(
    api_client, default_profile, clock, launcher, no_ai_key
):
    save(api_client)
    scheduler = Scheduler()

    tick(scheduler, MONDAY_SLOT)
    assert launcher.launches == []

    from src.llm import set_adapter_override
    from tests.fake_llm import FakeLLMAdapter

    set_adapter_override(FakeLLMAdapter())  # AI gets configured; the slot stays done
    try:
        tick(scheduler, MONDAY_SLOT + timedelta(hours=1))
    finally:
        set_adapter_override(None)

    assert launcher.launches == []


def test_an_empty_default_provider_selection_launches_nothing_and_the_slot_counts_as_done(
    api_client, default_profile, clock, launcher, monkeypatch
):
    save(api_client)
    scheduler = Scheduler()
    real_get_all_info = scheduler_module.get_all_info
    monkeypatch.setattr(scheduler_module, "get_all_info", lambda config=None: [])

    tick(scheduler, MONDAY_SLOT)
    monkeypatch.setattr(scheduler_module, "get_all_info", real_get_all_info)  # the slot must still be done
    tick(scheduler, MONDAY_SLOT + timedelta(hours=1))

    assert launcher.launches == []


# --- last outcome ----------------------------------------------------------


def last_run(api_client, profile="default"):
    return api_client.get(f"/api/profile/{profile}/schedule").json()["last_run"]


def test_last_run_is_null_until_a_scheduled_run_finishes(api_client, default_profile, clock, launcher):
    assert last_run(api_client) is None
    save(api_client)
    assert last_run(api_client) is None
    tick(Scheduler(), MONDAY_SLOT)  # started, not finished
    assert last_run(api_client) is None


def test_a_done_run_records_times_and_counts(api_client, default_profile, clock, launcher):
    save(api_client)
    scheduler = Scheduler()
    tick(scheduler, MONDAY_SLOT)
    launcher.finish("run-1", stats={"new_jobs": 37, "candidates": 9, "scored": 4})
    tick(scheduler, MONDAY_SLOT + timedelta(minutes=12))

    outcome = last_run(api_client)
    assert outcome == {
        "started_at": "2026-11-30T06:00:00+00:00",
        "finished_at": "2026-11-30T06:12:00+00:00",
        "status": "done",
        "new_jobs": 37,
        "scored": 4,
        "good_matches": None,
        "error": None,
    }
    assert api_client.put("/api/profile/default/schedule", json=schedule_body()).json()["last_run"] == outcome


def test_an_error_run_records_the_launcher_error(api_client, default_profile, clock, launcher):
    save(api_client)
    scheduler = Scheduler()
    tick(scheduler, MONDAY_SLOT)
    launcher.finish("run-1", status="error", error="Scoring failed: out of credit", stats={"new_jobs": 3})
    tick(scheduler, MONDAY_SLOT + timedelta(minutes=2))

    outcome = last_run(api_client)
    assert outcome["status"] == "error"
    assert outcome["error"] == "Scoring failed: out of credit"
    assert outcome["new_jobs"] == 3
    assert outcome["scored"] is None


def test_a_stopped_run_records_a_cancelled_outcome(api_client, default_profile, clock, launcher):
    save(api_client)
    scheduler = Scheduler()
    tick(scheduler, MONDAY_SLOT)
    launcher.finish("run-1", status="cancelled")
    tick(scheduler, MONDAY_SLOT + timedelta(minutes=1))

    outcome = last_run(api_client)
    assert outcome["status"] == "cancelled"
    assert outcome["error"] is None
    assert outcome["finished_at"] == "2026-11-30T06:01:00+00:00"


def test_a_failed_ai_check_records_an_error_outcome_with_the_reason(
    api_client, default_profile, clock, launcher, no_ai_key
):
    save(api_client)
    tick(Scheduler(), MONDAY_SLOT)

    outcome = last_run(api_client)
    assert outcome["status"] == "error"
    assert "AI not configured" in outcome["error"]
    assert outcome["started_at"] == outcome["finished_at"] == "2026-11-30T06:00:00+00:00"
    assert (outcome["new_jobs"], outcome["scored"], outcome["good_matches"]) == (None, None, None)


def test_an_empty_default_provider_selection_records_an_error_outcome(
    api_client, default_profile, clock, launcher, monkeypatch
):
    save(api_client)
    monkeypatch.setattr(scheduler_module, "get_all_info", lambda config=None: [])
    tick(Scheduler(), MONDAY_SLOT)

    outcome = last_run(api_client)
    assert outcome["status"] == "error"
    assert "Job Providers" in outcome["error"]


def test_the_last_outcome_survives_a_fresh_scheduler_on_the_same_store(api_client, default_profile, clock, launcher):
    save(api_client)
    scheduler = Scheduler()
    tick(scheduler, MONDAY_SLOT)
    launcher.finish("run-1", stats={"new_jobs": 5, "candidates": 5, "scored": 5})
    tick(scheduler, MONDAY_SLOT + timedelta(minutes=9))
    before = last_run(api_client)
    assert before["status"] == "done"

    tick(Scheduler(), MONDAY_SLOT + timedelta(minutes=10))  # a restarted server
    assert last_run(api_client) == before


def test_an_interrupted_run_leaves_the_previous_outcome_in_place(api_client, default_profile, clock, launcher):
    save(api_client)
    scheduler = Scheduler()
    tick(scheduler, MONDAY_SLOT)
    launcher.finish("run-1", stats={"new_jobs": 2, "candidates": 2, "scored": 2})
    tick(scheduler, MONDAY_SLOT + timedelta(minutes=5))
    previous = last_run(api_client)

    next_slot = MONDAY_SLOT + timedelta(days=7)
    tick(scheduler, next_slot)  # week two starts
    launcher.forget_all_runs()  # the server stops mid-Run
    assert last_run(api_client) == previous
    tick(Scheduler(), next_slot + timedelta(minutes=3))  # the catch-up Run starts

    assert len(launcher.launches) == 3
    assert last_run(api_client) == previous


# --- Telegram messages ---------------------------------------------------

TELEGRAM_ON = "output:\n  telegram:\n    enabled: true\n"


@pytest.fixture
def telegram(monkeypatch):
    """A fake Telegram sender that records the plain-text messages the scheduler sends."""
    sent: list[str] = []

    async def fake_send(text):
        sent.append(text)

    monkeypatch.setattr(scheduler_module, "send_telegram_text", fake_send)
    return sent


@pytest.fixture
def telegram_profile(profiles, launcher):
    return add_profile(profiles, "default", config=TELEGRAM_ON)


def run_to_end(api_client, launcher, *, status="done", error=None, stats=None):
    save(api_client)
    scheduler = Scheduler()
    tick(scheduler, MONDAY_SLOT)
    launcher.finish("run-1", status=status, error=error, stats=stats)
    tick(scheduler, MONDAY_SLOT + timedelta(minutes=5))


def test_a_quiet_run_sends_a_summary_naming_the_profile_and_counts(
    api_client, telegram_profile, clock, launcher, telegram
):
    run_to_end(api_client, launcher, stats={"new_jobs": 37, "scored": 4, "good_matches": 0})

    assert telegram == ["Job Radar — weekly run for default: no new matches (37 new postings, 4 scored)"]


def test_a_run_with_good_matches_sends_no_summary(api_client, telegram_profile, clock, launcher, telegram):
    run_to_end(api_client, launcher, stats={"new_jobs": 37, "scored": 4, "good_matches": 2})

    assert telegram == []


def test_a_done_run_without_a_good_matches_count_sends_nothing(api_client, telegram_profile, clock, launcher, telegram):
    run_to_end(api_client, launcher, stats={"new_jobs": 3})

    assert telegram == []


def test_a_failed_run_sends_an_alert_with_the_profile_and_error(
    api_client, telegram_profile, clock, launcher, telegram
):
    run_to_end(api_client, launcher, status="error", error="Scoring failed: out of credit")

    assert telegram == ["Job Radar — weekly run for default failed: Scoring failed: out of credit"]


def test_a_long_error_is_cut_short_in_the_alert(api_client, telegram_profile, clock, launcher, telegram):
    run_to_end(api_client, launcher, status="error", error="x" * 10_000)

    assert len(telegram) == 1
    assert "default" in telegram[0]
    assert len(telegram[0]) < 1000


def test_a_failed_ai_check_sends_an_alert(api_client, telegram_profile, clock, launcher, telegram, no_ai_key):
    save(api_client)
    tick(Scheduler(), MONDAY_SLOT)

    assert launcher.launches == []
    assert len(telegram) == 1
    assert telegram[0].startswith("Job Radar — weekly run for default failed: ")
    assert "AI" in telegram[0]


def test_an_empty_default_provider_selection_sends_an_alert(
    api_client, telegram_profile, clock, launcher, telegram, monkeypatch
):
    save(api_client)
    monkeypatch.setattr(scheduler_module, "get_all_info", lambda config=None: [])
    tick(Scheduler(), MONDAY_SLOT)

    assert len(telegram) == 1
    assert "default failed" in telegram[0]
    assert "Job Providers" in telegram[0]


def test_a_cancelled_run_sends_nothing(api_client, telegram_profile, clock, launcher, telegram):
    run_to_end(api_client, launcher, status="cancelled", stats={"new_jobs": 1, "scored": 0, "good_matches": 0})

    assert telegram == []


def test_a_run_cut_off_by_a_shutdown_sends_nothing(api_client, telegram_profile, clock, launcher, telegram):
    save(api_client)
    tick(Scheduler(), MONDAY_SLOT)
    launcher.forget_all_runs()
    tick(Scheduler(), MONDAY_SLOT + timedelta(minutes=5))  # a fresh process; the old Run is unknown

    assert telegram == []


@pytest.mark.parametrize("config", ["keywords: {}\n", "output:\n  telegram:\n    enabled: false\n"])
def test_nothing_is_sent_when_the_profiles_telegram_is_off(api_client, profiles, clock, launcher, telegram, config):
    add_profile(profiles, "default", config=config)

    run_to_end(api_client, launcher, status="error", error="boom")

    assert telegram == []
    assert last_run(api_client)["status"] == "error"


def test_nothing_is_sent_without_telegram_credentials(
    api_client, telegram_profile, clock, launcher, monkeypatch
):
    import httpx

    requests: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: real_client(*a, **{**k, "transport": httpx.MockTransport(handler)}))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    run_to_end(api_client, launcher, stats={"new_jobs": 1, "scored": 1, "good_matches": 0})

    assert requests == []
    assert last_run(api_client)["status"] == "done"


def test_a_telegram_failure_does_not_unsettle_the_slot(api_client, telegram_profile, clock, launcher, monkeypatch):
    async def broken(text):
        raise RuntimeError("telegram down")

    monkeypatch.setattr(scheduler_module, "send_telegram_text", broken)

    run_to_end(api_client, launcher, stats={"new_jobs": 1, "scored": 1, "good_matches": 0})

    assert last_run(api_client)["status"] == "done"
    tick(Scheduler(), MONDAY_SLOT + timedelta(hours=1))
    assert len(launcher.launches) == 1


def test_manual_runs_send_no_scheduler_messages(api_client, telegram_profile, clock, launcher, telegram):
    save(api_client)
    scheduler = Scheduler()
    manual = launcher.start_manual_run("default")
    tick(scheduler, MONDAY_SLOT)  # slot due, but a Manual Run is active
    launcher.finish(manual, status="error", error="boom")
    tick(scheduler, MONDAY_SLOT + timedelta(minutes=1))  # the Scheduled Run starts now
    assert telegram == []
    launcher.finish("run-1", status="done", stats={"new_jobs": 2, "scored": 1, "good_matches": 1})
    tick(scheduler, MONDAY_SLOT + timedelta(minutes=9))
    assert telegram == []


# --- background loop -----------------------------------------------------


def _wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_the_loop_ticks_at_startup_when_enabled_and_never_when_switched_off(monkeypatch):
    calls: list[datetime] = []

    async def fake_tick(self, now):
        calls.append(now)

    monkeypatch.setattr(Scheduler, "tick", fake_tick)

    monkeypatch.setenv("JOB_RADAR_SCHEDULER", "off")
    with TestClient(app):
        time.sleep(0.2)
    assert calls == []

    monkeypatch.setenv("JOB_RADAR_SCHEDULER", "on")
    with TestClient(app):
        assert _wait_for(lambda: len(calls) >= 1)
    assert calls[0].tzinfo is not None
