-- matchday-agent — 002: global daily request counter (cost cap).
--
-- Backs DAILY_REQUEST_CAP in src/matchday_agent/usage.py: one row per UTC day,
-- incremented atomically per /chat and /chat/stream request. Persisted in
-- Postgres (not in memory) so Fly scale-to-zero restarts don't reset it.
-- See decisions.md § 9.1.
--
-- Apply with: supabase db query --remote=<ref> --yes -f db/migrations/002_daily_request_counts.sql
-- Idempotent: safe to re-run.

CREATE TABLE IF NOT EXISTS public.daily_request_counts (
    day   DATE    PRIMARY KEY,
    count INTEGER NOT NULL DEFAULT 0 CHECK (count >= 0)
);

-- Same defense-in-depth as 001: RLS on, only service_role gets a policy.
-- The backend connects as `postgres` (BYPASSRLS), so it is unaffected.
ALTER TABLE public.daily_request_counts ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "service_role_full_access" ON public.daily_request_counts;
CREATE POLICY "service_role_full_access" ON public.daily_request_counts
  FOR ALL TO service_role USING (true) WITH CHECK (true);
