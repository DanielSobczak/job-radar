import asyncio

import pytest

import api.background as bg
from api.background import _build_process_error_detail


def test_build_process_error_detail_includes_recent_output_tail():
    recent_output = [f"line {idx}" for idx in range(12)]

    detail = _build_process_error_detail(1, recent_output)

    assert detail.startswith("Pipeline exited with code 1")
    assert "Last output:" in detail
    assert "line 3" not in detail
    assert "line 4" in detail
    assert "line 11" in detail


def test_a_failed_spawn_leaves_no_running_run_behind(monkeypatch):
    async def cannot_spawn(*args, **kwargs):
        raise OSError("cannot spawn")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", cannot_spawn)

    with pytest.raises(OSError):
        asyncio.run(bg.launch_pipeline(profile="spawn_fail", sources=["local"]))

    assert bg.get_active("spawn_fail") is None
    assert not any(run["status"] == "running" for run in bg._runs.values())
