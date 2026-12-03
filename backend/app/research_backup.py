"""SQLite online backup with integrity verification; never copies a live WAL file directly."""
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import shutil
import tempfile
from sqlalchemy.engine import make_url
from . import config, db


def create_backup(directory=None, force=False):
    url = make_url(config.DATABASE_URL)
    if url.get_backend_name() != "sqlite" or url.database == ":memory:":
        return {"status": "unsupported_database"}
    root = Path(directory or config.DATA_DIR / "research-backups")
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    now = db.now()
    day = now.astimezone(db.BEIJING).date().isoformat()
    target = root / ("agent-" + (now.strftime("%Y%m%dT%H%M%S%f") if force else day) + ".sqlite3")
    if target.exists():
        return {"status": "already_created", "file": target.name}
    if shutil.disk_usage(root).free < Path(url.database).stat().st_size * 2 + 1024**3:
        raise RuntimeError("insufficient free space for verified backup")
    fd, temporary = tempfile.mkstemp(prefix=".backup-", dir=root)
    os.close(fd)
    try:
        source = sqlite3.connect(Path(url.database).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        dest = sqlite3.connect(temporary)
        try:
            source.backup(dest, pages=256, sleep=.05)
            checked = dest.execute("PRAGMA integrity_check").fetchone()[0]
            if checked != "ok":
                raise RuntimeError("backup integrity check failed")
        finally:
            source.close(); dest.close()
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
        return {"status": "created", "file": target.name, "integrity": "ok", "bytes": target.stat().st_size}
    finally:
        if Path(temporary).exists():
            Path(temporary).unlink()

if __name__ == "__main__":
    print(json.dumps(create_backup(), ensure_ascii=False))
