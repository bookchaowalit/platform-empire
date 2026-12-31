# A second database that can take over

Owner: platform operator. Moving the live services to another database is the owner's decision.

`empire-standby` keeps two databases of this repository: a primary that takes writes and a standby that is a
whole, checked copy and refuses writes. The live services (tasks-api, tasks-publisher, token-rotate and the
identity service) use the primary since 2026-12-31 10:10 Bangkok time. The Neon project `empire-platform`, which
they used before, is kept as it was when its free hours ran out.

| Database | Where | URLs in the secret store |
|---|---|---|
| primary | Railway service `empire-postgres`, project platform-empire | `/empire-platform EMPIRE_PG_RAILWAY_URLS` |
| standby | Neon project `empire-standby`, free plan | `/empire-platform EMPIRE_PG_NEON_URLS` |

Every command names the two variables, never a value:

```bash
secret run --from /empire-platform:EMPIRE_PG_RAILWAY_URLS,EMPIRE_PG_NEON_URLS -- \
  empire-standby status --source EMPIRE_PG_RAILWAY_URLS --target EMPIRE_PG_NEON_URLS
```

The three services in the project platform-empire reach the Railway database over the private network
(`empire-postgres.railway.internal`); the identity service, the nightly backup and the hourly copy come from
outside through a TCP proxy on port 5432. When the proxy is made again it
gets another address: run `provision` again and store the new URLs (this gives every role a new password, the
backup login too). When it stops half-way, the passwords it may have set are in the `--out` file with `.new`.
Every consumer then needs its new URL and a redeploy, those on the private network too: the variables
`EMPIRE_DB_URL_*` of the three services, `IDENTITY_DATABASE_URL`, `BACKUP_URL_EMPIRE` and
`EMPIRE_PG_RAILWAY_URLS` in the secret store. `provision` needs the SQL files: run it from a checkout.

## Refresh the standby

`copy` takes about 25 to 30 seconds for 394,000 rows. It loads one snapshot in one transaction, compares every
table by row count and hash, and keeps nothing when one differs. `compare` says which tables differ now.
Apply new migrations to both databases first; `copy` refuses when they differ. The standby takes migrations
although it refuses every other write.

A timer on WSL runs `copy` every hour (`empire-standby-copy.timer`, unit files in the hub repository). After a
switch the primary is the other database: exchange the two names in that unit, or every copy is refused.

## Switch, both databases answer

1. `empire-standby switch --source <primary> --target <standby>`. The old primary stops taking writes, the last
   rows go over, then the standby takes writes. Nothing is lost. When it fails, the old primary takes writes again.
   When it says that it is not known which database leads, run `status`: if both are standbys, let the old
   primary (it has the newest rows) back in with
   `switch --source <standby> --target <old primary> --source-is-down --services-are-stopped`.
2. Point the services at the new primary (their `EMPIRE_DB_URL_*` and `IDENTITY_DATABASE_URL`) and redeploy them.
   Until then their writes fail; they cannot reach the wrong database. Do the same for the nightly backup
   (`BACKUP_URL_EMPIRE` of `ops-backups/db-backup`): on Railway its login is `db_backup` (`provision` makes it), on Neon the migrator,
   which bypasses row-level security. The next morning check that the new dump is there.
3. Check `/readyz`, read a task and write one. Then `copy` the other way, so there is a standby again.

Going back is the same with the two names exchanged.

## Switch, the primary is down

1. Stop every service that writes to the primary (tasks-api, tasks-publisher, token-rotate, identity-api), and
   start them again only after step 3. That you cannot reach it, or that they show errors now, does not count: the
   private network can come back while the public proxy stays away.
2. `empire-standby switch --source <primary> --target <standby> --source-is-down --services-are-stopped`. It
   refuses while the primary answers or turns a login away. What was written after the last copy is not in the
   standby. See first how old that copy is: `empire-standby status`, the standby's `at` is the time of its last
   whole copy. An hour is the aim, not a promise. When the command breaks off, run `status` before anything else:
   if the standby is `primary` with a higher epoch, it did take over, so go on with step 3.
3. Point the services and the nightly backup at the new primary, as above.
4. When the old primary answers again it still believes it leads. Look first at what it has that the new one does
   not (`compare`), then `empire-standby rejoin --source <new primary> --target <old primary>` and `copy`.
   That `copy` replaces the old primary's rows.

Both databases down: restore the nightly backup ([recovery.md](recovery.md)).

## Limits

- Switching is by hand. Nothing decides by itself that the primary is down.
- The standby is as old as the last hourly `copy`.
- `sslmode=require` encrypts but does not check the server's certificate.
- The standby's free Neon plan has 100 CU-hours a month: an hourly copy uses about 18, a month as primary would
  use them up as before.
