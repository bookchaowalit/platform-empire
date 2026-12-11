-- Approvals bind to one request and are spent once (audit 2026-12-09, platform-empire P2).
--
-- Until now platform.authorize accepted any approval in the workspace whose id and requested_action
-- matched, so one approved row (say, to delete one task) let any caller with the permission act on
-- any record, any number of times. An approval now names who may use it (the acting identity), the
-- exact resource, and when it stops counting, and the transaction that performs the action
-- (p_lock = true) marks it consumed, atomically with the action: a rolled-back action leaves it unspent.
--
-- Rows made before this migration have no binding and no expiry, so they no longer authorize anything
-- (fail closed). Grant a fresh approval with every column filled in.
ALTER TABLE platform.approvals
    ADD COLUMN requester_identity_id uuid REFERENCES platform.identities (id),
    ADD COLUMN resource_type         text,
    ADD COLUMN resource_id           text,
    ADD COLUMN expires_at            timestamptz,
    ADD COLUMN consumed_at           timestamptz;

CREATE OR REPLACE FUNCTION platform.authorize(
    p_actor             uuid,
    p_workspace         uuid,
    p_action            text,
    p_resource_type     text,
    p_resource_id       text,
    p_resource_workspace uuid,
    p_delegation        uuid DEFAULT NULL,
    p_on_behalf_of      uuid DEFAULT NULL,
    p_approval          uuid DEFAULT NULL,
    p_channel           text DEFAULT 'api',
    p_lock              boolean DEFAULT false
) RETURNS TABLE (decision text, reason text, decision_id uuid)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_decision text := 'deny';
    v_reason   text := 'no_permission';
    v_id       uuid;
    v_policy   boolean;
    v_approval text;
    v_grantor  uuid;
BEGIN
    -- The workspace in the request must be the one this transaction is bound to.
    IF platform.current_workspace() IS NULL OR p_workspace IS DISTINCT FROM platform.current_workspace() THEN
        RETURN QUERY SELECT 'deny'::text, 'workspace_mismatch'::text, NULL::uuid;
        RETURN;
    END IF;

    IF p_actor IS NULL OR p_resource_type IS NULL OR p_resource_id IS NULL
       OR p_action IS NULL OR p_action !~ '^[a-z][a-z0-9-]*\.[a-z][a-z0-9-]*:(read|write|delete|approve|admin)$'
       OR p_channel IS NULL OR p_channel NOT IN ('api', 'mcp', 'workflow', 'cli', 'event') THEN
        v_reason := 'invalid_request';
    ELSIF p_resource_workspace IS DISTINCT FROM p_workspace THEN
        -- Same answer as a resource that does not exist, so nothing leaks.
        v_reason := 'resource_not_found';
    ELSE
        IF p_lock THEN
            PERFORM 1 FROM platform.memberships
            WHERE workspace_id = p_workspace AND identity_id = p_actor FOR SHARE;
        END IF;

        IF p_delegation IS NOT NULL THEN
            SELECT d.grantor_identity_id INTO v_grantor
            FROM platform.delegations d
            WHERE d.id = p_delegation AND d.grantee_identity_id = p_actor
              AND d.revoked_at IS NULL AND d.expires_at > now();
            IF p_lock AND v_grantor IS NOT NULL THEN
                PERFORM 1 FROM platform.delegations WHERE id = p_delegation FOR SHARE;
                PERFORM 1 FROM platform.memberships
                WHERE workspace_id = p_workspace AND identity_id = v_grantor FOR SHARE;
            END IF;
            IF v_grantor IS NULL OR (p_on_behalf_of IS NOT NULL AND p_on_behalf_of <> v_grantor) THEN
                v_reason := 'delegation_invalid';
            ELSIF platform.has_permission(p_actor, p_action, p_delegation) THEN
                v_decision := 'allow';
            END IF;
        ELSIF p_on_behalf_of IS NOT NULL AND p_on_behalf_of <> p_actor THEN
            v_reason := 'delegation_invalid';
        ELSIF platform.has_permission(p_actor, p_action) THEN
            v_decision := 'allow';
        END IF;

        IF v_decision = 'allow' THEN
            v_reason := 'allowed';
            SELECT requires_approval INTO v_policy
            FROM platform.policies WHERE workspace_id = p_workspace AND permission = p_action;
            IF coalesce(v_policy, false) THEN
                IF p_lock THEN
                    -- Lock before reading, so two actions cannot both spend one approval.
                    PERFORM 1 FROM platform.approvals WHERE id = p_approval FOR UPDATE;
                END IF;
                -- Only an approval for this actor, action and resource, unexpired and unspent, counts.
                SELECT a.decision INTO v_approval
                FROM platform.approvals a
                WHERE a.id = p_approval AND a.requested_action = p_action
                  AND a.requester_identity_id = p_actor
                  AND a.resource_type = p_resource_type AND a.resource_id = p_resource_id
                  AND a.expires_at > now() AND a.consumed_at IS NULL;
                IF v_approval = 'approved' THEN
                    v_reason := 'allowed_with_approval';
                    IF p_lock THEN
                        -- Spent with the action: it commits or rolls back together with it.
                        UPDATE platform.approvals SET consumed_at = now() WHERE id = p_approval;
                    END IF;
                ELSIF v_approval = 'rejected' THEN
                    v_decision := 'deny';
                    v_reason := 'approval_rejected';
                ELSE
                    v_decision := 'require_approval';
                    v_reason := 'approval_required';
                END IF;
            END IF;
        END IF;
    END IF;

    INSERT INTO platform.authorization_decisions (
        workspace_id, actor_identity_id, action, resource_type, resource_id, delegation_id,
        on_behalf_of, approval_id, channel, decision, reason, locked)
    VALUES (
        p_workspace, coalesce(p_actor, '00000000-0000-0000-0000-000000000000'), coalesce(p_action, ''),
        coalesce(p_resource_type, ''), coalesce(p_resource_id, ''), p_delegation, p_on_behalf_of,
        p_approval, coalesce(p_channel, ''), v_decision, v_reason, p_lock)
    RETURNING id INTO v_id;

    RETURN QUERY SELECT v_decision, v_reason, v_id;
END
$$;
