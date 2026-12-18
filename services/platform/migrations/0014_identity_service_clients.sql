-- Service clients for platform-identity kept in the database (platform-identity
-- docs/SERVICE-CLIENTS.md, "Database registry"). IDENTITY_SERVICE_CLIENTS_JSON holds at most
-- 32 clients of 32 scopes and needs a redeploy per change; the 51 automations of the identity
-- cutover do not fit. identity-api reads the enabled rows every minute when
-- IDENTITY_SERVICE_CLIENTS_DB=on.
--
-- A row holds no secret: the entry is the public half of the client's key, its subject and
-- workspace, and the most audiences and scopes it may receive. identity validates every entry
-- again and skips a bad one. The owner writes rows as empire_migrator (identity's
-- scripts/service_client_sql.py prints the statement); identity_api only reads enabled rows.
CREATE TABLE platform.identity_service_clients (
    client_id text PRIMARY KEY CHECK (client_id ~ '^[a-z][a-z0-9-]{2,62}$'),
    entry jsonb NOT NULL CHECK (jsonb_typeof(entry) = 'object' AND octet_length(entry::text) <= 65536),
    enabled boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE platform.identity_service_clients ENABLE ROW LEVEL SECURITY;
ALTER TABLE platform.identity_service_clients FORCE ROW LEVEL SECURITY;
-- Not tenant data: the rows describe machine callers, not a workspace's records.
CREATE POLICY service_clients_owner ON platform.identity_service_clients FOR ALL TO empire_migrator
    USING (true) WITH CHECK (true);
CREATE POLICY service_clients_read ON platform.identity_service_clients FOR SELECT TO identity_api
    USING (enabled);
GRANT SELECT (client_id, entry, enabled) ON platform.identity_service_clients TO identity_api;
