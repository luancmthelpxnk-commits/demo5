"""Restore a trusted offline VG7 backup to a NEW path, clearing stale sessions."""

import argparse
from contextlib import closing
from pathlib import Path
import sqlite3


def restore(source, target):
    source = Path(source).resolve(strict=True)
    target = Path(target).resolve()
    if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("Có file SQLite phụ. Chọn đường dẫn mới.")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
        if src.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity_check không đạt")
        tables = {x[0] for x in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if (
            not {
                "companies",
                "items",
                "stock",
                "users",
                "sessions",
                "device_keys",
                "shows",
                "dispatches",
                "stock_moves",
            }
            <= tables
        ):
            raise ValueError("Sai định dạng bản sao VG7")
        target.touch(mode=0o600, exist_ok=False)
        try:
            with closing(sqlite3.connect(target)) as dst:
                src.backup(dst)
                dst.execute("DELETE FROM sessions")
                dst.execute("DELETE FROM device_keys WHERE used=0")
                dst.commit()
                if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("Bản khôi phục không đạt.")
        except Exception:
            target.unlink(missing_ok=True)
            raise
    print("Đã phục hồi sang", target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup")
    parser.add_argument("destination")
    args = parser.parse_args()
    restore(args.backup, args.destination)
