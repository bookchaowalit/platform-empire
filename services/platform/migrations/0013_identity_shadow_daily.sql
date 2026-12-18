-- Daily counts of identity shadow outcomes, for the cutover gate (owner decision 2026-12-18:
-- 14 consecutive days with 0 decision mismatches and 0 identity errors; any auth/authz
-- problem restarts the count). Until now the outcomes lived only in tasks-api log lines.
--
-- One row per UTC day and outcome: a count, nothing else (no action, actor, workspace or
-- token). tasks-api keeps the counts in memory and adds them from its background worker
-- through platform.add_identity_shadow_counts; a write that fails is kept, retried and marked
-- 'write_failed' for its day, so a lost count can never make a day look clean. The worker
-- retries every 5 s even when idle and flushes once more on a clean shutdown. A process
-- adds 'started' when it starts and 'stopped' only when its final flush succeeds: a day with
-- more starts than clean stops had a crash, whose unflushed counts may be lost, so the daily
-- check does not count that day as clean.
-- platform_monitor reads the table. An operator records an auth/authz incident that should
-- restart the count with
--   SELECT platform.record_identity_shadow('incident');   -- as empire_migrator
CREATE TABLE platform.identity_shadow_daily (
    day date NOT NULL,
    outcome text NOT NULL CHECK (outcome IN (
        'match',             -- same decision and reason
        'mismatch',          -- a different decision or reason
        'shadow_error',      -- identity answered with a non-200 status (503 and the like)
        'unreachable',       -- timeout or connection error
        'invalid_response',  -- 200 without a decision
        'error',             -- the comparison itself failed
        'dropped',           -- tasks-api queue full, not compared
        'write_failed',      -- a counter write failed that day (counts may be late or missing)
        'started',           -- a tasks-api process started counting
        'stopped',           -- a tasks-api process stopped after a successful final flush
        'incident'           -- recorded by an operator: an auth/authz problem
    )),
    n bigint NOT NULL DEFAULT 0 CHECK (n >= 0),
    PRIMARY KEY (day, outcome)
);
ALTER TABLE platform.identity_shadow_daily ENABLE ROW LEVEL SECURITY;
ALTER TABLE platform.identity_shadow_daily FORCE ROW LEVEL SECURITY;
-- The rows hold no tenant data; the owner writes them only through the function below.
CREATE POLICY counter_write ON platform.identity_shadow_daily FOR ALL TO empire_migrator
    USING (true) WITH CHECK (true);

-- tasks-api: add a batch of counts kept in memory. Days older than 7 days or in the future
-- are refused (a count is late at most while the database was unreachable).
CREATE FUNCTION platform.add_identity_shadow_counts(p_day date, p_outcome text, p_n bigint)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    -- Only what the mirror itself emits; 'incident' is the operator's (record_identity_shadow).
    IF p_outcome IS NULL OR p_outcome NOT IN ('match', 'mismatch', 'shadow_error', 'unreachable',
            'invalid_response', 'error', 'dropped', 'write_failed', 'started', 'stopped') THEN
        RAISE EXCEPTION 'outcome not allowed' USING ERRCODE = 'check_violation';
    END IF;
    IF p_n IS NULL OR p_n <= 0 THEN
        RAISE EXCEPTION 'count must be positive' USING ERRCODE = 'check_violation';
    END IF;
    IF p_day IS NULL OR p_day > (now() AT TIME ZONE 'UTC')::date
       OR p_day < (now() AT TIME ZONE 'UTC')::date - 7 THEN
        RAISE EXCEPTION 'day out of range' USING ERRCODE = 'check_violation';
    END IF;
    INSERT INTO platform.identity_shadow_daily AS d (day, outcome, n)
    VALUES (p_day, p_outcome, p_n)
    ON CONFLICT (day, outcome) DO UPDATE SET n = d.n + EXCLUDED.n;
END
$$;
REVOKE ALL ON FUNCTION platform.add_identity_shadow_counts FROM PUBLIC;
GRANT EXECUTE ON FUNCTION platform.add_identity_shadow_counts TO tasks_api;

-- Operators: one count for today (owner only, not granted to any service role).
CREATE FUNCTION platform.record_identity_shadow(p_outcome text)
RETURNS void
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    INSERT INTO platform.identity_shadow_daily AS d (day, outcome, n)
    VALUES ((now() AT TIME ZONE 'UTC')::date, p_outcome, 1)
    ON CONFLICT (day, outcome) DO UPDATE SET n = d.n + 1
$$;
REVOKE ALL ON FUNCTION platform.record_identity_shadow FROM PUBLIC;

GRANT SELECT (day, outcome, n) ON platform.identity_shadow_daily TO platform_monitor;
CREATE POLICY monitor_read ON platform.identity_shadow_daily FOR SELECT TO platform_monitor USING (true);
