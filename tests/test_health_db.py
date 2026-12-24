"""GET /health/db: one real query for the keep-alive workflow, no error leaks."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from matchday_agent import app as app_module


def _client() -> TestClient:
    # No lifespan: the endpoint only needs the pool, which is mocked.
    return TestClient(app_module.app)


def test_ok_when_query_succeeds() -> None:
    with patch.object(app_module, "ping", AsyncMock(return_value=None)):
        res = _client().get("/health/db")
    assert res.status_code == 200
    assert res.json() == {"ok": True, "db": True}


def test_503_without_details_when_db_fails() -> None:
    boom = AsyncMock(side_effect=RuntimeError("password=hunter2 host=db.internal"))
    with patch.object(app_module, "ping", boom):
        res = _client().get("/health/db")
    assert res.status_code == 503
    assert res.json() == {"ok": False, "db": False}
    assert "hunter2" not in res.text
