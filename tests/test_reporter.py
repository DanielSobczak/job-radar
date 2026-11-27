import json

import httpx
import pytest

from src.reporter import _format_fit_category, _format_normalization_audit, send_telegram_text


def test_format_normalization_audit_formats_changed_fields():
    note = _format_normalization_audit({
        "raw_fit_score": 90,
        "weighted_fit_score": 74,
        "normalized_fit_score": 39,
        "raw_apply_priority": "high",
        "normalized_apply_priority": "skip",
        "raw_skip_reason": "none",
        "normalized_skip_reason": "location_timezone",
    })

    assert note == (
        "fit 90 -> 39 (weighted 74); "
        "priority high -> skip; "
        "skip none -> location_timezone"
    )


def test_format_normalization_audit_returns_empty_string_without_changes():
    note = _format_normalization_audit({
        "raw_fit_score": 85,
        "weighted_fit_score": 85,
        "normalized_fit_score": 85,
        "raw_apply_priority": "high",
        "normalized_apply_priority": "high",
        "raw_skip_reason": "none",
        "normalized_skip_reason": "none",
    })

    assert note == ""


def test_format_fit_category_maps_user_facing_labels():
    assert _format_fit_category("core_fit") == "Core fit"
    assert _format_fit_category("adjacent_stretch") == "Adjacent stretch"
    assert _format_fit_category("conditional_fit") == "Conditional fit"
    assert _format_fit_category("strategic_exception") == "Strategic exception"
    assert _format_fit_category("") == ""


# --- plain-text Telegram send ---------------------------------------------


@pytest.fixture
def telegram_requests(monkeypatch):
    """Fakes the HTTP layer; records every request the reporter makes."""
    requests: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True})

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return requests


@pytest.mark.anyio
async def test_plain_text_send_posts_the_text_without_a_parse_mode(monkeypatch, telegram_requests):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")

    await send_telegram_text("Job Radar - weekly run for my_profile*: boom_")

    assert len(telegram_requests) == 1
    request = telegram_requests[0]
    assert str(request.url) == "https://api.telegram.org/bottok/sendMessage"
    body = json.loads(request.content)
    assert body["chat_id"] == "42"
    assert body["text"] == "Job Radar - weekly run for my_profile*: boom_"
    assert "parse_mode" not in body


@pytest.mark.parametrize("missing", ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"])
@pytest.mark.anyio
async def test_plain_text_send_is_skipped_when_a_credential_is_missing(monkeypatch, telegram_requests, missing):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.delenv(missing)

    await send_telegram_text("hello")

    assert telegram_requests == []


@pytest.mark.anyio
async def test_plain_text_send_swallows_network_failures(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    real_client = httpx.AsyncClient

    def boom(request):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda *a, **k: real_client(*a, **{**k, "transport": httpx.MockTransport(boom)})
    )

    await send_telegram_text("hello")  # must not raise
