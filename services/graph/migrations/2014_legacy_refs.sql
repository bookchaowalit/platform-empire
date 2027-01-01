-- Task links name their target `empire:goals:goal:legacy-7` (platform-ops-cli's task client, and the 2026-10 import), but
-- the cells publish the same record as `empire:goals:goal:7`: an imported row keeps its old id as its id. Nothing mapped
-- one to the other, so graph.resolve() returned the old form unchanged, the edge pointed at a node that does not exist,
-- and graph.neighbors() left it out from both sides. A context is also published as `portfolio-context`.
--
-- Each such node now gets an alias for the old form, through the table resolve() and neighbors() already use: one trigger
-- for nodes to come, one insert for the nodes there are. No node or edge is changed.
-- Undo: drop the trigger and the two functions, then delete the aliases whose alias_urn matches ':legacy-[0-9]+$'.

CREATE FUNCTION graph.legacy_ref(p_urn text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT 'empire:' || CASE m[1] WHEN 'projects:portfolio-context' THEN 'projects:context' ELSE m[1] END || ':legacy-' || m[2]
    FROM regexp_match(p_urn, '^empire:(goals:goal|projects:project|projects:portfolio-context|roles-skills:skill):([0-9]+)$') m
    WHERE m IS NOT NULL
$$;

CREATE FUNCTION graph.alias_legacy_ref() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO graph.aliases (alias_urn, workspace_id, urn)
    SELECT graph.legacy_ref(NEW.urn), NEW.workspace_id, NEW.urn WHERE graph.legacy_ref(NEW.urn) IS NOT NULL
    ON CONFLICT (alias_urn) DO NOTHING;
    RETURN NULL;
END
$$;

GRANT EXECUTE ON FUNCTION graph.legacy_ref(text), graph.alias_legacy_ref() TO graph_api;

CREATE TRIGGER nodes_alias_legacy_ref AFTER INSERT ON graph.nodes
    FOR EACH ROW EXECUTE FUNCTION graph.alias_legacy_ref();

-- The migrator owns both tables: with FORCE lifted inside this transaction it sees the rows of every workspace (as 0011).
ALTER TABLE graph.nodes NO FORCE ROW LEVEL SECURITY;
ALTER TABLE graph.aliases NO FORCE ROW LEVEL SECURITY;
INSERT INTO graph.aliases (alias_urn, workspace_id, urn)
SELECT graph.legacy_ref(n.urn), n.workspace_id, n.urn FROM graph.nodes n WHERE graph.legacy_ref(n.urn) IS NOT NULL
ON CONFLICT (alias_urn) DO NOTHING;
ALTER TABLE graph.aliases FORCE ROW LEVEL SECURITY;
ALTER TABLE graph.nodes FORCE ROW LEVEL SECURITY;
