"""Rolling 30-day retention for logs, snapshots, webhook deliveries, and backup files."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db import connection
from django.utils import timezone

from core.time_utils import ist_now
from operations.models import AuditLog, DeliveryLog, WebhookDelivery
from scheduling.models import ScheduleSnapshot

BACKUP_SUFFIXES = {".sql", ".sqlite3", ".dump", ".backup"}


def retention_cutoff(*, now=None, retention_days: int | None = None):
    current = now or timezone.now()
    days = settings.RETENTION_DAYS if retention_days is None else retention_days
    return current - timedelta(days=days)


def purge_old_history(*, now=None, retention_days: int | None = None, backup_dir: Path | None = None) -> dict:
    """Delete operational history and backup files older than the retention window."""
    cutoff = retention_cutoff(now=now, retention_days=retention_days)
    counts = {
        "audit_logs": AuditLog.objects.filter(timestamp__lt=cutoff).delete(allow_purge=True)[0],
        "delivery_logs": DeliveryLog.objects.filter(timestamp__lt=cutoff).delete()[0],
        "schedule_snapshots": ScheduleSnapshot.objects.filter(created_at__lt=cutoff).delete()[0],
        "webhook_deliveries": WebhookDelivery.objects.filter(created_at__lt=cutoff).delete()[0],
        "backup_files": purge_old_backups(cutoff, backup_dir=backup_dir),
        "cutoff": cutoff.isoformat(),
    }
    return counts


def purge_old_backups(cutoff, *, backup_dir: Path | None = None) -> int:
    directory = Path(backup_dir or settings.BACKUP_DIR)
    if not directory.exists():
        return 0
    cutoff_ts = cutoff.timestamp()
    removed = 0
    for path in directory.iterdir():
        if not path.is_file() or path.suffix.lower() not in BACKUP_SUFFIXES:
            continue
        if path.stat().st_mtime < cutoff_ts:
            path.unlink()
            removed += 1
    return removed


def backup_database(dest_dir: Path | None = None) -> Path:
    """Write a timestamped database backup into BACKUP_DIR (sqlite backup or pg_dump)."""
    directory = Path(dest_dir or settings.BACKUP_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = ist_now().strftime("%Y%m%d-%H%M%S")
    engine = settings.DATABASES["default"]["ENGINE"]
    if "sqlite" in engine:
        dest = directory / f"schedule-{stamp}.sqlite3"
        backup_sqlite(dest)
        return dest
    if "postgres" in engine:
        dest = directory / f"schedule-{stamp}.sql"
        backup_postgres(dest)
        return dest
    raise RuntimeError(f"Unsupported database engine for backup: {engine}")


def backup_sqlite(dest: Path) -> None:
    db_name = str(settings.DATABASES["default"]["NAME"])
    if db_name and db_name != ":memory:" and "mode=memory" not in db_name:
        src_conn = sqlite3.connect(db_name)
        dest_conn = sqlite3.connect(dest)
        try:
            src_conn.backup(dest_conn)
        finally:
            dest_conn.close()
            src_conn.close()
        return

    connection.ensure_connection()
    raw = connection.connection
    # SQLite's online backup API deadlocks when called on a connection with an open
    # uncommitted write transaction; for in-memory test DBs, dump SQL statements instead.
    if raw.in_transaction:
        dest.write_text("\n".join(raw.iterdump()), encoding="utf-8")
        return
    dest_conn = sqlite3.connect(dest)
    try:
        raw.backup(dest_conn)
    finally:
        dest_conn.close()


def backup_postgres(dest: Path) -> None:
    import os
    import subprocess

    db = settings.DATABASES["default"]
    env = os.environ.copy()
    if db.get("PASSWORD"):
        env["PGPASSWORD"] = db["PASSWORD"]
    cmd = ["pg_dump", "--no-owner", "--file", str(dest), db["NAME"]]
    if db.get("USER"):
        cmd.extend(["--username", db["USER"]])
    if db.get("HOST"):
        cmd.extend(["--host", db["HOST"]])
    if db.get("PORT"):
        cmd.extend(["--port", str(db["PORT"])])
    subprocess.run(cmd, check=True, env=env)
