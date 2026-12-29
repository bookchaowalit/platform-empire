# The database runs out of compute hours

Owner: platform operator. Moving to a paid Neon plan is the owner's decision.

Neon project `empire-platform` holds the tasks and the permissions every cell asks for. On the free plan
it gets 100 CU-hours a month: 400 hours awake at 0.25 CU, about 13 a day. When they are used up the
database stops until the 1st of the next month, 00:00 UTC, and every cell answers 503. That happened on
2026-10-28, and on 2026-12-24 the project was four days from it again.

It sleeps by itself 5 minutes after the last query (fixed on the free plan). So the hours go to whatever
asks more often than every 5 minutes, however small the query.

## How you hear about it

The daily `cloud-cost-check` (platform-cloud-api) projects each free project to the end of the month and
fails with `neon:empire-platform used 81 of 100 CU-hours and stops around 2026-12-30`.

## Find what keeps it awake

1. **Does it sleep at all?** In the Neon console, open the project, Monitoring, or read its operations: `suspend_compute`
   should appear many times a day. If the project is active now and has none for days, something asks all the time. Note when the last one was.
2. **What changed then?** Compare that moment with the deployments of tasks-api, the identity service and the cells.
3. **Is something failing in a loop?** Read twice, a minute apart:

   ```sql
   SELECT xact_commit, xact_rollback FROM pg_stat_database WHERE datname = 'empire';
   ```

   Reads roll back too, so a rising count alone proves nothing. A count that rises while no requests come in
   points to a retry loop. Look for the first warning in the tasks-api log or the exception in Sentry: a loop may
   log only its first failure (`identity_shadow record_failed`), not every retry. In December it was
   one every 5 seconds: tasks-api wrote to a table whose migration was not applied (fixed in
   [pull request 70](https://github.com/bookchaowalit/platform-empire/pull/70)).
4. **Is a transaction left open?** A session that is `idle in transaction` keeps the database awake without new
   queries. Look for old ones:

   ```sql
   SELECT pid, usename, state, xact_start FROM pg_stat_activity
   WHERE datname = 'empire' AND xact_start < now() - interval '5 minutes';
   ```
5. **Who asks on a schedule?** Look at the times of the requests in the tasks-api log, without `/health` (it does
   not touch the database). Jobs that run at different minutes keep it awake between them. Some jobs
   connect without tasks-api, such as `tasks-publisher` on Railway (hourly, at :05), and the identity service has its own log.

Reading the database wakes it too: do not leave a console or a dashboard refreshing.

## Bring the use down

- Fix the loop, deploy, and check that `suspend_compute` comes back within 10 minutes of quiet.
- Let the scheduled jobs share a minute. On WSL these run together at :02 of their slot: `agent-tasks-wake`,
  `openbot-mirror`, `paperclip-task-sync`, `agent-runs-publish` and `decision-desk`. A new job that reads tasks
  belongs in the same minute.
- For the rest of a month that will not last, run them every 20 minutes with a systemd drop-in
  (`~/.config/systemd/user/<timer>.d/*.conf` with an empty `OnCalendar=` line, then the new one;
  keep each job's own second, since `agent-tasks-wake` and `agent-tasks` share a lock), and
  remove it on the 1st. After adding and after removing it run `systemctl --user daemon-reload`, restart the
  timers, and check the next times with `systemctl --user list-timers`.

Then check that it lasts. Awake hours left = (100 minus the CU-hours used) times 4. One wake-up costs at least
5 minutes, so jobs every 20 minutes alone take 6 awake hours (1.5 CU-hours) a day, before any other traffic.
Compare that at once with the days left and with the latest daily use; if either says it stops before the 1st,
tell the owner now. Measure again a day later.

## When it has stopped

- Restarting services does not help. tasks-api `/health` still answers 200; anything that reads a task or a
  permission answers 503.
- The owner chooses: wait for the 1st, or move the Neon organization to a paid plan (billed by use, starts at once).
- Do not move the data to another project in a hurry: the roles, the grants and every service's database
  address would have to move with it.
