#!/usr/bin/env python3
"""Guardian — VPS backup daemon (cron-driven).

Backs up EVERY meaningful docker volume on the host (app data + PaaS control-plane),
keeps ONE local copy, and pushes each volume to a PRIVATE Backblaze B2 bucket with a
rolling 3-daily + 3-weekly retention. Sends a WhatsApp report when done.

Self-contained: only needs python3 + boto3 + docker. Config lives in
/etc/guardian/config.json (see config.example.json). No repo / uv dependency, so it
survives on a bare VPS via cron.

Optional extras (off by default, see config.example.json):
  - pg_dump: true      -> also a LOGICAL dump (pg_dumpall) of every running Postgres
                          container. The volume tar is taken live, so it is only
                          crash-consistent; the dump is the guaranteed-clean copy.
  - include_paths: [...] -> host directories (bind mounts, /opt/backups...) that are not
                          docker volumes and would otherwise never leave the machine.
Both land next to the volumes as `_pgdump_<name>` / `_path_<name>` (a leading "_" cannot
clash with a docker volume name) and follow the same daily/weekly retention.

Companion: restore_guardian.py rebuilds volumes from B2 on a fresh machine (DR) and
`verify`s that the newest copies really open (restore drill without touching volumes).

  backup_guardian.py            # run a backup (what cron calls)
  backup_guardian.py test       # send a WhatsApp test message
  backup_guardian.py list       # show resolved config + volumes that WOULD be backed up
  backup_guardian.py check      # B2 connectivity + docker reachability
  backup_guardian.py stats      # local + B2 backup inventory
"""
from __future__ import annotations
import json, os, re, shutil, subprocess, sys, time
from datetime import datetime, timedelta, timezone

CONFIG_PATH = os.environ.get("GUARDIAN_CONFIG", "/etc/guardian/config.json")

for _s in (sys.stdout, sys.stderr):
    try: _s.reconfigure(encoding="utf-8")
    except Exception: pass


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def load_config() -> dict:
    if not os.path.exists(CONFIG_PATH):
        sys.exit(f"Missing config: {CONFIG_PATH}")
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.setdefault("backup_dir", "/root/backups")
    cfg.setdefault("local_keep", 1)
    cfg.setdefault("exclude_patterns", [r"^[0-9a-f]{64}$", "redis"])
    cfg.setdefault("weekly_weekday", 5)          # Mon=0 .. Sun=6 ; Saturday=5
    cfg.setdefault("b2_daily_keep", 3)
    cfg.setdefault("b2_weekly_keep", 3)
    cfg.setdefault("tar_timeout", 1800)
    # Paths skipped inside every volume tar (busybox --exclude globs). Throwaway browser profiles
    # (Puppeteer/Chrome) churn while a render runs: tar then fails on files deleted mid-read.
    cfg.setdefault("tar_excludes", ["puppeteer_dev_chrome_profile-*"])
    # Objects bigger than this are NOT weekly-copied server-side (see b2_weekly_snapshot).
    cfg.setdefault("weekly_copy_max_bytes", 512 * 1024 * 1024)
    # Lifecycle safety net: how long a superseded (noncurrent) version may survive.
    cfg.setdefault("b2_noncurrent_days", 7)
    # Regenerable volumes (build/package caches): never backed up, and their old B2
    # copies are dropped entirely (see b2_prune_gone).
    cfg.setdefault("cache_patterns", [r"^buildx_buildkit_", r"cache$", r"maven-cache", r"hfcache"])
    # A volume no longer backed up keeps only its newest B2 copy once its last copy is
    # older than this — before, removed volumes kept all daily+weekly copies forever.
    cfg.setdefault("gone_keep_days", 14)
    # Host directories (not docker volumes) to tar like a volume. Absolute paths only.
    cfg.setdefault("include_paths", [])
    # Logical Postgres dumps (pg_dumpall through `docker exec`, local socket, no password
    # needed in the official image). Off until the operator turns it on per host.
    cfg.setdefault("pg_dump", False)
    cfg.setdefault("pg_image_pattern", r"(^|/)(postgres|postgis|pgvector|timescaledb)[^/]*(:|$)")
    cfg.setdefault("pg_dump_exclude", [])
    cfg.setdefault("pg_dump_timeout", 1800)
    if not cfg.get("host_label"):
        sys.exit("config.host_label is required (e.g. 'coolify' / 'oracle')")
    b2 = cfg.get("b2", {})
    if not b2.get("endpoint") and b2.get("region"):
        b2["endpoint"] = f"https://s3.{b2['region']}.backblazeb2.com"
    # Transport tuning — see b2_client() for why the botocore defaults burn money here.
    b2.setdefault("connect_timeout", 30)
    b2.setdefault("read_timeout", 900)
    b2.setdefault("max_attempts", 3)
    cfg["b2"] = b2
    return cfg


# ----------------------------------------------------------------------------- B2
def b2_client(b2: dict):
    """boto3 S3 client tuned for B2.

    The botocore defaults are actively harmful here: read_timeout=60s is far below the
    time B2 needs to finish a server-side copy of a multi-GB object, and the legacy
    retry mode then retries that *non-idempotent* copy up to 5 times. B2 completes
    every attempt, so one timed-out weekly copy left 5 identical GB-sized versions in a
    versioned bucket while the run was still reported as a failure. Generous timeouts +
    `standard` retry mode (retries only genuinely retryable errors) fix that.
    """
    import boto3
    from botocore.config import Config
    miss = [k for k in ("endpoint", "key_id", "application_key", "bucket") if not b2.get(k)]
    if miss:
        raise RuntimeError(f"B2 config missing: {', '.join(miss)}")
    conf = Config(
        signature_version="s3v4",
        connect_timeout=int(b2.get("connect_timeout", 30)),
        read_timeout=int(b2.get("read_timeout", 900)),
        retries={"max_attempts": int(b2.get("max_attempts", 3)), "mode": "standard"},
    )
    return boto3.client(
        "s3", endpoint_url=b2["endpoint"], aws_access_key_id=b2["key_id"],
        aws_secret_access_key=b2["application_key"],
        region_name=b2.get("region", "us-east-005"), config=conf)


def b2_upload(s3, bucket: str, key: str, path: str) -> None:
    s3.upload_file(path, bucket, key, ExtraArgs={"ContentType": "application/gzip"})


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _version_ts(v: dict):
    lm = v.get("LastModified")
    return lm if lm is not None else _EPOCH


def _list_versions(s3, bucket: str, prefix: str) -> dict[str, list[dict]]:
    """key -> every stored entry for it: real versions AND delete markers."""
    out: dict[str, list[dict]] = {}
    pag = s3.get_paginator("list_object_versions")
    for page in pag.paginate(Bucket=bucket, Prefix=prefix):
        for kind in ("Versions", "DeleteMarkers"):
            for o in page.get(kind, []):
                out.setdefault(o["Key"], []).append({
                    "VersionId": o.get("VersionId") or "null",
                    "IsLatest": bool(o.get("IsLatest")),
                    "LastModified": o.get("LastModified"),
                    "Size": int(o.get("Size", 0)),
                    "marker": kind == "DeleteMarkers",
                })
    return out


def _delete_versions(s3, bucket: str, doomed: list[dict]) -> int:
    """Hard-delete explicit {Key, VersionId} entries, batched 1000 per API call."""
    deleted = 0
    for i in range(0, len(doomed), 1000):
        chunk = doomed[i:i + 1000]
        resp = s3.delete_objects(Bucket=bucket, Delete={"Objects": chunk, "Quiet": True})
        errs = resp.get("Errors") or []
        for e in errs[:5]:
            log(f"  version delete FAIL {e.get('Key')}: {e.get('Code')} {e.get('Message')}")
        if len(errs) > 5:
            log(f"  ... {len(errs) - 5} more version delete errors")
        deleted += len(chunk) - len(errs)
    return deleted


def b2_prune(s3, bucket: str, prefix: str, keep: int) -> int:
    """Keep the newest `keep` keys under prefix (by key name = date-sortable) and, for
    each survivor, keep ONLY its current version.

    The bucket has versioning Enabled: `delete_object(Bucket, Key)` merely writes a
    delete marker, so the old bytes are billed forever (that is how 520 GB of garbage
    accumulated). Everything here deletes explicit VersionIds — old versions, redundant
    duplicates of a surviving key, and stale delete markers — batched via delete_objects.
    Per-key deduplication is folded in here (rather than being a separate pass) so one
    listing serves both jobs; b2_dedupe_versions() exposes it for prefixes that are not
    subject to `keep` retention, e.g. the daily-rewritten LATEST.json.

    Returns the number of KEYS pruned, keeping the return contract callers already use.
    """
    by_key = _list_versions(s3, bucket, prefix)
    if not by_key:
        return 0
    # A key holding nothing but delete markers is already logically gone: it is garbage to
    # purge, but it must not consume one of the `keep` retention slots.
    live = sorted([k for k, vs in by_key.items() if any(not v["marker"] for v in vs)], reverse=True)
    survivors = set(live[:keep])
    doomed: list[dict] = []
    extra = 0                     # superseded versions/markers of keys we are keeping
    freed = 0                     # bytes actually reclaimed (markers are 0-byte)
    for key, vers in sorted(by_key.items()):
        keeper = None
        if key in survivors:
            keeper = next((v for v in vers if v["IsLatest"] and not v["marker"]), None)
            if keeper is None:    # latest is a delete marker -> fall back to newest real version
                keeper = max((v for v in vers if not v["marker"]), key=_version_ts)
        for v in vers:
            if v is keeper:
                continue
            doomed.append({"Key": key, "VersionId": v["VersionId"]})
            freed += v["Size"]
            if keeper is not None:
                extra += 1
    if not doomed:
        return 0
    _delete_versions(s3, bucket, doomed)
    pruned_keys = len(by_key) - len(survivors)
    log(f"  prune {prefix}: {pruned_keys} key(s) + {extra} stale version(s)/marker(s), "
        f"{human(freed)} freed")
    return pruned_keys


def b2_prune_gone(s3, bucket: str, host: str, backed_up: list[str], cfg: dict,
                  dry: bool = False) -> int:
    """Trim B2 copies of volumes that are no longer backed up (removed, or now excluded).

    b2_prune only runs for volumes that get a new snapshot, so a deleted volume kept all
    its daily+weekly copies forever (55.9 GB on 06/12/2026). Rules, per gone volume:
    - cache volume (cache_patterns): every copy goes;
    - otherwise, once its newest copy is older than gone_keep_days: only that newest copy stays.
    Only `<vol>/daily/` and `<vol>/weekly/` keys are touched (never manifests or archive/).
    Returns bytes freed (or that would be freed, with dry=True).
    """
    cache = [re.compile(p, re.IGNORECASE) for p in cfg["cache_patterns"]]
    root = f"guardian/{host}/"
    by_key = _list_versions(s3, bucket, root)
    vols: dict[str, dict[str, list[dict]]] = {}
    for key, vers in by_key.items():
        parts = key[len(root):].split("/")
        if len(parts) != 3 or parts[1] not in ("daily", "weekly"):
            continue
        vols.setdefault(parts[0], {})[key] = vers
    cutoff = (datetime.now() - timedelta(days=int(cfg["gone_keep_days"]))).strftime("%Y%m%d")
    keep_set = set(backed_up)
    doomed: list[dict] = []
    freed = 0
    for vol, keys in sorted(vols.items()):
        if vol in keep_set:
            continue
        live = sorted((k for k, vs in keys.items() if any(not v["marker"] for v in vs)),
                      key=lambda k: k.rsplit("/", 1)[-1], reverse=True)
        is_cache = any(p.search(vol) for p in cache)
        newest = live[0].rsplit("/", 1)[-1][:8] if live else ""
        if is_cache:
            survivor = None
        elif newest and newest < cutoff:
            survivor = live[0]
        else:
            continue          # recently gone (or only markers left): leave it for now
        vol_doomed, vol_bytes = [], 0
        for key, vers in keys.items():
            keeper = None
            if key == survivor:
                keeper = next((v for v in vers if v["IsLatest"] and not v["marker"]), None) \
                    or max((v for v in vers if not v["marker"]), key=_version_ts)
            for v in vers:
                if v is keeper:
                    continue
                vol_doomed.append({"Key": key, "VersionId": v["VersionId"]})
                vol_bytes += v["Size"]
        if not vol_doomed:
            continue
        log(f"  gone volume {vol}: {'cache, all copies' if is_cache else 'keep ' + survivor.rsplit('/', 2)[-2] + '/' + survivor.rsplit('/', 1)[-1]}"
            f" -> drop {len(vol_doomed)} object version(s), {human(vol_bytes)}{' (dry run)' if dry else ''}")
        doomed += vol_doomed
        freed += vol_bytes
    if doomed and not dry:
        _delete_versions(s3, bucket, doomed)
    log(f"gone volumes: {human(freed)} {'would be ' if dry else ''}freed")
    return freed


def b2_dedupe_versions(s3, bucket: str, prefix: str) -> int:
    """Keep only the current (IsLatest) version of every key under prefix; hard-delete
    the rest, delete markers included. Cheap insurance against duplicate versions of the
    same key (retried uploads/copies) on prefixes b2_prune does not cover."""
    by_key = _list_versions(s3, bucket, prefix)
    doomed: list[dict] = []
    for key, vers in by_key.items():
        keeper = next((v for v in vers if v["IsLatest"] and not v["marker"]), None)
        for v in vers:
            if v is not keeper:
                doomed.append({"Key": key, "VersionId": v["VersionId"]})
    if not doomed:
        return 0
    n = _delete_versions(s3, bucket, doomed)
    log(f"  dedupe {prefix}: {n} redundant version(s)/marker(s) purged")
    return n


def b2_ensure_lifecycle(s3, bucket: str, noncurrent_days: int = 7) -> bool:
    """Idempotently install the safety-net lifecycle rule, so a failed prune can no longer
    grow the bill unbounded.

    Deliberately MINIMAL — exactly the shape B2 accepts (verified against the live
    bucket). On B2 `NoncurrentVersionExpiration` maps to the native
    `daysFromHidingToDeleting`, which also reaps the delete markers, so this single rule
    covers both stale versions and stale markers.

    Do NOT add `Expiration: {"ExpiredObjectDeleteMarker": True}`: B2 rejects it with
    `MalformedXML ... has an ExpiredObjectDeleteMarker rule but there is no Expiration
    rule with the exact same prefix`, and the Expiration rule it demands (empty prefix)
    would delete the CURRENT backups. Same reason there is no
    AbortIncompleteMultipartUpload here: unneeded for the fix, one more way to get the
    whole configuration rejected.

    A rejection is logged loudly (apply by hand in the Backblaze console) and is never
    fatal to the backup.
    """
    rule = {
        "ID": "guardian-expire-noncurrent",
        "Status": "Enabled",
        "Filter": {"Prefix": ""},
        "NoncurrentVersionExpiration": {"NoncurrentDays": int(noncurrent_days)},
    }
    try:
        current = s3.get_bucket_lifecycle_configuration(Bucket=bucket).get("Rules", [])
    except Exception:
        current = []              # no configuration yet (B2 404s) — treat as empty
    for r in current:
        if (r.get("ID") == rule["ID"] and r.get("Status") == "Enabled"
                and r.get("NoncurrentVersionExpiration", {}).get("NoncurrentDays")
                == rule["NoncurrentVersionExpiration"]["NoncurrentDays"]):
            return True           # already in place — nothing to do
    keep_rules = [r for r in current if r.get("ID") != rule["ID"]]
    try:
        s3.put_bucket_lifecycle_configuration(
            Bucket=bucket, LifecycleConfiguration={"Rules": keep_rules + [rule]})
    except Exception as e:
        log(f"lifecycle NOT applied on {bucket}: {e}")
        log(f"  -> set it manually in the Backblaze console (Lifecycle Settings): "
            f"'Keep only the last version', hide/delete after {noncurrent_days} day(s)")
        return False
    log(f"lifecycle applied on {bucket}: noncurrent versions expire in {noncurrent_days}d "
        f"(delete markers reaped with them)")
    return True


def b2_weekly_snapshot(s3, bucket: str, daily_key: str, weekly_key: str,
                       path: str, size: int, copy_max_bytes: int) -> str:
    """Materialise the weekly snapshot and return how it was done ('copy' | 'upload').

    Server-side copy_object is free and instant for small objects, but B2 takes minutes
    on multi-GB ones; when the client gives up first, botocore retries a non-idempotent
    copy that B2 finishes anyway, leaving several identical GB-sized versions behind.
    Above the threshold we therefore re-upload the local tarball, which is still on disk
    at this point in run_backup(): a multipart PUT to a fixed key is safe to retry and
    can never produce more than one extra version.
    """
    if size > copy_max_bytes and path and os.path.exists(path):
        b2_upload(s3, bucket, weekly_key, path)
        return "upload"
    s3.copy_object(Bucket=bucket, CopySource={"Bucket": bucket, "Key": daily_key},
                   Key=weekly_key)
    return "copy"


# ------------------------------------------------------------------------- docker
def list_volumes() -> list[str]:
    out = subprocess.run(["docker", "volume", "ls", "--format", "{{.Name}}"],
                         capture_output=True, text=True, timeout=30)
    return [v for v in out.stdout.splitlines() if v.strip()]


def select_volumes(cfg: dict) -> list[str]:
    pats = [re.compile(p, re.IGNORECASE) for p in cfg["exclude_patterns"] + cfg["cache_patterns"]]
    keep = []
    for v in list_volumes():
        if any(p.search(v) for p in pats):
            continue
        keep.append(v)
    return sorted(keep)


def human(nbytes: int) -> str:
    for unit, div in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if nbytes >= div:
            return f"{nbytes / div:.1f}{unit}"
    return f"{nbytes}B"


def tar_volume(volume: str, dest_dir: str, timeout: int, excludes: list[str] | None = None,
               name: str | None = None) -> tuple[bool, str, int]:
    """tar.gz a docker volume (or, with `name`, an absolute host path) into dest_dir via a
    throwaway alpine container. Docker mounts both the same way with `-v src:/data:ro`."""
    safe = (name or volume).replace("/", "_").replace("\\", "_")
    out_file = os.path.join(dest_dir, f"{safe}.tar.gz")
    cmd = ["docker", "run", "--rm",
           "-v", f"{volume}:/data:ro",
           "-v", f"{dest_dir}:/backup",
           "alpine", "tar", "czf", f"/backup/{safe}.tar.gz",
           *[f"--exclude={p}" for p in (excludes or [])], "-C", "/data", "."]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode == 0 and os.path.exists(out_file):
        return True, out_file, os.path.getsize(out_file)
    log(f"  tar FAIL {volume}: {r.stderr.strip()[:200]}")
    return False, out_file, 0


def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", text).strip("-") or "root"


def path_items(cfg: dict) -> list[tuple[str, str]]:
    """(entry name, absolute host path) for every existing include_paths entry."""
    out = []
    for p in cfg["include_paths"]:
        if not os.path.isabs(p):
            log(f"include_paths: skipping relative path {p!r}")
            continue
        if not os.path.isdir(p):
            log(f"include_paths: {p} does not exist, skipped")
            continue
        out.append((f"_path_{slug(p)}", p))
    return out


def pg_containers(cfg: dict) -> list[tuple[str, str]]:
    """(entry name, container id) for every RUNNING Postgres container.

    The name comes from the compose labels (project + service) when present, because
    container names carry a random suffix on both PaaS and would change every deploy."""
    if not cfg.get("pg_dump"):
        return []
    r = subprocess.run(["docker", "ps", "--format",
                        '{{.ID}}\t{{.Image}}\t{{.Names}}\t'
                        '{{.Label "com.docker.compose.project"}}\t'
                        '{{.Label "com.docker.compose.service"}}\t'
                        '{{.Label "com.docker.swarm.service.name"}}'],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        log(f"pg_dump: docker ps failed: {r.stderr.strip()[:200]}")
        return []
    img = re.compile(cfg["pg_image_pattern"], re.IGNORECASE)
    skip = [re.compile(p, re.IGNORECASE) for p in cfg["pg_dump_exclude"]]
    out, seen = [], set()
    for line in r.stdout.splitlines():
        cid, image, cname, project, service, swarm = (line.split("\t") + [""] * 6)[:6]
        if not img.search(image):
            continue
        base = f"{project}_{service}" if project and service else (swarm or cname)
        name = f"_pgdump_{slug(base)}"
        if any(p.search(base) or p.search(cname) for p in skip) or name in seen:
            continue
        seen.add(name)
        out.append((name, cid))
    return sorted(out)


PG_TRAILER = b"PostgreSQL database cluster dump complete"


def dump_postgres(cid: str, name: str, dest_dir: str, timeout: int) -> tuple[bool, str, int]:
    """pg_dumpall of one container, gzip-streamed to dest_dir/<name>.sql.gz.

    Runs as the image's superuser over the local socket (trusted in the official image),
    so no password is read, passed or logged. A dump only counts when pg_dumpall exits 0
    AND its own completion trailer is present: a dump cut short is worse than none."""
    import gzip
    out_file = os.path.join(dest_dir, f"{name}.sql.gz")
    cmd = ["docker", "exec", cid, "sh", "-c",
           'exec pg_dumpall -U "${POSTGRES_USER:-postgres}" --clean --if-exists']
    tail = b""
    try:
        with gzip.open(out_file, "wb", compresslevel=6) as gz:
            import threading
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            # stdout.read() blocks, so a hung server is killed from a timer, not a loop check.
            watchdog = threading.Timer(timeout, proc.kill)
            watchdog.start()
            try:
                while True:
                    chunk = proc.stdout.read(1 << 20)
                    if not chunk:
                        break
                    gz.write(chunk)
                    tail = (tail + chunk)[-4096:]
                err = proc.stderr.read().decode(errors="replace")
                rc = proc.wait()
            finally:
                watchdog.cancel()
    except Exception as e:
        log(f"  pg_dump FAIL {name}: {type(e).__name__}: {e}")
        return False, out_file, 0
    if rc != 0 or PG_TRAILER not in tail:
        log(f"  pg_dump FAIL {name}: rc={rc} trailer={'yes' if PG_TRAILER in tail else 'no'} {err.strip()[:200]}")
        return False, out_file, 0
    return True, out_file, os.path.getsize(out_file)


def backup_jobs(cfg: dict) -> list[tuple[str, str, object]]:
    """Everything one run backs up: (entry name, file extension, producer(folder))."""
    jobs = []
    for v in select_volumes(cfg):
        jobs.append((v, "tar.gz", lambda folder, v=v:
                     tar_volume(v, folder, cfg["tar_timeout"], cfg["tar_excludes"])))
    for name, path in path_items(cfg):
        jobs.append((name, "tar.gz", lambda folder, path=path, name=name:
                     tar_volume(path, folder, cfg["tar_timeout"], cfg["tar_excludes"], name=name)))
    for name, cid in pg_containers(cfg):
        jobs.append((name, "sql.gz", lambda folder, cid=cid, name=name:
                     dump_postgres(cid, name, folder, int(cfg["pg_dump_timeout"]))))
    return jobs


# ------------------------------------------------------------------------ whatsapp
def send_whatsapp(cfg: dict, message: str) -> bool:
    wa = cfg.get("whatsapp")
    if not wa or not wa.get("api_url"):
        log("WhatsApp not configured; skipping notify")
        return False
    try:
        import urllib.request
        url = f"{wa['api_url']}/message/sendText/{wa['instance']}"
        data = json.dumps({"number": wa["target_number"], "text": message}).encode()
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "apikey": wa["api_key"]})
        with urllib.request.urlopen(req, timeout=15) as resp:
            ok = resp.status in (200, 201)
            log(f"WhatsApp {'OK' if ok else resp.status}")
            return ok
    except Exception as e:
        log(f"WhatsApp error: {e}")
        return False


def quiet_wait_seconds(now: datetime, start: int = 22, end: int = 7) -> int:
    """Seconds until `end`:00 when `now` falls in the quiet window [start, end), else 0."""
    if not (now.hour >= start or now.hour < end):
        return 0
    wake = now.replace(hour=end, minute=0, second=0, microsecond=0)
    if now.hour >= start:
        wake += timedelta(days=1)
    return max(0, int((wake - now).total_seconds()))


def wait_quiet_hours(cfg: dict) -> None:
    # Robson's WhatsApp is silent 22:00-07:00 (same rule as the marketing alerts): the 03:00
    # report waits for 07:00 instead of waking him. `whatsapp.quiet_hours: []` disables it.
    qh = (cfg.get("whatsapp") or {}).get("quiet_hours", [22, 7])
    if not qh:
        return
    secs = quiet_wait_seconds(datetime.now(), int(qh[0]), int(qh[1]))
    if secs:
        log(f"quiet hours: holding WhatsApp report {secs // 60} min")
        time.sleep(secs)


# ---------------------------------------------------------------------------- run
def run_backup(cfg: dict) -> int:
    host = cfg["host_label"]
    now = datetime.now()
    date_tag = now.strftime("%Y%m%d")
    ts = now.strftime("%Y%m%d_%H%M%S")
    is_weekly = now.weekday() == int(cfg["weekly_weekday"])
    backup_dir = cfg["backup_dir"]
    # Free room BEFORE staging: otherwise the disk peaks at previous + current set during
    # the run. Only sets already fully in B2 (.b2_ok) go; the new one takes the last slot.
    if os.path.isdir(backup_dir):
        cleanup_local(cfg, keep=max(int(cfg["local_keep"]) - 1, 0), only_b2_ok=True)
    folder = os.path.join(backup_dir, ts)
    os.makedirs(folder, exist_ok=True)
    log(f"=== GUARDIAN BACKUP {host} {ts} (weekly={is_weekly}) ===")

    jobs = backup_jobs(cfg)
    vols = [name for name, _, _ in jobs]
    log(f"{len(vols)} entries selected: {', '.join(vols)}")

    # B2 client (optional — local backup still proceeds if B2 down)
    s3 = None
    try:
        s3 = b2_client(cfg["b2"])
    except Exception as e:
        log(f"B2 unavailable ({e}); local backup only")
    if s3:
        # Safety net in case a prune ever fails again — never fatal to the backup.
        try:
            b2_ensure_lifecycle(s3, cfg["b2"]["bucket"], int(cfg["b2_noncurrent_days"]))
        except Exception as e:
            log(f"lifecycle check FAIL (ignored): {e}")

    items, manifest = {}, {}
    start = time.time()
    for v, ext, produce in jobs:
        log(f"backing up {v} ...")
        ok, path, size = produce(folder)
        rec = {"status": "OK" if ok else "FAIL", "size": human(size), "bytes": size}
        b2_status = "skip"
        if ok and s3:
            bucket = cfg["b2"]["bucket"]
            daily_key = f"guardian/{host}/{v}/daily/{date_tag}.{ext}"
            try:
                b2_upload(s3, bucket, daily_key, path)
                b2_prune(s3, bucket, f"guardian/{host}/{v}/daily/", cfg["b2_daily_keep"])
                manifest[v] = {"daily": daily_key}
                b2_status = "daily"
            except Exception as e:
                log(f"  B2 daily upload FAIL {v}: {e}")
                b2_status = "B2-FAIL"
            # The weekly snapshot is a separate failure domain: a daily that landed is a
            # usable backup, so a weekly hiccup must not mark the whole volume B2-FAIL.
            if b2_status == "daily" and is_weekly:
                weekly_key = f"guardian/{host}/{v}/weekly/{date_tag}.{ext}"
                try:
                    how = b2_weekly_snapshot(s3, bucket, daily_key, weekly_key, path, size,
                                             int(cfg["weekly_copy_max_bytes"]))
                    b2_prune(s3, bucket, f"guardian/{host}/{v}/weekly/", cfg["b2_weekly_keep"])
                    manifest[v]["weekly"] = weekly_key
                    b2_status = "daily+weekly"
                    log(f"  weekly via {how}: {weekly_key}")
                except Exception as e:
                    log(f"  B2 weekly FAIL {v} (daily OK): {e}")
                    # Drop any duplicate version a retried/aborted attempt may have left.
                    try:
                        b2_dedupe_versions(s3, bucket, weekly_key)
                    except Exception as de:
                        log(f"  weekly dedupe FAIL {v}: {de}")
                    b2_status = "daily+weekly-FAIL"
        rec["b2"] = b2_status
        items[v] = rec
        log(f"  {v}: {rec['status']} {rec['size']} [{b2_status}]")

    dur = int(time.time() - start)
    ok_count = sum(1 for r in items.values() if r["status"] == "OK")
    b2_ok = sum(1 for r in items.values() if r["b2"].startswith("daily"))
    total_bytes = sum(r["bytes"] for r in items.values())
    status = "success" if ok_count == len(items) and (not s3 or b2_ok == ok_count) else "partial"

    info = {"host": host, "timestamp": ts, "weekly": is_weekly, "status": status,
            "duration": f"{dur//60}min {dur%60}s", "total_size": human(total_bytes),
            "items": items}
    with open(os.path.join(folder, "backup_info.json"), "w", encoding="utf-8") as f:
        json.dump(info, f, indent=2)

    # upload manifest (what restore reads) + LATEST pointer
    if s3 and manifest:
        try:
            man = {"host": host, "date": date_tag, "ts": ts,
                   "generated": datetime.now(timezone.utc).isoformat(), "volumes": manifest}
            body = json.dumps(man, indent=2).encode()
            for key in (f"guardian/{host}/manifests/{date_tag}.json",
                        f"guardian/{host}/LATEST.json"):
                s3.put_object(Bucket=cfg["b2"]["bucket"], Key=key, Body=body,
                              ContentType="application/json")
            b2_prune(s3, cfg["b2"]["bucket"], f"guardian/{host}/manifests/",
                     max(cfg["b2_daily_keep"], cfg["b2_weekly_keep"]) + 1)
            # LATEST.json is rewritten every run and has no `keep` retention, so it only
            # ever needs its current version — otherwise it collects one version per day.
            b2_dedupe_versions(s3, cfg["b2"]["bucket"], f"guardian/{host}/LATEST.json")
        except Exception as e:
            log(f"manifest upload FAIL: {e}")

    if s3 and ok_count and b2_ok == ok_count:
        open(os.path.join(folder, ".b2_ok"), "w").close()
    # Only after a fully successful night, so a docker hiccup listing volumes can never
    # make live volumes look "gone".
    if s3 and status == "success" and vols:
        try:
            b2_prune_gone(s3, cfg["b2"]["bucket"], host, vols, cfg)
        except Exception as e:
            log(f"gone-volume prune FAIL (ignored): {e}")
    # local_keep 0 = "only in B2": never drop a set that did not fully land there.
    cleanup_local(cfg, only_b2_ok=int(cfg["local_keep"]) == 0)
    report = format_report(cfg, info, s3 is not None)
    good = report_good(info)
    write_status(cfg, s3, info, good)
    if good and success_goes_to_digest(cfg):
        # Robson, 18/12: success is ONE line in the 07:00 digest (`digest-line`), not its own
        # WhatsApp. Failure/partial still goes out right away, below.
        log("success kept for the 07:00 digest (whatsapp.success_mode=digest); no WhatsApp sent")
    else:
        wait_quiet_hours(cfg)
        send_whatsapp(cfg, report)
    log(f"=== DONE {status} {ok_count}/{len(items)} vols, B2 {b2_ok}/{ok_count}, {info['total_size']} in {info['duration']} ===")
    return 0 if status == "success" else 1


def success_goes_to_digest(cfg: dict) -> bool:
    return (cfg.get("whatsapp") or {}).get("success_mode") == "digest"


STATUS_LOCAL = os.environ.get("GUARDIAN_STATUS", "/var/lib/guardian/status.json")
STATUS_STALE_HOURS = 30


def status_record(cfg: dict, info: dict, good: bool) -> dict:
    ok = sum(1 for r in info["items"].values() if r["status"] == "OK")
    return {"host": cfg["host_label"], "ts": info["timestamp"], "epoch": int(time.time()),
            "good": bool(good), "status": info["status"], "ok": ok, "total": len(info["items"]),
            "size": info["total_size"], "duration": info["duration"]}


def write_status(cfg: dict, s3, info: dict, good: bool) -> None:
    """Last-run record: local file + B2 `guardian/<host>/STATUS.json` (the digest reads every host's)."""
    rec = status_record(cfg, info, good)
    body = json.dumps(rec, indent=2).encode()
    try:
        os.makedirs(os.path.dirname(STATUS_LOCAL), exist_ok=True)
        with open(STATUS_LOCAL, "wb") as f:
            f.write(body)
    except Exception as e:
        log(f"status file FAIL (ignored): {e}")
    if s3:
        try:
            s3.put_object(Bucket=cfg["b2"]["bucket"], Key=f"guardian/{cfg['host_label']}/STATUS.json",
                          Body=body, ContentType="application/json")
        except Exception as e:
            log(f"status upload FAIL (ignored): {e}")


def digest_line(records: list[dict], now_epoch: float | None = None) -> str:
    """The single line the 07:00 digest shows. Empty when there is no record at all."""
    if not records:
        return ""
    now_epoch = time.time() if now_epoch is None else now_epoch
    parts, bad = [], False
    for r in sorted(records, key=lambda x: x.get("host", "")):
        age_h = (now_epoch - r.get("epoch", 0)) / 3600
        if age_h > STATUS_STALE_HOURS:
            bad = True
            parts.append(f"{r['host']} sem backup há {int(age_h)}h")
        elif not r.get("good"):
            bad = True
            parts.append(f"{r['host']} {r.get('ok')}/{r.get('total')} com falha")
        else:
            parts.append(f"{r['host']} {r['ok']}/{r['total']} · {r['size']}")
    return f"🛡️ Backup {'⚠️' if bad else '✅'} " + "; ".join(parts)


def fetch_statuses(cfg: dict) -> list[dict]:
    s3 = b2_client(cfg["b2"])
    bucket = cfg["b2"]["bucket"]
    resp = s3.list_objects_v2(Bucket=bucket, Prefix="guardian/", Delimiter="/")
    out = []
    for cp in resp.get("CommonPrefixes", []):
        try:
            obj = s3.get_object(Bucket=bucket, Key=cp["Prefix"] + "STATUS.json")
            out.append(json.loads(obj["Body"].read()))
        except Exception:
            continue  # host without STATUS.json yet (old script) — not shown
    return out


def cleanup_local(cfg: dict, keep: int | None = None, only_b2_ok: bool = False) -> int:
    bd = cfg["backup_dir"]
    keep = int(cfg["local_keep"]) if keep is None else keep
    dirs = sorted([d for d in os.listdir(bd)
                   if os.path.isdir(os.path.join(bd, d)) and d.replace("_", "").isdigit()],
                  reverse=True)
    removed = 0
    # Newest set that fully landed in B2. An older set without .b2_ok (a night whose
    # upload failed) is superseded by it, so it may go once it is a few days old —
    # otherwise one bad night stays on disk forever (Oracle, 7.7 GB from 29/11).
    marked = [d for d in dirs if os.path.exists(os.path.join(bd, d, ".b2_ok"))]
    newest_ok = marked[0] if marked else None
    stale_before = (datetime.now() - timedelta(days=3)).strftime("%Y%m%d")
    for d in dirs[keep:]:
        if only_b2_ok and not os.path.exists(os.path.join(bd, d, ".b2_ok")):
            superseded = newest_ok is not None and d < newest_ok and d[:8] < stale_before
            if not superseded:
                continue  # not proven in B2 yet — it may be the only copy
            log(f"local backup {d} never fully reached B2; superseded by {newest_ok}")
        try:
            shutil.rmtree(os.path.join(bd, d)); removed += 1
            log(f"pruned local backup {d}")
        except Exception as e:
            log(f"prune FAIL {d}: {e}")
    return removed


def report_good(info: dict) -> bool:
    items = info["items"]
    bad = [n for n, r in items.items()
           if r["status"] != "OK" or r["b2"] in ("B2-FAIL", "daily+weekly-FAIL")]
    return info["status"] == "success" and not bad


def format_report(cfg: dict, info: dict, b2_on: bool) -> str:
    """One line when everything worked; the volume list only names what failed.

    The full per-volume list was ~40 lines per host every night and nobody read it.
    """
    items = info["items"]
    ok = sum(1 for r in items.values() if r["status"] == "OK")
    cloud_bad = [n for n, r in items.items() if r["b2"] in ("B2-FAIL", "daily+weekly-FAIL")]
    failed = [n for n, r in items.items() if r["status"] != "OK"]
    good = report_good(info)
    cloud = ("nuvem ok" if not cloud_bad else f"nuvem falhou em {len(cloud_bad)}") if b2_on else "nuvem DESLIGADA"
    week = " · cópia semanal ok" if info["weekly"] and not cloud_bad else ""
    msg = (f"🛡️ Backup {cfg['host_label']} {'✅' if good else '⚠️'} "
           f"{ok}/{len(items)} · {info['total_size']} · {info['duration']} · {cloud}{week}")
    for name in failed:
        msg += f"\n✗ {name}"
    for name in cloud_bad:
        if name not in failed:
            msg += f"\n☁️✗ {name}"
    return msg


# --------------------------------------------------------------------------- cli
def cmd_list(cfg):
    vols = select_volumes(cfg)
    print(f"\nhost_label : {cfg['host_label']}")
    print(f"backup_dir : {cfg['backup_dir']}  (keep {cfg['local_keep']})")
    print(f"weekly day : {cfg['weekly_weekday']} (Mon=0..Sun=6)  B2 keep {cfg['b2_daily_keep']}d/{cfg['b2_weekly_keep']}w")
    print(f"excludes   : {cfg['exclude_patterns']}")
    print(f"weekly copy: server-side up to {human(int(cfg['weekly_copy_max_bytes']))}, "
          f"re-upload above it   lifecycle: noncurrent {cfg['b2_noncurrent_days']}d")
    print(f"\nvolumes to back up ({len(vols)}):")
    for v in vols: print(f"  - {v}")
    paths = path_items(cfg)
    print(f"\nhost paths (include_paths, {len(paths)}):")
    for name, p in paths: print(f"  - {name}  <- {p}")
    pgs = pg_containers(cfg)
    print(f"\npostgres logical dumps (pg_dump={'on' if cfg['pg_dump'] else 'off'}, {len(pgs)}):")
    for name, cid in pgs: print(f"  - {name}  <- container {cid}")
    print()


def cmd_check(cfg):
    try:
        n = len(list_volumes()); print(f"docker OK — {n} volumes visible")
    except Exception as e:
        print(f"docker FAIL: {e}")
    try:
        s3 = b2_client(cfg["b2"]); s3.head_bucket(Bucket=cfg["b2"]["bucket"])
        print(f"B2 OK — bucket {cfg['b2']['bucket']} @ {cfg['b2']['endpoint']}")
    except Exception as e:
        print(f"B2 FAIL: {e}")


def cmd_stats(cfg):
    bd = cfg["backup_dir"]
    if os.path.isdir(bd):
        dirs = [d for d in os.listdir(bd) if os.path.isdir(os.path.join(bd, d))]
        print(f"local: {len(dirs)} backup(s) in {bd}: {', '.join(sorted(dirs)) or '—'}")
    try:
        s3 = b2_client(cfg["b2"]); host = cfg["host_label"]
        pag = s3.get_paginator("list_objects_v2"); n = tot = 0
        for page in pag.paginate(Bucket=cfg["b2"]["bucket"], Prefix=f"guardian/{host}/"):
            for o in page.get("Contents", []):
                n += 1; tot += o["Size"]
        print(f"B2 guardian/{host}/: {n} objects, {human(tot)}")
        # Versioned bucket: current objects are only part of the bill.
        vpag = s3.get_paginator("list_object_versions"); old = oldb = marks = 0
        for page in vpag.paginate(Bucket=cfg["b2"]["bucket"], Prefix=f"guardian/{host}/"):
            for o in page.get("Versions", []):
                if not o.get("IsLatest"):
                    old += 1; oldb += int(o.get("Size", 0))
            marks += len(page.get("DeleteMarkers", []))
        print(f"   + {old} noncurrent version(s) ({human(oldb)}) and {marks} delete marker(s)")
    except Exception as e:
        print(f"B2 stats FAIL: {e}")


def main():
    cfg = load_config()
    arg = sys.argv[1] if len(sys.argv) > 1 else "run"
    if arg == "test":
        sys.exit(0 if send_whatsapp(cfg, "🧪 Guardian backup — teste OK") else 1)
    if arg == "digest-line":   # for digest.py: one line, empty on any problem (never raises)
        try:
            print(digest_line(fetch_statuses(cfg)))
        except Exception as e:
            log(f"digest-line FAIL: {e}")
        return
    if arg == "list":  cmd_list(cfg);  return
    if arg == "check": cmd_check(cfg); return
    if arg == "stats": cmd_stats(cfg); return
    if arg == "prune-gone":   # manual: `prune-gone` (dry run) / `prune-gone --apply`
        vols = [name for name, _, _ in backup_jobs(cfg)]
        if not vols:
            sys.exit("no volumes listed — refusing to treat everything as gone")
        b2_prune_gone(b2_client(cfg["b2"]), cfg["b2"]["bucket"], cfg["host_label"], vols, cfg,
                      dry="--apply" not in sys.argv)
        return
    if arg == "run":   sys.exit(run_backup(cfg))
    sys.exit(f"unknown command: {arg}")


if __name__ == "__main__":
    main()
