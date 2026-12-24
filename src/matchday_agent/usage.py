"""Global daily request cap for the public, unauthenticated chat endpoints.

slowapi limits each client IP (20/minute), but nothing stopped many IPs from
draining the LLM provider quota together. This adds one shared counter per UTC
day, persisted in Postgres (`public.daily_request_counts`, see
db/migrations/002_daily_request_counts.sql) so it survives Fly scale-to-zero
restarts and is shared across machines. See decisions.md § 9.1.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

from matchday_agent.rag.store import get_pool

DEFAULT_DAILY_REQUEST_CAP = 200

# Increment today's row only while it is below the cap. When the cap is reached
# the ON CONFLICT ... WHERE clause skips the update and RETURNING yields no row,
# so the counter never grows past the cap and the check is atomic under
# concurrent requests.
_CONSUME_SQL = """
    INSERT INTO public.daily_request_counts AS c (day, count)
    VALUES ((NOW() AT TIME ZONE 'UTC')::date, 1)
    ON CONFLICT (day) DO UPDATE SET count = c.count + 1
    WHERE c.count < %s
    RETURNING c.count
"""


def resolve_daily_cap() -> int:
    """Read DAILY_REQUEST_CAP from the environment (default 200).

    0 blocks every chat request (kill switch). Negative or non-integer values
    are a configuration error and fail startup.
    """
    raw = os.environ.get("DAILY_REQUEST_CAP", "").strip()
    if not raw:
        return DEFAULT_DAILY_REQUEST_CAP
    try:
        cap = int(raw)
    except ValueError as e:
        raise RuntimeError(f"DAILY_REQUEST_CAP must be an integer, got {raw!r}.") from e
    if cap < 0:
        raise RuntimeError(f"DAILY_REQUEST_CAP must be >= 0, got {cap}.")
    return cap


def seconds_until_utc_midnight(now: datetime | None = None) -> int:
    """Seconds left until the counter resets (next UTC midnight), at least 1."""
    current = now or datetime.now(UTC)
    tomorrow = (current + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - current).total_seconds()))


async def try_consume_daily_request(cap: int) -> bool:
    """Count one request against today's cap. Returns False if the cap is reached."""
    if cap <= 0:
        return False
    pool = await get_pool()
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(_CONSUME_SQL, (cap,))
        row = await cur.fetchone()
    return row is not None
