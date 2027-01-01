# Refresh the MCP tools in a chat client

Use this when `main` has a changed `empire-mcp` tool but a client that reaches the local
`empire-mcp` through a tunnel still offers the old one. Example: the client demands `task_id`
for `tasks.get`, refuses `number`, and has no `tasks.get_many`.

First check which server the client uses. If it offers `list_cells`, `describe_cell` and
`call_cell`, it is connected to the Cloudflare Worker tool hub, and the steps below do not
change its tools: use the documentation of `bookchaowalit/platform-mcp-remote-worker`
(see [remote-mcp.md](remote-mcp.md)).

A change to `services/mcp/empire_mcp/server.py` reaches the client in three steps, and each
can be stale on its own:

1. the clone the local `empire-mcp` runs from;
2. the running `empire-mcp` process, which keeps the code it started with;
3. the client's saved copy of the tool list, which it can check arguments against before it
   sends a call. Restarting the server does not by itself change this copy.

## Find the stale step

| Look at | Stale when |
|---|---|
| `git log -1 -- services/mcp` in that clone | it is older than the same command on `main` |
| start time of the `empire-mcp` process | it is before the clone was updated |
| `tools/list` from the running server | a tool name, description or argument differs from `services/mcp/empire_mcp/server.py` on `main`; check the tool that changed (in the example: `tasks.get` has no `number`, or `tasks.get_many` is missing) |
| the tool list shown in the client | it differs from `tools/list` |

If the first three are right and only the client differs, refresh the client.

An argument error raised by the client before it sends the call is not a permission problem;
do not change scopes, grants or tokens for it. An answer from the API starts with a status:

- `401: unauthorized`: the token was not accepted.
- `403: forbidden`: the caller may not do this.
- `404: not_found`: the task does not exist, or the caller may not read it. `tasks.get` does
  not say which, so that it does not reveal tasks in other workspaces.

## Refresh

1. Update the clone to `main`. If `empire-mcp` was installed as a copy instead of from the
   source tree, install it again.
2. Restart `empire-mcp`, or the bridge that launches it. Restarting a tunnel that only
   forwards traffic leaves the old process running.
3. Before touching the client, check that the process start time is new and that `tools/list`
   matches the code in the clone.
4. The owner refreshes the connector in the client's settings. This needs the owner's login.
5. Start a new chat for the check.

## Check from the client

Run these in the client itself; passing tests here do not show that its copy is new.

| Call | Expected |
|---|---|
| `tasks.get` with the `number` of a known task | that task, with the UUID you expect |
| `tasks.get` with its `task_id` | the same task |
| `tasks.get_many` with that number and an unused one | `found`, then `not_found` |
| `tasks.get` with an unused number | `404: not_found` |

Do not widen a live identity to test isolation. Numbers are counted per workspace, so the
same number can exist in two of them. `tests/test_mcp.py` checks on a throwaway database that
a number only reaches the caller's own workspace:

```bash
.venv/bin/python -m pytest tests/test_mcp.py tests/test_tasks_lookup.py
```

## Check from OpenBot

A passing check in ChatGPT says nothing about OpenBot. The `empire-read` connection that every
bot has is a read-only relay to the Cloudflare Worker tool hub, not to the local `empire-mcp`,
so "Refresh" above does not change it. Chief of Staff also has the `empire` connection; see in
OpenBot, Apps, which server it points to, and check it on its own.

Check one connection at a time, in a new OpenBot chat. Chief of Staff can have both, so name
the connection in the request and look at which connection each tool call used. A call that
went through the other one, or where you cannot tell, is not a pass. The choice below depends
on the tools of the connection under test, not on the bot's whole list.

1. If the connection has `list_cells`, `describe_cell` and `call_cell`, ask the bot to call `describe_cell`
   for `tasks`, then read a known task by its `number` only, through `call_cell`. It must
   return the UUID you expect. If the cell offers no read by number, the fix belongs in
   `bookchaowalit/platform-mcp-remote-worker`.
2. If the connection has `tasks.get` instead, run the calls in "Check from the client".

Record for each client (ChatGPT, and each OpenBot connection) the date, the call and the
answer on the task that asked for the change. A client with no record has not been verified.

## Roll back

1. Put the clone back on the commit it ran before.
2. If `empire-mcp` was installed as a copy, install it again from that commit; otherwise the
   newer code keeps running.
3. Do steps 2 to 5 of "Refresh" again; `tools/list` must now match the earlier commit.
