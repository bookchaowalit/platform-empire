# Linear mirror (`empire-linear-mirror`)

The Tasks API owns every task; Linear only shows a copy. The command is run by hand: it has no
schedule and no deployment. Without `--apply` it only reads and prints.

## Before the first run

| Variable | Value |
|---|---|
| `LINEAR_API_KEY` | a Linear personal API key, from the secret store; never on the command line |
| `EMPIRE_TASKS_API_URL` | as for [backlog-sync](backlog-sync.md) |
| `BACKLOG_SYNC_TOKEN` | the `backlog-sync` automation token (`tasks.task:read`, `tasks.task:write`) |
| `LINEAR_DENY_PROJECTS` | intake only, required: comma list of client delivery projects (name or id); set it to `""` only when there are none. An entry that matches no project stops the run |
| `LINEAR_TEAM_KEY` | the team for new issues, needed when the workspace has more than one |
| `LINEAR_ISSUE_CAP` | default 240 (the free plan allows 250): no issue is created that would make the count reach it |
| `LINEAR_MIRROR_TASK_URL` | the link back, with `{number}`; default is the Tasks API address of the task |

Exit 0: done (drift is only reported). Exit 1: an error, a rate limit, the cap or an unknown
status; what was already done stays, and the next run continues. Exit 2: configuration.

## Intake: move open Linear issues into the Tasks API once

```bash
empire-linear-mirror intake            # read the titles it would create
empire-linear-mirror intake --apply
```

One task per open issue, `linear/<issue id>`, tagged `source:linear`. A second run creates
nothing. Denied projects appear only as the count `denied`. Skipped and counted: issues that
already have a task (`has_task`; a task's own copy is one). `linear.copied_mirror` names an
issue that carries the `mirror-copy` line but belongs to no task, such as one made with
Linear's "make a copy": it is not imported; delete it or remove that line. A started state named
`Blocked` becomes `blocked`. Intake never changes an existing task and never writes to Linear.

Run one intake at a time. The Tasks API has no create-only write for an external identity, so
each identity is looked up right before it is written; a task made by another run between those
two calls would be overwritten with the issue's values. That run reports it as `linear.raced`:
check that task.

## Mirror: show tagged tasks in Linear

Add the tag `mirror:linear` to a task, then:

```bash
empire-linear-mirror mirror
empire-linear-mirror mirror --apply
```

Title, status and priority are copied, plus a link back. A team state named `Blocked` shows
`blocked`; without one it shows as started, and the description says `blocked`. Do not tag a
task whose title must not leave the Tasks API (client work).

Keep the last line of the description (`mirror-copy …`): it is how edits are noticed. Text
added above it in Linear stays.

### Drift

`linear.drift` means the copy was changed in Linear (title, status, priority, our `Copy of
task` line or the last line), or its issue was deleted. Nothing is written to that issue and nothing is read back into
the task. Either:

- keep the change: make it on the task, then run `mirror --apply`; or
- drop it: `mirror --apply --overwrite-drift` puts the task's values back on **every** drifted
  copy, so read the dry run first (`mirror --overwrite-drift`).

A deleted issue stays reported (`issue_deleted`) and is not made again while Linear still holds
its id; remove the tag from its task.

### A lost answer

The issue id of a copy is derived from the task id, and each run looks it up before creating,
so a create whose answer was lost is found, not sent twice. Intake uses the Tasks API's
external identity in the same way.

## Known limits

- **Intake window:** between the lookup and the write, another intake, or any writer that
  attaches the same identity to an existing task, is not seen: that task gets the issue's
  values. `linear.raced` is said only after the write has happened.
- **Editing during a run:** text added to a copy between the run's read and its update is lost.
  Linear has no conditional update (`issueUpdate` takes only the id and the new values), so run
  the mirror when nobody is editing the copies.
- **Cap:** only the issues the key can see are counted, so the key must see the whole workspace
  (every team, private ones too). The count is read once per run, so issues people create
  during the run are not seen: keep a margin under the plan's limit.
- **Imported tasks:** a task taken in by intake and changed in the Tasks API before it got the
  tag `mirror:linear` is drift on its first mirror run. Read the dry run, then use
  `--overwrite-drift`.

## Undo

- **Mirror:** remove the tag `mirror:linear` (the copy is then left alone), and cancel or delete
  the issue in Linear by hand. The command never deletes or archives an issue.
- **Intake:** archive the tasks tagged `source:linear` in the Tasks API
  (`POST /v1/tasks/{id}/archive`). Archived tasks still count as having a task, so their
  issues are not taken in again.
- **The key:** revoke it in Linear (Settings, API).
