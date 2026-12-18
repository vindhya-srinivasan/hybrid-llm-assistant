#!/usr/bin/env python3
"""Durable state for Hermes on Cloud Run Instances.

HERMES_HOME lives on the container's local disk (SQLite/WAL and Hermes' atomic-rename
memory writes are unsafe on Cloud Storage FUSE). This module is the SINGLE WRITER to
the bucket:

  restore  — at boot, unpack the newest snapshot from the bucket into HERMES_HOME
  backup   — consistent snapshot: SQLite online-backup API for every *.db, tar of the
             rest, written to <bucket>/snapshot/ as tmp then renamed; previous kept
  loop N   — backup every N seconds (and on SIGTERM via the entrypoint)

Every action logs one JSON line (Cloud Logging) and appends to
<bucket>/journal/lifecycle.jsonl (append-only evidence for the 48 h window).
"""
import io
import json
import os
import shutil
import signal
import sqlite3
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
BUCKET = Path(os.environ.get("STATE_MOUNT", "/mnt/agent-state"))
SNAP_DIR = BUCKET / "snapshot"
SNAP = SNAP_DIR / "hermes_home.tar.gz"
PREV = SNAP_DIR / "hermes_home.prev.tar.gz"
JOURNAL = BUCKET / "journal" / "lifecycle.jsonl"
EXCLUDE_TOP = {"logs", "cache", "installs", "audio_cache", "image_cache", "runtime", "source-checks",
               "plugin-update-checks", "backups", "gateway.sock", "gateway.lock", "gateway.pid",
               "plugins", "scripts", ".env", "config.yaml", "SOUL.md"}  # code/secrets come from the image/env
EXCLUDE_SUFFIX = ("-wal", "-shm", ".lock", ".sock", ".pid")


def log(kind, **f):
    rec = {"severity": "WARNING" if f.get("succeeded") is False else "INFO", "component": "a3-state",
           "kind": kind, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **f}
    print(json.dumps(rec), flush=True)
    try:
        JOURNAL.parent.mkdir(parents=True, exist_ok=True)
        with open(JOURNAL, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def _skip(rel: Path) -> bool:
    return rel.parts[0] in EXCLUDE_TOP or rel.name.endswith(EXCLUDE_SUFFIX) or rel.suffix == ".tmp"


def backup(reason="periodic") -> bool:
    t0 = time.time()
    if not BUCKET.is_dir():
        log("state_backup", succeeded=False, reason=reason, error="bucket not mounted")
        return False
    try:
        SNAP_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as td:
            local = Path(td) / "snap.tar.gz"
            n = 0
            with tarfile.open(local, "w:gz") as tar:
                for p in sorted(HOME.rglob("*")):
                    rel = p.relative_to(HOME)
                    if _skip(rel) or p.is_dir() or p.is_symlink():
                        continue
                    if p.suffix == ".db":
                        tmpdb = Path(td) / ("db_" + str(n))
                        src = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=30)
                        dst = sqlite3.connect(tmpdb)
                        with dst:
                            src.backup(dst)
                        src.close(); dst.close()
                        tar.add(tmpdb, arcname=str(rel))
                    else:
                        tar.add(p, arcname=str(rel))
                    n += 1
            size = local.stat().st_size
            tmp_remote = SNAP_DIR / "hermes_home.tar.gz.tmp"
            shutil.copyfile(local, tmp_remote)
            if SNAP.exists():
                os.replace(SNAP, PREV)
            os.replace(tmp_remote, SNAP)
        log("state_backup", succeeded=True, reason=reason, files=n, bytes=size,
            ms=int((time.time() - t0) * 1000))
        return True
    except Exception as e:
        log("state_backup", succeeded=False, reason=reason, error=f"{type(e).__name__}: {e}"[:300])
        return False


def restore() -> bool:
    for snap in (SNAP, PREV):
        if not snap.exists():
            continue
        try:
            data = snap.read_bytes()
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
                tar.extractall(HOME, filter="data")
            log("state_restore", succeeded=True, snapshot=snap.name, bytes=len(data))
            return True
        except Exception as e:
            log("state_restore", succeeded=False, snapshot=snap.name, error=str(e)[:300])
    log("state_restore", succeeded=True, snapshot=None, note="no snapshot yet: fresh seed")
    return False


def loop(interval: int) -> None:
    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
    while not stop["flag"]:
        for _ in range(interval):
            if stop["flag"]:
                break
            time.sleep(1)
        if not stop["flag"]:
            backup("periodic")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "restore":
        restore()
    elif cmd == "backup":
        sys.exit(0 if backup(sys.argv[2] if len(sys.argv) > 2 else "manual") else 1)
    elif cmd == "loop":
        loop(int(sys.argv[2]) if len(sys.argv) > 2 else 600)
    elif cmd == "event":
        log(sys.argv[2], **json.loads(sys.argv[3] if len(sys.argv) > 3 else "{}"))
    else:
        print("usage: state_sync.py restore|backup [reason]|loop [seconds]|event KIND [json]")
        sys.exit(2)
