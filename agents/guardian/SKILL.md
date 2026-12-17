---
name: guardian
description: >
  VPS backup + disaster-recovery daemon. Auto-discovers every meaningful docker volume on a
  host (app data + PaaS control-plane), tars each, keeps ONE local copy, and pushes to a PRIVATE
  Backblaze B2 bucket with rolling 3-daily + 3-weekly retention per volume. Reports to WhatsApp.
  Companion restore tool rebuilds all volumes on a fresh machine from B2. Use to set up / operate
  automated container backups across VPSs (Coolify, Dokploy, plain docker) or to recover one.
---

# guardian agent

Cron-driven backup for any docker VPS, plus one-command disaster recovery. Self-contained:
needs only `python3 + boto3 + docker` on the box — no repo checkout, no `uv`.

Shares the **PRIVATE** B2 bucket of the `bucket` agent (`B2_PRIVATE_*` → your private bucket).
The bucket is private by design; these are archival backups, never browser-served.

## Files

| File | Role |
|------|------|
| `backup_guardian.py` | the backup run (cron calls `guardian-backup run`) |
| `restore_guardian.py` | disaster recovery (`guardian-restore …`) |
| `install_guardian.sh` | deploy to a VPS: copies scripts, installs boto3, writes config, schedules cron |
| `config.example.json` | shape of `/etc/guardian/config.json` |
| `DISASTER-RECOVERY.md` | runbook to rebuild a dead VPS from B2 |

## What it backs up

`docker volume ls` minus `exclude_patterns` (default: anonymous 64-hex volumes + anything
matching `redis` — caches are ephemeral). Everything else is captured: app uploads, every
postgres/pg volume, **and the PaaS control-plane** (`coolify-db`, `dokploy-postgres`) so a VPS
can be rebuilt end-to-end.

Two opt-in extras, both off by default:

- `"pg_dump": true` → a **logical** `pg_dumpall` of every running Postgres container
  (images matching `pg_image_pattern`; skip some with `pg_dump_exclude` regexes). Runs through
  `docker exec` on the local socket, so no DB password is needed or logged. Stored as
  `guardian/<host>/_pgdump_<compose project_service>/daily/<YYYYMMDD>.sql.gz`. Only counted
  when `pg_dumpall` exits 0 **and** its own completion trailer is in the file.
- `"include_paths": ["/opt/backups/app", …]` → host directories that are not docker volumes
  (bind mounts, dumps written by a host timer). Stored as `_path_<slug>` `.tar.gz`. Without this,
  anything outside a volume never leaves the machine.

Both follow the same daily/weekly retention and appear in `LATEST.json`.

## Retention

- **Local**: newest `local_keep` backup folders (default **1**) under `backup_dir`.
- **B2** per volume: `guardian/<host>/<volume>/daily/<YYYYMMDD>.tar.gz` (keep 3) and, on
  `weekly_weekday` (default Saturday), a copy under `…/weekly/<YYYYMMDD>.tar.gz` (keep 3).
- A `guardian/<host>/LATEST.json` manifest records the current key per volume — restore reads it.

## Operate

```bash
guardian-backup check     # docker + B2 reachable?
guardian-backup list      # which volumes WOULD be backed up
guardian-backup run       # do a backup now (what cron runs)
guardian-backup test      # WhatsApp test ping
guardian-backup stats     # local + B2 inventory

guardian-restore list                          # hosts/volumes/dates in B2
guardian-restore restore --host coolify --all  # rebuild every volume from latest
guardian-restore restore --host coolify --volume foo_pg-data --when weekly:20260621 --force
guardian-restore verify --host coolify         # restore drill: newest copy of every entry opens?
guardian-restore verify --host coolify --max-gb 2   # same, skipping copies above 2 GB
```

`verify` downloads to a temp dir and reads every archive end to end (tar listing, gzip stream,
`pg_dumpall` trailer); it never touches docker volumes, so it is safe on the live server, e.g.
from a weekly timer. It exits non-zero on any failure.

## Install on a VPS

```bash
GUARDIAN_HOST_LABEL=coolify \
B2_KEY_ID=… B2_APPLICATION_KEY=… B2_BUCKET=<your-private-bucket> B2_REGION=us-east-005 \
WA_API_URL=https://<your-evolution-host> WA_INSTANCE=<instance> WA_API_KEY=… WA_NUMBER=55… \
bash install_guardian.sh
```

Each VPS needs a **unique** `GUARDIAN_HOST_LABEL` (keys are namespaced by it in the shared bucket).

## Gotchas

- Postgres volumes are tarred live (crash-consistent snapshot). Fine for restore in practice; for a
  guaranteed-clean copy turn on `pg_dump` (above). Restore a dump with
  `guardian-restore get --host H --volume _pgdump_<name> --dest d.sql.gz` then
  `gunzip -c d.sql.gz | docker exec -i <pg-container> psql -U postgres`.
- `restore --all` restores docker volumes only; `_pgdump_*` / `_path_*` entries are fetched with
  `get` and applied by hand.
- Dokploy volume names carry a random `compose-<rand>_` prefix that changes on redeploy → the B2
  key path changes and the old one ages out. Restore always uses the current `LATEST.json`.
- `--force` on restore **wipes** the target volume before extracting. Without it, existing volumes
  are skipped.
- See [[b2-private-bucket]] for creds; pairs with the `bucket` agent.
