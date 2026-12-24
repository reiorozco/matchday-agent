"""Tests for the global daily request cap (matchday_agent.usage + app wiring)."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from matchday_agent import app as app_module
from matchday_agent.usage import (
    DEFAULT_DAILY_REQUEST_CAP,
    resolve_daily_cap,
    seconds_until_utc_midnight,
    try_consume_daily_request,
)


class TestResolveDailyCap:
    def test_default_when_unset(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            assert resolve_daily_cap() == DEFAULT_DAILY_REQUEST_CAP

    def test_reads_env(self) -> None:
        with patch.dict(os.environ, {"DAILY_REQUEST_CAP": "50"}):
            assert resolve_daily_cap() == 50

    def test_zero_is_allowed_as_kill_switch(self) -> None:
        with patch.dict(os.environ, {"DAILY_REQUEST_CAP": "0"}):
            assert resolve_daily_cap() == 0

    @pytest.mark.parametrize("raw", ["-1", "abc", "1.5"])
    def test_invalid_values_fail_startup(self, raw: str) -> None:
        with (
            patch.dict(os.environ, {"DAILY_REQUEST_CAP": raw}),
            pytest.raises(RuntimeError, match="DAILY_REQUEST_CAP"),
        ):
            resolve_daily_cap()


class TestSecondsUntilUtcMidnight:
    def test_mid_day(self) -> None:
        now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
        assert seconds_until_utc_midnight(now) == 12 * 3600

    def test_never_zero(self) -> None:
        now = datetime(2026, 12, 24, 23, 59, 59, 999999, tzinfo=UTC)
        assert seconds_until_utc_midnight(now) >= 1


async def test_cap_zero_rejects_without_touching_db() -> None:
    with patch("matchday_agent.usage.get_pool", side_effect=AssertionError("no DB call")):
        assert await try_consume_daily_request(0) is False


def _app_with_cap_result(allowed: bool) -> FastAPI:
    """Minimal app reusing the real handler + guard, without the lifespan."""
    test_app = FastAPI()
    test_app.add_exception_handler(
        app_module.DailyCapExceededError, app_module._daily_cap_exceeded_handler
    )
    test_app.state.daily_cap = 10

    @test_app.post("/guarded")
    async def guarded(request: app_module.Request) -> dict[str, bool]:
        await app_module._enforce_daily_cap(request)
        return {"ok": True}

    async def fake_consume(cap: int) -> bool:
        assert cap == 10
        return allowed

    patcher = patch.object(app_module, "try_consume_daily_request", fake_consume)
    patcher.start()
    test_app.router.on_shutdown.append(patcher.stop)
    return test_app


def test_daily_cap_exceeded_returns_429_with_error_body() -> None:
    with TestClient(_app_with_cap_result(allowed=False)) as client:
        res = client.post("/guarded")
    assert res.status_code == 429
    assert "Daily request limit" in res.json()["error"]
    assert int(res.headers["Retry-After"]) >= 1


def test_under_daily_cap_passes_through() -> None:
    with TestClient(_app_with_cap_result(allowed=True)) as client:
        res = client.post("/guarded")
    assert res.status_code == 200
