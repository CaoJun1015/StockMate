"""SQLite connection, transaction, path, and backup infrastructure."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import sys
from collections import Counter
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
from typing import Iterator

from src.diagnostics import transaction_event
from src.models.write_guard import register_writer


def get_app_path() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def get_data_dir() -> Path:
    override = os.environ.get("DIAOHUO_DATA_DIR")
    if override and not getattr(sys, "frozen", False):
        return Path(override).expanduser().resolve()
    if getattr(sys, "frozen", False):
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
        return (base / "StockMate").resolve()
    return get_app_path() / "data"


def get_database_path() -> Path:
    return get_data_dir() / "diaohuo.db"


def get_backup_dir() -> Path:
    return get_data_dir() / "backup"


DB_PATH = str(get_database_path())
BACKUP_DIR = str(get_backup_dir())
MAX_BACKUPS = 30


class DatabaseWriteBlocked(PermissionError):
    """The desktop session has restricted writes to this database."""


class PendingRestore(DatabaseWriteBlocked):
    """This target may belong to an interrupted or failed replacement."""


def pending_restore_path(target: Path) -> Path:
    return target.with_name(target.name + ".restore-pending")


def require_no_pending_restore(target: Path) -> None:
    # Even a truncated, unreadable or dangling marker means "stop". Do not
    # infer which shop is authoritative from a healthy SQLite file.
    marker = pending_restore_path(target)
    try:
        marker.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise PendingRestore(f"无法核实恢复状态，已停写。请保留现场：{marker}") from exc
    raise PendingRestore(f"上次整库恢复尚未核实，已停写。请保留标记 {marker} 和备份目录 {target.parent / 'backup'}")


_restricted_databases: Counter[Path] = Counter()
_failed_restores: set[Path] = set()
_write_lock = RLock()
_write_epochs: Counter[Path] = Counter()
_workspaces: dict[Path, set] = {}
_paused: dict[Path, str] = {}


@contextmanager
def watch_business_database(db_path, on_pause):
    """Keep a detected discrepancy latched for the lifetime of the desktop session."""
    path = Path(db_path).resolve()
    with _write_lock:
        _workspaces.setdefault(path, set()).add(on_pause)
        reason = _paused.get(path)
    try:
        if reason:
            on_pause(reason)
        yield
    finally:
        with _write_lock:
            _workspaces[path].remove(on_pause)
            if not _workspaces[path]:
                del _workspaces[path]
                _paused.pop(path, None)


def pause_business_writes(db_path, reason):
    """A trial, an unrelated file or a standalone check cannot lock the active shop."""
    if isinstance(db_path, sqlite3.Connection):
        db_path = db_path.execute("PRAGMA database_list").fetchone()[2]
        if not db_path:  # in-memory preview
            return
    path = Path(db_path or get_database_path()).resolve()
    with _write_lock:
        if path not in _workspaces or path in _paused:
            return
        _paused[path] = reason
        _write_epochs[path] += 1
        listeners = tuple(_workspaces[path])
    for notify in listeners:
        notify(reason)


def stop_after_failed_restore(path: Path) -> None:
    # A double failure is fatal for this process, including maintenance retries.
    with _write_lock:
        _failed_restores.add(path.resolve())

_maintenance_target: ContextVar[Path | None] = ContextVar("maintenance_target", default=None)
_restore_target: ContextVar[Path | None] = ContextVar("restore_target", default=None)


@contextmanager
def restrict_database_writes(db_path):
    path = Path(db_path).resolve()
    with _write_lock:
        _write_epochs[path] += 1
        _restricted_databases[path] += 1
    try:
        yield
    finally:
        with _write_lock:
            _restricted_databases[path] -= 1
            if not _restricted_databases[path]:
                del _restricted_databases[path]


@contextmanager
def _allow_database_maintenance(db_path, *, restoring=False):
    """For verified repair and whole-database replacement services only."""
    target = Path(db_path or get_database_path()).resolve()
    token = _maintenance_target.set(target)
    restore = _restore_target.set(target if restoring else None)
    try:
        yield
    finally:
        _restore_target.reset(restore)
        _maintenance_target.reset(token)


def _require_database_write(target: Path, epoch=None) -> int:
    if _restore_target.get() != target:
        require_no_pending_restore(target)
    with _write_lock:
        if target in _failed_restores:
            raise DatabaseWriteBlocked("恢复与回滚均失败，已停止该库写入，请保留现场并退出")
        current = _write_epochs[target]
        if epoch is not None and epoch != current:
            raise DatabaseWriteBlocked("核对或维护期间写入已暂停，本次未保存。请重新核实原单。")
        if (_restricted_databases[target] or target in _paused) and _maintenance_target.get() != target:
            raise DatabaseWriteBlocked("当前业务库处于只读保护，本次未保存。请先核对数据并重新启动。")
        return current


def connect(db_path: str | os.PathLike[str] | None = None, *, read_only: bool = False) -> sqlite3.Connection:
    path = Path(db_path or get_database_path())
    if not read_only:
        path = path.resolve()
        epoch = _require_database_write(path)
        maintenance = _maintenance_target.get() == path

        def allowed():
            if _restore_target.get() != path:
                try:
                    require_no_pending_restore(path)
                except PendingRestore:
                    return False
            with _write_lock:
                return (path not in _failed_restores and epoch == _write_epochs[path]
                        and (not maintenance or _maintenance_target.get() == path))

        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        register_writer(conn, allowed=allowed)
    else:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    if not read_only:
        conn.execute("PRAGMA journal_mode=WAL")
    return conn


@contextmanager
def read_snapshot(db_path=None, *, conn=None):
    """Use the caller's read transaction or own a new read-only snapshot."""
    if conn is not None:
        yield conn
        return
    with closing(connect(db_path, read_only=True)) as reader:
        reader.execute("BEGIN")
        yield reader


@contextmanager
def isolated_preview(source):
    """Clone a read snapshot for disposable maintenance trials, including committed WAL."""
    trial = sqlite3.connect(":memory:")
    try:
        register_writer(trial)
        trial.row_factory = sqlite3.Row
        source.backup(trial)
        trial.execute("PRAGMA foreign_keys=ON")
        yield trial
    finally:
        trial.close()


@contextmanager
def transaction(
    db_path: str | os.PathLike[str] | None = None,
    *,
    immediate: bool = True,
) -> Iterator[sqlite3.Connection]:
    target = Path(db_path or get_database_path()).resolve()
    epoch = _require_database_write(target)
    conn = connect(target)
    try:
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        transaction_event("started")
        try:
            _require_database_write(target, epoch)
            yield conn
            # Serialize the final decision with review/maintenance admission.
            with _write_lock:
                _require_database_write(target, epoch)
                conn.commit()
        except BaseException:
            active = conn.in_transaction
            try:
                conn.rollback()
            except BaseException:
                transaction_event("unknown")
                raise
            transaction_event("rolled_back" if active else "unknown")
            raise
        transaction_event("committed")
    finally:
        conn.close()


@dataclass(frozen=True)
class BackupInfo:
    path: Path
    sha256: str


@dataclass(frozen=True)
class RestoreInfo:
    restored_from: Path
    restored_sha256: str
    safety_backup: BackupInfo | None


class DatabaseRestoreError(RuntimeError):
    def __init__(self, message: str, safety_backup: BackupInfo | None = None):
        super().__init__(message)
        self.safety_backup = safety_backup


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_BACKUP_STAMP = "%Y%m%d_%H%M%S_%f"


def _dated_backups(folder: Path, prefix: str) -> Iterator[tuple[datetime, Path]]:
    for path in folder.glob(f"{prefix}_????????_??????_??????.db"):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            stamp = datetime.strptime(path.stem[len(prefix) + 1:], _BACKUP_STAMP)
        except ValueError:
            continue
        yield stamp, path


def _publish_backup(staged: Path, folder: Path, prefix: str) -> Path:
    # Keep the existing sortable names. Starting after the newest avoids reusing
    # a name freed by rotation while the clock is still on the same tick.
    stamp = datetime.now()
    tick = timedelta(microseconds=1)
    latest = max(_dated_backups(folder, prefix), default=None)
    if latest and stamp <= latest[0]:
        stamp = latest[0] + tick
    while True:
        target = folder / f"{prefix}_{stamp.strftime(_BACKUP_STAMP)}.db"
        if os.path.lexists(pending_restore_path(target)):
            stamp += tick
            continue
        if any(os.path.lexists(str(target) + suffix) for suffix in ("-wal", "-shm", "-journal")):
            stamp += tick
            continue
        try:
            # A concurrent writer may have won the name since the directory scan.
            if os.name == "nt":
                staged.rename(target)  # Windows rename refuses an existing destination.
            else:
                os.link(staged, target)
        except FileExistsError:
            stamp += tick
            continue
        return target


def create_backup(
    db_path: str | os.PathLike[str] | None = None,
    *,
    prefix: str = "diaohuo_backup",
    retain: bool = True,
) -> BackupInfo | None:
    """Create a WAL-safe SQLite backup and verify the resulting database."""
    source_path = Path(db_path or get_database_path())
    if not source_path.exists():
        return None

    backup_dir = source_path.parent / "backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=backup_dir, prefix=".stockmate-") as folder:
        staged = Path(folder) / "snapshot.db"
        copy_database(source_path, staged)
        with closing(connect(staged, read_only=True)) as snapshot:
            check = snapshot.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise sqlite3.DatabaseError(f"备份完整性检查失败: {check}")
        digest = file_sha256(staged)
        target = _publish_backup(staged, backup_dir, prefix)

    if retain and prefix == "diaohuo_backup":
        backups = sorted(_dated_backups(backup_dir, prefix), reverse=True)
        for _, old in backups[MAX_BACKUPS:]:
            if not os.path.lexists(pending_restore_path(old)):
                old.unlink(missing_ok=True)

    return BackupInfo(target, digest)


def database_version_and_integrity(path: Path) -> tuple[int, str]:
    conn = connect(path, read_only=True)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"products", "batches", "quotes"}.issubset(tables):
            raise DatabaseRestoreError("文件不是调货助手数据库备份")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        return int(version), str(integrity)
    finally:
        conn.close()


def copy_database(source_path: Path, destination_path: Path) -> None:
    _require_database_write(destination_path.resolve())
    source = connect(source_path, read_only=True)
    destination = sqlite3.connect(destination_path)
    try:
        source.backup(destination)
        destination.commit()
    finally:
        destination.close()
        source.close()

