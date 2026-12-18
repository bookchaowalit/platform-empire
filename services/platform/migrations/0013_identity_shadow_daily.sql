-- Daily counts of identity shadow outcomes, for the cutover gate (owner decision 2026-12-18:
-- 14 consecutive days with 0 decision mismatches and 0 identity errors; any auth/authz
-- problem restarts the count). Until now the outcomes lived only in tasks-api log lines.
--
-- One row per UTC day and outcome: a count, nothing else (no action, actor, workspace or
-- token). tasks-api adds to it through platform.record_identity_shadow; platform_monitor
-- reads it. An operator records an auth/authz incident that should restart the count with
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
GRANT EXECUTE ON FUNCTION platform.record_identity_shadow TO tasks_api;

GRANT SELECT (day, outcome, n) ON platform.identity_shadow_daily TO platform_monitor;
CREATE POLICY monitor_read ON platform.identity_shadow_daily FOR SELECT TO platform_monitor USING (true);
