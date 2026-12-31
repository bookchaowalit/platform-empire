"""Property tests: any input gets a proper answer, numbers never repeat, and the
authorization decision matches a plain model of the rules.

Hypothesis is derandomized, so CI and a desk run the same examples.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest
from conftest import add_member, create_workspace, delegate, new_id, use_workspace
from empire_authz import Request, Resource, authorize, enforce
from fastapi.testclient import TestClient
from graph_world import ISSUER, bearer, gkeys, gtoken, gworld  # noqa: F401  (fixtures)
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from tasks_api.app import create_app, next_occurrence, recurrence_step
from tasks_api.auth import TokenVerifier

from empire_platform import recurring

PROPERTY = settings(
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

# ── recurrence rules: free text typed by people ──────────────────────────

counts = st.one_of(
    st.integers(min_value=0, max_value=10**12).map(str),
    st.sampled_from(["9" * 5000, "999999999", "33333333"]),
)
rules = st.one_of(
    st.none(),
    st.text(max_size=40),
    st.builds(
        "every {} {}".format,
        counts,
        st.sampled_from(["d", "days", "w", "months", "month"]),
    ),
)


@settings(PROPERTY, max_examples=500)
@given(rules)
@example("every " + "9" * 5000 + " days")
def test_any_recurrence_rule_is_a_positive_step_or_no_rule(rule):
    step = recurrence_step(rule)
    assert step is None or step > timedelta(0)


@settings(PROPERTY, max_examples=300)
@given(
    rules,
    st.one_of(st.none(), st.dates()),
    st.dates(),
)
@example("every 999999999 days", date(2026, 1, 1), date(2026, 12, 31))
def test_the_next_occurrence_of_any_rule_never_crashes(rule, due, until):
    step = recurrence_step(rule)
    if step is None:
        return
    occurrence, next_due = next_occurrence({"due_date": due}, [], step, until)
    assert occurrence == 0
    assert next_due is None or isinstance(next_due, date)


@settings(PROPERTY, max_examples=300)
@given(rules, st.one_of(st.none(), st.dates().map(str)), st.dates())
@example("every " + "9" * 5000 + " days", "2026-01-01", date(2026, 12, 31))
@example("every 999999999 days", "2026-01-01", date(2026, 12, 31))
def test_the_daily_job_reads_any_stored_rule_without_crashing(rule, due, until):
    # One person's rule must not stop everybody's recurring tasks.
    parent = {"recurrence_rule": rule, "due_date": due}
    for _, day in recurring.preview_due_dates(parent, [], until):
        assert day <= until


@pytest.mark.parametrize("earlier", [0, 1])
@pytest.mark.parametrize(
    ("rule", "generated"),
    [("weekly", True), ("every 999999999 days", False), ("every 3000000 days", False)],
)
def test_an_undated_task_is_generated_only_when_its_interval_can_repeat(
    rule, generated, earlier
):
    until = date(2026, 12, 31)
    parent = {"recurrence_rule": rule, "due_date": None}
    undated = {"recurrence_occurrence": 1, "due_date": None, "completed_at": None}
    step = recurrence_step(rule)
    assert step is not None
    assert next_occurrence(parent, [undated] * earlier, step, until) == (
        earlier,
        until if generated else None,
    )
    assert recurring.preview_due_dates(parent, [(1, None, None)] * earlier, until) == (
        [(earlier + 1, until)] if generated else []
    )


# ── the API: any body, and what is read back ─────────────────────────────


@pytest.fixture(scope="module")
def client(cluster, gkeys):
    app = create_app(
        lambda: cluster.connect("tasks_api"), TokenVerifier(gkeys[1], ISSUER)
    )
    # A crash must show up as the 500 a caller would see.
    with TestClient(app, raise_server_exceptions=False) as tasks:
        yield tasks


words = st.text(max_size=30)
big = st.one_of(st.none(), st.integers(min_value=-5, max_value=2**70))
bodies = st.fixed_dictionaries(
    {"title": st.text(min_size=1, max_size=60)},
    optional={
        "description": st.one_of(st.none(), words),
        "status": st.sampled_from(
            ["todo", "in_progress", "done", "blocked", "cancelled"]
        ),
        "priority": st.integers(min_value=0, max_value=6),
        "project": words,
        "tags": st.lists(words, max_size=4),
        "due_date": st.one_of(st.none(), st.dates().map(str)),
        "notes": words,
        "estimated_minutes": big,
        "actual_minutes": big,
        "recurrence_rule": words,
    },
)


@settings(PROPERTY, max_examples=150)
@given(body=bodies)
@example(body={"title": "nul \x00 byte"})
@example(body={"title": "long job", "estimated_minutes": 2**31})
def test_any_new_task_is_stored_as_sent_or_refused(client, gworld, gtoken, body):
    headers = bearer(gtoken(gworld.owner, gworld.ws))
    made = client.post("/v1/tasks", json=body, headers=headers)
    assert made.status_code in (201, 422), made.text
    if made.status_code == 201:
        read = client.get(f"/v1/tasks/{made.json()['id']}", headers=headers).json()
        for key, value in body.items():
            assert read[key] == value, key


@settings(PROPERTY, max_examples=30)
@given(q=st.text(max_size=20))
@example(q="\x00")
def test_any_search_text_is_answered(client, gworld, gtoken, q):
    headers = bearer(gtoken(gworld.owner, gworld.ws))
    found = client.get("/v1/tasks", params={"q": q, "limit": 5}, headers=headers)
    assert found.status_code in (200, 422), found.text


@settings(PROPERTY, max_examples=20)
@given(steps=st.lists(st.sampled_from(["new", "bad", "delete-last"]), max_size=12))
def test_task_numbers_only_go_up_and_are_never_reused(
    client, cluster, gworld, gtoken, steps
):
    headers = bearer(gtoken(gworld.owner, gworld.ws))
    seen: list[int] = []
    last_id = None
    for step in steps:
        if step == "new":
            task = client.post("/v1/tasks", json={"title": "n"}, headers=headers).json()
            assert not seen or task["number"] > seen[-1]
            seen.append(task["number"])
            last_id = task["id"]
        elif step == "bad":
            refused = client.post(
                "/v1/tasks",
                json={"title": "n", "parent_task_id": str(uuid.uuid4())},
                headers=headers,
            )
            assert refused.status_code == 422
        elif last_id:
            with cluster.connect("postgres") as admin:
                admin.execute("DELETE FROM tasks.tasks WHERE id = %s", (last_id,))
            last_id = None


# ── authorization: the database rules against a model ────────────────────

ACTIONS = ["tasks.task:read", "tasks.task:write", "tasks.task:delete"]
some = st.sets(st.sampled_from(ACTIONS))


@settings(PROPERTY, max_examples=60)
@given(
    held=some,
    scopes=some.filter(bool),
    action=st.sampled_from(ACTIONS),
    needs_approval=st.booleans(),
    delegated=st.booleans(),
    revoked=st.booleans(),
    expired=st.booleans(),
    taken_away=some,
    approval=st.sampled_from(
        [None, "approved", "rejected", "other-resource", "expired"]
    ),
)
def test_the_decision_matches_the_model(
    cluster,
    held,
    scopes,
    action,
    needs_approval,
    delegated,
    revoked,
    expired,
    taken_away,
    approval,
):
    with cluster.connect("platform_api") as conn:
        ws = create_workspace(
            conn, f"prop-{uuid.uuid4().hex[:12]}", sorted(held | scopes)
        )
        agent = add_member(conn, ws, "agent", "agent")
        delegation = None
        if delegated:
            delegation = delegate(
                conn,
                ws,
                ws.owner,
                agent,
                sorted(scopes),
                timedelta(seconds=-1) if expired else timedelta(hours=1),
            )
            if revoked:
                conn.execute(
                    "UPDATE platform.delegations SET revoked_at = now() WHERE id = %s",
                    (delegation,),
                )
        # What the owner holds now; a delegation never outlives a permission taken away later.
        now_held = (held | scopes) - taken_away
        for permission in taken_away:
            conn.execute(
                "DELETE FROM platform.role_permissions WHERE workspace_id = %s AND permission = %s",
                (ws.id, permission),
            )
        if needs_approval:
            conn.execute(
                "INSERT INTO platform.policies (workspace_id, permission, requires_approval) VALUES (%s, %s, true)",
                (ws.id, action),
            )
        actor = agent if delegated else ws.owner
        resource = Resource("task", "task-1", ws.id)
        approval_id = None
        if approval:
            approval_id = new_id(conn)
            conn.execute(
                "INSERT INTO platform.approvals (id, workspace_id, requested_action, approver_identity_id,"
                " decision, decided_at, requester_identity_id, resource_type, resource_id, expires_at)"
                " VALUES (%s, %s, %s, %s, %s, now(), %s, 'task', %s, now() + %s)",
                (
                    approval_id,
                    ws.id,
                    action,
                    ws.owner,
                    "rejected" if approval == "rejected" else "approved",
                    actor,
                    "task-2" if approval == "other-resource" else "task-1",
                    timedelta(seconds=-1)
                    if approval == "expired"
                    else timedelta(hours=1),
                ),
            )
        use_workspace(conn, ws.id)
        request = Request(
            actor, ws.id, action, resource, delegation=delegation, approval=approval_id
        )

        if delegated:
            permitted = (
                not revoked and not expired and action in scopes and action in now_held
            )
        else:
            permitted = action in now_held
        if not permitted:
            expected = "deny"
        elif not needs_approval or approval == "approved":
            expected = "allow"
        else:
            expected = "deny" if approval == "rejected" else "require_approval"

        assert authorize(conn, request).decision == expected
        if expected == "allow":
            assert enforce(conn, request).decision == "allow"
            # An approval is spent once; without one the permission keeps working.
            again = authorize(conn, request).decision
            assert again == ("require_approval" if needs_approval else "allow")
        conn.rollback()
