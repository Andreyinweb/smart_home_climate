# app/services/backup_service.py

import asyncio
from datetime import datetime
import logging
from pathlib import Path
import sqlite3
from typing import Optional, Union

from app.core.config import settings

work_log = logging.getLogger("climat_app.backup_service")

_backup_lock: Optional[asyncio.Lock] = None


def _get_backup_lock() -> asyncio.Lock:
    """Return a lazily initialized asyncio lock guarding concurrent backup runs."""
    global _backup_lock
    if _backup_lock is None:
        _backup_lock = asyncio.Lock()
    return _backup_lock


def _resolve_backup_path(dst_dir: Path, name: str, ext: str) -> Path:
    """Build a unique backup file path using YYYYMMDD_HHMMSS timestamp."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = dst_dir / f"{name}_{timestamp}{ext}"
    if not candidate.exists():
        return candidate

    counter = 1
    while True:
        numbered = dst_dir / f"{name}_{timestamp}_{counter}{ext}"
        if not numbered.exists():
            return numbered
        counter += 1


def create_backup(
    source_file: Optional[Union[str, Path]] = None,
    backup_dir: Optional[Union[str, Path]] = None,
    max_backups: int = 100,
    max_daily_backups: Optional[int] = None,
) -> Optional[Path]:
    """
    Create a hot SQLite backup via the Online Backup API and rotate old backups.

    Writes to a temporary file first and renames atomically after closing both
    connections so incomplete backup files are never left in the backup directory.
    """
    src_conn: Optional[sqlite3.Connection] = None
    dst_conn: Optional[sqlite3.Connection] = None
    tmp_path: Optional[Path] = None

    try:
        src_path = Path(source_file) if source_file else settings.db_path
        dst_dir = Path(backup_dir) if backup_dir else settings.backup

        if not src_path.is_file():
            raise FileNotFoundError(f"Database file not found: {src_path}")

        dst_dir.mkdir(parents=True, exist_ok=True)
        name, ext = src_path.stem, src_path.suffix

        if max_daily_backups is not None:
            if max_daily_backups <= 0:
                work_log.debug(
                    f"Daily backup skipped (max_daily_backups={max_daily_backups})."
                )
                return None

            today_str = datetime.now().strftime("%Y%m%d")
            prefix_today = f"{name}_{today_str}_"
            today_backups = [
                f
                for f in dst_dir.iterdir()
                if f.is_file()
                and f.name.startswith(prefix_today)
                and f.name.endswith(ext)
            ]
            if len(today_backups) >= max_daily_backups:
                work_log.debug(
                    f"Daily backup limit reached ({len(today_backups)}/{max_daily_backups}). Backup skipped."
                )
                return None

        backup_path = _resolve_backup_path(dst_dir, name, ext)
        tmp_path = dst_dir / f".{backup_path.name}.tmp"

        # Online Backup API reads committed pages across both main DB and WAL safely.
        src_conn = sqlite3.connect(src_path, timeout=10.0)
        dst_conn = sqlite3.connect(tmp_path)

        with dst_conn:
            src_conn.backup(dst_conn)

        dst_conn.close()
        dst_conn = None
        src_conn.close()
        src_conn = None

        tmp_path.replace(backup_path)
        tmp_path = None

        if max_backups >= 1:
            prefix = f"{name}_"
            backups = sorted(
                [
                    f
                    for f in dst_dir.iterdir()
                    if f.is_file()
                    and not f.name.startswith(".")
                    and f.name.startswith(prefix)
                    and f.name.endswith(ext)
                ],
                key=lambda p: p.name,
            )

            if len(backups) > max_backups:
                for old_backup in backups[:-max_backups]:
                    if old_backup != backup_path:
                        old_backup.unlink(missing_ok=True)
                        work_log.info(f"Removed old backup: {old_backup.name}")

        work_log.info(f"Database backup created: {backup_path}")
        return backup_path

    except Exception as exc:
        work_log.error(f"Failed to create database backup: {exc}")
        return None

    finally:
        for conn in (dst_conn, src_conn):
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass


async def create_backup_async(
    source_file: Optional[Union[str, Path]] = None,
    backup_dir: Optional[Union[str, Path]] = None,
    max_backups: int = 100,
    max_daily_backups: Optional[int] = None,
) -> Optional[Path]:
    """Run create_backup in a worker thread without overlapping concurrent runs."""
    lock = _get_backup_lock()
    if lock.locked():
        work_log.debug("Backup is already running. Concurrent request skipped.")
        return None

    async with lock:
        return await asyncio.to_thread(
            create_backup,
            source_file,
            backup_dir,
            max_backups,
            max_daily_backups,
        )
    