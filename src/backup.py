#!/usr/bin/env python3
"""
Nightly backup of doit's data directory.

Writes a timestamped, compressed snapshot of data/ (every user's tasks,
archive, history, preferences and profiles, plus the shared indexes and the
session secret) and deletes snapshots older than the retention window.

Run it from cron as the same user the server runs as, e.g. in the jail's
/etc/crontab:

    15 3 * * *  www  /usr/local/bin/python3 /var/www/doit/src/backup.py

Config (config.json, all optional):
    "backup": {"dir": "/var/backups/doit", "keep_days": 30}

Defaults: <repo>/backups, 30 days. Snapshots are chmod 600 (they contain
password hashes and the session secret); the directory is chmod 700.

Restore (stop the server first):
    service doit stop
    mv /var/www/doit/data /var/www/doit/data.broken
    mkdir /var/www/doit/data && tar -xzf <snapshot> -C /var/www/doit/data
    chown -R www:www /var/www/doit/data && service doit start

  --list    show existing snapshots
  --check   verify the newest snapshot can be read back
"""

import argparse
import os
import sys
import tarfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from config import cfg_get, cfg_int          # noqa: E402
from task_manager import DATA_DIR, REPO_ROOT  # noqa: E402

PREFIX = "doit-"
SUFFIX = ".tar.gz"


def backup_dir() -> Path:
    return Path(cfg_get("backup", "dir", str(REPO_ROOT / "backups")))


def snapshots(dest: Path) -> list[Path]:
    """Existing snapshots, oldest first."""
    if not dest.is_dir():
        return []
    return sorted(p for p in dest.iterdir()
                  if p.name.startswith(PREFIX) and p.name.endswith(SUFFIX))


def _skip(tarinfo: tarfile.TarInfo):
    # Lock sidecar files are runtime state, not data.
    return None if tarinfo.name.endswith(".lock") else tarinfo


def make_snapshot(data_dir: Path, dest: Path, now: datetime | None = None) -> Path:
    if not data_dir.is_dir():
        raise SystemExit(f"[backup] data directory not found: {data_dir}")
    dest.mkdir(parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    final = dest / f"{PREFIX}{stamp}{SUFFIX}"
    tmp = dest / f".{final.name}.partial"
    # Create private from the start, then fill — never world-readable, even briefly.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for entry in sorted(data_dir.iterdir()):
            tar.add(entry, arcname=entry.name, filter=_skip)
    verify(tmp)
    os.replace(tmp, final)   # only complete, verified snapshots get the real name
    return final


def verify(path: Path) -> int:
    """Read every member back; return how many files the snapshot holds."""
    with tarfile.open(path, "r:gz") as tar:
        members = tar.getmembers()
        for m in members:
            if m.isfile():
                f = tar.extractfile(m)
                while f.read(1 << 20):
                    pass
    files = sum(1 for m in members if m.isfile())
    if files == 0:
        raise SystemExit(f"[backup] snapshot is empty: {path}")
    return files


def prune(dest: Path, keep_days: int, now: float | None = None) -> list[Path]:
    """Delete snapshots older than keep_days, but never the newest one."""
    snaps = snapshots(dest)
    cutoff = (now or time.time()) - keep_days * 86400
    removed = []
    for p in snaps[:-1]:
        if p.stat().st_mtime < cutoff:
            p.unlink()
            removed.append(p)
    for p in dest.glob(f".{PREFIX}*{SUFFIX}.partial"):   # leftovers from a crash
        if p.stat().st_mtime < (now or time.time()) - 86400:
            p.unlink()
    return removed


def main(argv=None):
    ap = argparse.ArgumentParser(description="Back up doit's data directory.")
    ap.add_argument("--list", action="store_true", help="list existing snapshots")
    ap.add_argument("--check", action="store_true", help="verify the newest snapshot")
    args = ap.parse_args(argv)
    dest = backup_dir()

    if args.list:
        for p in snapshots(dest):
            print(f"{p}  {p.stat().st_size / 1024:.0f} KB")
        return 0
    if args.check:
        snaps = snapshots(dest)
        if not snaps:
            print(f"[backup] no snapshots in {dest}")
            return 1
        print(f"[backup] {snaps[-1].name}: {verify(snaps[-1])} files OK")
        return 0

    snap = make_snapshot(DATA_DIR, dest)
    removed = prune(dest, cfg_int("backup", "keep_days", 30))
    print(f"[backup] wrote {snap} ({snap.stat().st_size / 1024:.0f} KB, {verify(snap)} files); "
          f"pruned {len(removed)} old snapshot(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
