"""Weekly Schedule: stores each Profile's Schedule and starts Scheduled Runs when a slot is due.

A Schedule lives in the Profile's database metadata (the CV wizard rewrites
search_config.yaml, so it can't live there). The scheduler assumes a single API
process: its in-flight records and the Run overlap guard are per process.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import get_args
from zoneinfo import ZoneInfo

import api.background as bg
import api.deps as deps
from api.llm_errors import check_profile_scoring_config
from api.models import Weekday
from src.llm import LLMConfigError
from src.providers import get_all_info
from src.reporter import send_telegram_text

logger = logging.getLogger(__name__)

WEEKDAYS = list(get_args(Weekday))
TICK_INTERVAL_SECONDS = 60
SCHEDULER_ENV = "JOB_RADAR_SCHEDULER"

_SCHEDULE_KEY = "schedule"
_LAST_DONE_SLOT_KEY = "schedule.last_done_slot"
_LAST_RUN_KEY = "schedule.last_run"
_DEFAULT_SCHEDULE = {"enabled": False, "weekday": "monday", "time": "07:00", "timezone": None}
_ENDED = {"done", "error", "cancelled"}


def _now() -> datetime:
    """The clock the schedule endpoints read; tests replace it."""
    return datetime.now(UTC)


# --- slot arithmetic ------------------------------------------------------


def _slot_on(day: date, schedule: dict) -> datetime:
    hour, minute = (int(part) for part in schedule["time"].split(":"))
    local = datetime.combine(day, time(hour, minute), tzinfo=ZoneInfo(schedule["timezone"]))
    return local.astimezone(UTC)


def _latest_slot_day(schedule: dict, now: datetime) -> date:
    """The day of the latest slot at or before `now` (ignoring effective_from)."""
    local_today = now.astimezone(ZoneInfo(schedule["timezone"])).date()
    behind = (local_today.weekday() - WEEKDAYS.index(schedule["weekday"])) % 7
    day = local_today - timedelta(days=behind)
    if _slot_on(day, schedule) > now:
        day -= timedelta(days=7)
    return day


def _due_slot(schedule: dict, now: datetime) -> datetime | None:
    """The latest slot <= now that is strictly after effective_from, if any."""
    slot = _slot_on(_latest_slot_day(schedule, now), schedule)
    effective_from = datetime.fromisoformat(schedule["effective_from"])
    return slot if slot > effective_from else None


def _pending_slot(schedule: dict, last_done: datetime | None, now: datetime) -> datetime | None:
    due = _due_slot(schedule, now)
    if due is not None and (last_done is None or due > last_done):
        return due
    return None


# --- persistence ----------------------------------------------------------


def _database_exists(profile: str) -> bool:
    return (deps.DATA_DIR / f"{profile}.db").exists()


def _load_schedule(store) -> dict:
    raw = store.get_metadata(_SCHEDULE_KEY)
    stored = json.loads(raw) if raw else {}
    return {**_DEFAULT_SCHEDULE, **stored}


def _load_last_done_slot(store) -> datetime | None:
    raw = store.get_metadata(_LAST_DONE_SLOT_KEY)
    return datetime.fromisoformat(raw) if raw else None


def _mark_slot_done(store, slot: datetime) -> None:
    store.set_metadata(_LAST_DONE_SLOT_KEY, slot.astimezone(UTC).isoformat())


def _load_last_run(store) -> dict | None:
    raw = store.get_metadata(_LAST_RUN_KEY)
    return json.loads(raw) if raw else None


def _count(stats: dict | None, key: str) -> int | None:
    value = (stats or {}).get(key)
    return value if isinstance(value, int) else None


def _outcome(status: str, started_at: datetime, finished_at: datetime, stats: dict | None, error: str | None) -> dict:
    """The recorded result of a Scheduled Run. Counts are null when the Run's stats don't have them."""
    return {
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "status": status,
        "new_jobs": _count(stats, "new_jobs"),
        "scored": _count(stats, "scored"),
        "good_matches": _count(stats, "good_matches"),
        "error": error,
    }


def _settle_slot(store, slot: datetime, outcome: dict) -> dict:
    """A Scheduled Run for `slot` has ended: remember its outcome and count the slot as done."""
    store.set_metadata(_LAST_RUN_KEY, json.dumps(outcome))
    _mark_slot_done(store, slot)
    return outcome


_ERROR_LIMIT = 500  # keeps the alert well under Telegram's 4096-character cap


def _telegram_message(profile: str, outcome: dict) -> str | None:
    """What a finished Scheduled Run reports on Telegram, or None when it stays silent."""
    if outcome["status"] == "error":
        error = (outcome["error"] or "unknown error").strip()
        if len(error) > _ERROR_LIMIT:
            error = error[:_ERROR_LIMIT].rstrip() + "…"
        return f"Job Radar — weekly run for {profile} failed: {error}"
    if outcome["status"] == "done" and outcome["good_matches"] == 0:
        new_jobs = outcome["new_jobs"] or 0
        scored = outcome["scored"] or 0
        return f"Job Radar — weekly run for {profile}: no new matches ({new_jobs} new postings, {scored} scored)"
    return None  # cancelled Runs, and Runs whose top matches the Run already sent


def _telegram_enabled(config: dict) -> bool:
    output = config.get("output") or {}
    telegram = output.get("telegram") or {}
    return bool(telegram.get("enabled", False))


async def _notify(profile: str, outcome: dict) -> None:
    """Send the Run's Telegram message when the Profile has Telegram on. Never raises."""
    try:
        if not _telegram_enabled(deps.load_profile_config(profile)):
            return
        message = _telegram_message(profile, outcome)
        if message:
            await send_telegram_text(message)
    except Exception:
        logger.exception("Telegram message for Scheduled Run of '%s' failed", profile)


def _response(
    schedule: dict,
    last_done: datetime | None,
    now: datetime,
    last_run: dict | None = None,
    running_slot: datetime | None = None,
) -> dict:
    next_run_at = None
    if schedule["enabled"] and schedule["timezone"]:
        pending = _pending_slot(schedule, last_done, now)
        if pending == running_slot:
            pending = None  # that slot's Run is under way; show the one after it
        next_run_at = pending or _slot_on(_latest_slot_day(schedule, now) + timedelta(days=7), schedule)
    return {
        "enabled": schedule["enabled"],
        "weekday": schedule["weekday"],
        "time": schedule["time"],
        "timezone": schedule["timezone"],
        "next_run_at": next_run_at.isoformat() if next_run_at else None,
        "last_run": last_run,
    }


def read_schedule(profile: str) -> dict:
    """The GET body. A Profile with no database yet reads as the defaults, without creating one."""
    if not _database_exists(profile):
        return _response(_DEFAULT_SCHEDULE, None, _now())
    store = deps.get_store(profile)
    return _response(
        _load_schedule(store), _load_last_done_slot(store), _now(), _load_last_run(store), _in_flight_slot(profile)
    )


def write_schedule(profile: str, settings: dict) -> dict:
    """Save a Schedule. effective_from resets only when it is turned on or its slot changes."""
    store = deps.get_store(profile)
    now = _now()
    old = _load_schedule(store)
    slot_changed = any(old[key] != settings[key] for key in ("weekday", "time", "timezone"))
    turned_on = settings["enabled"] and not old["enabled"]
    effective_from = old.get("effective_from")
    if effective_from is None or slot_changed or turned_on:
        effective_from = now.isoformat()
    new = {**settings, "effective_from": effective_from}
    store.set_metadata(_SCHEDULE_KEY, json.dumps(new))
    return _response(new, _load_last_done_slot(store), now, _load_last_run(store), _in_flight_slot(profile))


# --- the scheduler --------------------------------------------------------


def _profiles_with_database() -> list[str]:
    base = deps.PROFILES_DIR
    if not base.is_dir():
        return []
    return [
        d.name
        for d in sorted(base.iterdir())
        if d.is_dir() and not d.name.startswith(".") and _database_exists(d.name)
    ]


@dataclass(frozen=True)
class InFlightRun:
    """A Scheduled Run this process started and has not yet seen end."""

    run_id: str
    slot: datetime
    started_at: datetime


# The Scheduler in this process; the schedule endpoints ask it which slot is running.
_current: Scheduler | None = None


def _in_flight_slot(profile: str) -> datetime | None:
    record = _current._in_flight.get(profile) if _current else None
    return record.slot if record else None


class Scheduler:
    """Decides, for every Profile, whether a Scheduled Run starts at a given moment."""

    def __init__(self) -> None:
        global _current
        self._in_flight: dict[str, InFlightRun] = {}
        _current = self

    async def tick(self, now: datetime) -> None:
        await asyncio.gather(*(self._tick_profile_safely(name, now) for name in _profiles_with_database()))

    async def _tick_profile_safely(self, profile: str, now: datetime) -> None:
        try:
            await self._tick_profile(profile, now)
        except Exception:
            logger.exception("Scheduler failed for profile '%s'", profile)

    async def _tick_profile(self, profile: str, now: datetime) -> None:
        store = deps.get_store(profile)
        if not await self._finish_in_flight(profile, store, now):
            return

        schedule = _load_schedule(store)
        if not schedule["enabled"] or not schedule["timezone"]:
            return
        slot = _pending_slot(schedule, _load_last_done_slot(store), now)
        if slot is None:
            return
        active = bg.get_active(profile)
        if active and (bg.get_status(active) or {}).get("status") == "running":
            return  # the slot stays due until that Run ends

        sources = self._default_sources(profile)
        problem = self._launch_problem(profile, sources)
        if problem:
            logger.warning("Scheduled Run for '%s' not started: %s", profile, problem)
            outcome = _settle_slot(store, slot, _outcome("error", now, now, None, problem))
            await _notify(profile, outcome)
            return
        try:
            run_id = await bg.launch_pipeline(profile=profile, sources=sources, dry_run=False)
        except RuntimeError:
            return  # a Run started meanwhile; try again next tick
        except Exception as error:  # e.g. the subprocess could not be spawned; no automatic retry
            logger.exception("Scheduled Run for '%s' could not be launched", profile)
            outcome = _settle_slot(store, slot, _outcome("error", now, now, None, str(error) or type(error).__name__))
            await _notify(profile, outcome)
            return
        self._in_flight[profile] = InFlightRun(run_id, slot, now)

    async def _finish_in_flight(self, profile: str, store, now: datetime) -> bool:
        """Settle this process's Scheduled Run for the Profile. False while it is still running."""
        record = self._in_flight.get(profile)
        if record is None:
            return True
        state = bg.get_status(record.run_id)
        if state is not None and state["status"] == "running":
            return False
        del self._in_flight[profile]
        if state is not None and state["status"] in _ENDED:
            outcome = _settle_slot(
                store,
                record.slot,
                _outcome(state["status"], record.started_at, now, state.get("stats"), state.get("error")),
            )
            await _notify(profile, outcome)
        return True

    @staticmethod
    def _default_sources(profile: str) -> list[str]:
        config = deps.load_profile_config(profile)
        return [info.name for info in get_all_info(config) if info.selected_by_default]

    @staticmethod
    def _launch_problem(profile: str, sources: list[str]) -> str | None:
        try:
            check_profile_scoring_config(profile)
        except LLMConfigError as error:
            return f"AI not configured: {error}"
        if not sources:
            return "no Job Providers are selected by default"
        return None


# --- background loop ------------------------------------------------------


def loop_enabled() -> bool:
    return os.getenv(SCHEDULER_ENV, "on").strip().lower() not in {"off", "0", "false", "no"}


async def _run_loop(scheduler: Scheduler) -> None:
    while True:
        try:
            await scheduler.tick(datetime.now(UTC))
        except Exception:
            logger.exception("Scheduler tick failed")
        await asyncio.sleep(TICK_INTERVAL_SECONDS)


def start_loop() -> asyncio.Task | None:
    """Start the tick loop in the running event loop, unless the environment switch is off."""
    if not loop_enabled():
        return None
    return asyncio.create_task(_run_loop(Scheduler()))


async def stop_loop(task: asyncio.Task | None) -> None:
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
