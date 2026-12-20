"""Create and verify a private backup of the order portal's two SQLite databases."""

import argparse
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import shutil
import sqlite3
import tarfile
import tempfile
import os

DATABASES = ("dispatch.sqlite3", "portal.sqlite3")
ARCHIVE = re.compile(r"short-stay-\d{8}T\d{12}Z\.tar\.gz")


def verify_database(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError(f"SQLite integrity check failed: {path.name}")
        expected = "portal_state" if path.name == "portal.sqlite3" else "orders"
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (expected,)).fetchone():
            raise ValueError(f"Database is missing the expected table: {path.name}")


def snapshot(source, destination):
    # Acquire locks in the dispatch-to-portal order used by the application's dispatch writer.
    # The read connections copy committed snapshots while those locks prevent either DB from changing.
    with ExitStack() as locks:
        for name in DATABASES:
            db = locks.enter_context(closing(sqlite3.connect(
                (source / name).as_uri() + "?mode=rw", uri=True, timeout=15)))
            db.execute("BEGIN IMMEDIATE")
        for name in DATABASES:
            with closing(sqlite3.connect((source / name).as_uri() + "?mode=ro", uri=True)) as original:
                with closing(sqlite3.connect(destination / name)) as copied:
                    original.backup(copied)
                    copied.execute("PRAGMA journal_mode=DELETE").fetchone()
    for name in DATABASES:
        verify_database(destination / name)


def sync_file(path):
    with path.open("rb") as stream:
        os.fsync(stream.fileno())


def publish(source, directory):
    with tempfile.TemporaryDirectory(prefix=".backup-copy-", dir=directory) as tmp:
        staged = Path(tmp) / source.name
        shutil.copyfile(source, staged)
        sync_file(staged)
        staged.replace(directory / source.name)


def verify_archive(archive):
    with tempfile.TemporaryDirectory(prefix="short-stay-verify-") as tmp, tarfile.open(archive, "r:gz") as bundle:
        entries = bundle.getmembers()
        if sorted(entry.name for entry in entries) != sorted(DATABASES) or not all(entry.isfile() for entry in entries):
            raise ValueError("Archive does not contain exactly the two expected databases")
        for entry in entries:
            target = Path(tmp) / entry.name
            with bundle.extractfile(entry) as stream, target.open("wb") as output:
                shutil.copyfileobj(stream, output)
            verify_database(target)


def backup(source, directory, secondary, keep_days):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if secondary and (not secondary.is_mount() or secondary.stat().st_dev == directory.stat().st_dev):
        raise ValueError("Secondary backup path must be a separate mounted filesystem")
    cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)
    name = datetime.now(timezone.utc).strftime("short-stay-%Y%m%dT%H%M%S%fZ.tar.gz")
    with tempfile.TemporaryDirectory(prefix=".backup-", dir=directory) as tmp:
        stage = Path(tmp)
        snapshot(source, stage)
        archive = stage / name
        with tarfile.open(archive, "w:gz") as bundle:
            for db in DATABASES:
                bundle.add(stage / db, arcname=db)
        sync_file(archive)
        verify_archive(archive)
        archive.replace(directory / name)
    if secondary:
        publish(directory / name, secondary)
    for location in [directory, *([secondary] if secondary else [])]:
        for path in location.iterdir():
            if ARCHIVE.fullmatch(path.name) and path.is_file() and not path.is_symlink():
                if path.stat().st_mtime < cutoff.timestamp():
                    path.unlink()
    print(f"Verified backup: {directory / name}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("/opt/short-stay-test/.test-data"))
    parser.add_argument("--destination", type=Path, default=Path("/var/backups/short-stay"))
    parser.add_argument("--secondary", default=os.environ.get("SHORT_STAY_BACKUP_SECONDARY", ""))
    parser.add_argument("--keep-days", type=int, default=14)
    parser.add_argument("--verify", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.verify:
        verify_archive(args.verify.resolve())
        print(f"Archive verified: {args.verify}", flush=True)
        return
    if args.keep_days < 1:
        parser.error("--keep-days must be at least 1")
    backup(args.source.resolve(), args.destination.resolve(),
           Path(args.secondary).resolve() if args.secondary else None, args.keep_days)


if __name__ == "__main__":
    main()
