"""Backup inspection and explicit export, independent of the startup source choice."""
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from sqlite3 import Error as SQLiteError
from tempfile import TemporaryDirectory
import os

from src.models.connection import (
    BackupInfo, copy_database, database_version_and_integrity, file_sha256, get_app_path,
    require_no_pending_restore,
)
from src.models.database_overview import DatabaseOverview, read_overview


def candidate_paths(target, app_path=None):
    paths = [("标准目录", target), ("程序旁 data", (app_path or get_app_path()) / "data/diaohuo.db")]
    override = os.environ.get("DIAOHUO_DATA_DIR")
    if override:
        paths.append(("历史环境变量", Path(override).expanduser() / "diaohuo.db"))
    return paths


def other_sources(target, paths):
    seen = {Path(target).resolve()}
    results = []
    for label, path in paths:
        try:
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            resolved.stat()
        except FileNotFoundError:
            continue
        except (RuntimeError, OSError) as exc:
            results.append((label, DatabaseOverview(path, "", error=f"无法访问：{exc}")))
            continue
        results.append((label, read_overview(resolved)))
    return results


@dataclass(frozen=True)
class FileStamp:
    identity: int
    size: int
    modified_ns: int
    sha256: str


@dataclass(frozen=True)
class SnapshotState:
    main: FileStamp | None
    wal: FileStamp | None


def file_state(path) -> SnapshotState:
    """Include committed WAL changes even if the main file hasn't been checkpointed."""
    result = []
    for file in (path, Path(str(path) + "-wal")):
        try:
            info = file.stat()
        except FileNotFoundError:
            result.append(None)
            continue
        if file != path and not info.st_size:
            result.append(None)
        else:
            result.append(FileStamp(info.st_ino, info.st_size, info.st_mtime_ns, file_sha256(file)))
    return SnapshotState(*result)


def export_database_copy(source, destination):
    """Only publish an integrity-checked snapshot, never replace any existing file."""
    source = Path(source).resolve(strict=True)
    target = Path(destination).absolute()
    if target.suffix.lower() != ".db" or ":" in target.name:
        raise ValueError("请选择新的 .db 文件")
    require_no_pending_restore(target.resolve())
    if target.resolve() == source or any(os.path.lexists(str(target) + suffix)
                                         for suffix in ("", "-wal", "-shm", "-journal")):
        raise FileExistsError("目标文件或关联文件已存在，请另存为新文件")
    with TemporaryDirectory(dir=target.parent, prefix=".stockmate-") as folder:
        staged = Path(folder) / "snapshot.db"
        copy_database(source, staged)
        if database_version_and_integrity(staged)[1] != "ok":
            raise ValueError("副本完整性检查失败")
        digest = file_sha256(staged)
        require_no_pending_restore(target.resolve())
        if os.name == "nt":
            staged.rename(target)  # Windows refuses a destination created during export.
        else:
            os.link(staged, target)
    return BackupInfo(target, digest)


@dataclass(frozen=True)
class BackupRecord:
    overview: DatabaseOverview
    kind: str
    time: str
    generated: bool


def backup_metadata(path):
    name = path.stem
    kind = "外部文件"
    for prefix, label in (("diaohuo_backup_", "常规备份"), ("pre_restore_", "恢复前"),
                          ("pre_migration_", "迁移前"), ("pre_historical_repair_", "修复前"),
                          ("legacy_", "旧库留存")):
        if name.startswith(prefix):
            kind = label
            break
    try:
        stamp = datetime.strptime("_".join(name.split("_")[-3:]), "%Y%m%d_%H%M%S_%f")
        generated = kind != "外部文件"
    except ValueError:
        generated = False
    if not generated:
        stamp = datetime.fromtimestamp(path.stat().st_mtime)
    return kind, stamp.strftime("%Y-%m-%d %H:%M:%S"), generated


def backup_history(target):
    directory = Path(target).parent / "backup"
    records = []
    for path in directory.glob("*.db"):
        if path.is_file():
            try:
                records.append(BackupRecord(read_overview(path), *backup_metadata(path)))
            except FileNotFoundError:
                continue
    return sorted(records, key=lambda item: (item.time, item.overview.path.name), reverse=True)


def check_backup_file(path, expected=None):
    before = file_state(path)
    if before.main is None:
        raise FileNotFoundError("备份文件已不存在")
    if database_version_and_integrity(path)[1] != "ok":
        raise ValueError("完整性检查失败")
    if before != file_state(path):
        raise ValueError("检查期间文件发生变化，请重试")
    digest = before.main.sha256
    if expected and (digest != expected or before.wal):
        raise ValueError("文件与原备份摘要不一致或包含额外的 WAL 数据")
    return digest


def previous_regular_backup(path):
    """On a failed startup attempt, only report a prior file we could actually verify."""
    folder = Path(path).parent / "backup"
    try:
        paths = sorted(folder.glob("diaohuo_backup_*.db"), reverse=True)
    except OSError:
        return None
    for candidate in paths:
        try:
            return BackupInfo(candidate, check_backup_file(candidate))
        except (OSError, ValueError, RuntimeError, SQLiteError):
            continue
    return None
