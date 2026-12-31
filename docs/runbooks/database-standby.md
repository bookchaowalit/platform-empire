# A second database that can take over

Owner: platform operator. Moving the live services to another database is the owner's decision.

`empire-standby` keeps two databases of this repository: a primary that takes writes and a standby that is a
whole, checked copy and refuses writes. It was tried on 2026-12-31 with a copy of the data. **No live service
uses it yet**: tasks-api, tasks-publisher and the identity service still use the Neon project `empire-platform`.

| Database | Where | URLs in the secret store |
|---|---|---|
| primary (trial) | Railway service `empire-postgres`, project platform-empire | `/empire-platform EMPIRE_PG_RAILWAY_URLS` |
| standby (trial) | Neon project `empire-standby`, free plan | `/empire-platform EMPIRE_PG_NEON_URLS` |

Every command names the two variables, never a value:

```bash
secret run --from /empire-platform:EMPIRE_PG_RAILWAY_URLS,EMPIRE_PG_NEON_URLS -- \
  empire-standby status --source EMPIRE_PG_RAILWAY_URLS --target EMPIRE_PG_NEON_URLS
```

The Railway database is reached from outside through a TCP proxy on port 5432. When the proxy is made again it
gets another address: run `provision` again and store the new URLs (this gives every role a new password).

## Refresh the standby

`copy` takes about 25 to 30 seconds for 394,000 rows. It loads one snapshot in one transaction, compares every
table by row count and hash, and keeps nothing when one differs. `compare` says which tables differ now.
Apply new migrations to both databases first; `copy` refuses when they differ.

## Switch, both databases answer

1. `empire-standby switch --source <primary> --target <standby>`. The old primary stops taking writes, the last
   rows go over, then the standby takes writes. Nothing is lost. When it fails, the old primary takes writes again.
2. Point the services at the new primary (their `EMPIRE_DB_URL_*` and `IDENTITY_DATABASE_URL`) and redeploy them.
   Until then their writes fail; they cannot reach the wrong database.
3. Check `/readyz`, read a task and write one. Then `copy` the other way, so there is a standby again.

Going back is the same with the two names exchanged.

## Switch, the primary is down

1. `empire-standby switch --source <primary> --target <standby> --source-is-down`. It refuses while the primary
   answers. What was written after the last copy is not in the standby.
2. Point the services at the new primary, as above.
3. When the old primary answers again it still believes it leads. Look first at what it has that the new one does
   not (`compare`), then `empire-standby rejoin --source <new primary> --target <old primary>` and `copy`.
   That `copy` replaces the old primary's rows.

Both databases down: restore the nightly backup ([recovery.md](recovery.md)).

## Limits

- Switching is by hand. Nothing decides by itself that the primary is down.
- No timer copies yet. Until one runs, the standby is as old as the last `copy`.
- `sslmode=require` encrypts but does not check the server's certificate.
- The standby's free Neon plan has 100 CU-hours a month: an hourly copy uses about 18, a month as primary would
  use them up as before.
