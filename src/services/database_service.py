"""Database startup orchestration outside the compatibility facade."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable
import os

from src.diagnostics import phase
from src.models.amount_checks import verify_copied_facts, verify_restore_types
from src.models.connection import (
    create_backup, get_database_path, transaction, copy_database, connect,
    database_version_and_integrity, BackupInfo, DatabaseRestoreError, RestoreInfo,
    _allow_database_maintenance, restrict_database_writes,
)
from src.services.data_safety import SnapshotState, file_state, check_backup_file, previous_regular_backup
from src.models.migrations import (
    NewerDatabaseError, check_supported_schema, migrate_database, rebuild_import_history,
    verify_current_database,
)
from src.models.schema import SCHEMA_VERSION
from src.models.database_overview import read_overview
from src.models.repositories import require_empty_import_target
from src.services.historical_repair_service import HistoricalRepairService
from src.services.reconciliation_service import (
    ReconciliationReport,
    ReconciliationService,
)


def reconcile_database(db_path=None) -> ReconciliationReport:
    return ReconciliationService(db_path or get_database_path()).run()


def database_source_summary(path):
    info = read_overview(path)
    if None in (info.products, info.batches, info.quotes):
        return info.error or "无法读取业务摘要"
    return (f"schema {info.version} · 机型 {info.products} / 批次 {info.batches} / 报价 {info.quotes}"
            f" · 最近业务日期 {info.latest or '未知'}")


def current_database_is_empty(path):
    with closing(connect(path, read_only=True)) as conn:
        if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            return False
        try:
            require_empty_import_target(conn)
        except ValueError:
            return False
    return True


class StartupMode(Enum):
    NORMAL = "normal"
    READ_ONLY = "read_only"
    RECOVERY = "recovery"


@dataclass(frozen=True)
class StartupAssessment:
    mode: StartupMode
    path: Path
    report: ReconciliationReport | None = None
    migration_backup: BackupInfo | None = None
    failed_stage: str = ""
    error: Exception | None = None


def inspect_database_startup(db_path=None, *, allow_upgrade=True) -> StartupAssessment:
    """Classify startup without opening a write connection to a current-schema database."""
    path = Path(db_path or get_database_path()).resolve()
    stage = "数据库版本检查"
    migration_backup = None
    try:
        version = check_supported_schema(path)
        if version != SCHEMA_VERSION:
            if not allow_upgrade:
                raise DatabaseRestoreError("请重新启动以确认数据来源和数据库版本")
            stage = "数据库迁移"
            if version is not None:
                with closing(connect(path, read_only=True)) as conn:
                    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    required = {"products", "batches", "quotes", "customers", "suppliers", "payments"}
                    if not required.issubset(tables):
                        raise DatabaseRestoreError("所选文件缺少 StockMate 业务表，请核实数据库来源")
            migration_backup = migrate_database(path)
        stage = "结构、完整性和外键检查"
        with closing(connect(path, read_only=True)) as conn:
            conn.execute("BEGIN")
            verify_current_database(conn)
            stage = "业务对账"
            report = ReconciliationService(path).run(conn=conn)
    except Exception as exc:
        return StartupAssessment(StartupMode.RECOVERY, path, migration_backup=migration_backup,
                                 failed_stage=stage, error=exc)
    mode = StartupMode.NORMAL if report.is_clean else StartupMode.READ_ONLY
    return StartupAssessment(mode, path, report, migration_backup)


@dataclass
class BackupStatus:
    last_success: BackupInfo | None = None
    error: str = ""
    prior_verified: BackupInfo | None = None

    def run(self, path):
        try:
            backup = create_backup(path)
            if backup is None:
                raise FileNotFoundError("当前数据库文件不存在")
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__
            if not self.last_success and not self.prior_verified:
                self.prior_verified = previous_regular_backup(path)
            raise
        self.last_success = backup
        self.error = ""
        return backup


def finish_normal_startup(assessment: StartupAssessment, status=None) -> str:
    if assessment.mode is not StartupMode.NORMAL:
        raise DatabaseRestoreError("业务库尚未通过启动对账")
    return _backup_startup(assessment.path, assessment.migration_backup, "自动对账通过", status)


def initialize_database(
    db_path=None, *, confirm_supplier_balance_repair: Callable[[dict[int, int]], bool] | None = None,
    backup_status=None,
) -> tuple[bool, str]:
    path = Path(db_path or get_database_path())
    migration_backup = migrate_database(path)
    report = reconcile_database(path)
    reconciliation_note = "自动对账通过"
    if not report.is_clean:
        repair = HistoricalRepairService(path)
        balances = repair.preview_missing_supplier_balances() if confirm_supplier_balance_repair else {}
        if not balances or not confirm_supplier_balance_repair(balances):
            raise DatabaseRestoreError("启动对账失败，请核实业务库后重试。\n" + report.format_text())
        backup = repair.apply_missing_supplier_balances(balances)
        reconciliation_note = f"供应商余额已重算，自动对账通过；修复前备份: {backup.path.name}"
    return True, _backup_startup(path, migration_backup, reconciliation_note, backup_status)


def _backup_startup(path, migration_backup, reconciliation_note, status=None):
    try:
        regular_backup = (status or BackupStatus()).run(path)
        backup_note = f"备份成功: {regular_backup.path.name}"
    except Exception as exc:
        backup_note = f"备份失败: {exc}"
    migration_note = (
        f"；迁移备份: {migration_backup.path.name}" if migration_backup else ""
    )
    return f"数据库初始化成功{migration_note}；{reconciliation_note}；{backup_note}"


def import_json_into_empty_database(json_path, db_path) -> dict:
    """Low-level compatibility entry for an explicit staging destination, never merge."""
    from src.utils.json_export import read_json_backup, populate_json_database

    if db_path is None or Path(db_path).resolve() == get_database_path().resolve():
        raise ValueError("JSON 只能导入隔离空库，请使用完整备份恢复")
    document = read_json_backup(json_path)
    if Path(db_path).exists():
        conn = connect(db_path, read_only=True)
        try:
            require_empty_import_target(conn)
        finally:
            conn.close()
    migrate_database(db_path)
    with transaction(db_path) as conn:
        require_empty_import_target(conn)
        stats = populate_json_database(conn, document)
        rebuild_import_history(conn, document.get("schema_version", 0))
    return stats


@dataclass(frozen=True)
class PreparedRestore:
    source: Path
    staged: Path
    report: ReconciliationReport
    sha256: str
    target: Path
    states: tuple[SnapshotState, SnapshotState, SnapshotState]

    def require_unchanged(self, target):
        if target != self.target or self.states != tuple(file_state(p) for p in (self.source, self.staged, target)):
            raise DatabaseRestoreError("备份、预检副本或当前库已变化，请重新预检并确认。")


def _require_clean_database(path):
    version, integrity = database_version_and_integrity(path)
    if version != SCHEMA_VERSION or integrity != "ok":
        raise DatabaseRestoreError("恢复库版本或完整性检查失败")
    with closing(connect(path, read_only=True)) as conn:
        conn.execute("BEGIN")
        verify_current_database(conn)
        verify_restore_types(conn)
        report = ReconciliationService(path).run(conn=conn)
    if not report.is_clean:
        raise DatabaseRestoreError("恢复被阻止，当前库未替换。请先核对备份异常：\n" + report.format_text())
    return report


@contextmanager
def prepare_database_restore(backup_path, db_path=None, *, backup_format="sqlite", expected_schema=None,
                             expected_digest=None):
    """Validate a private snapshot before presenting any destructive confirmation."""
    source = Path(backup_path).expanduser().resolve()
    target = Path(db_path or get_database_path()).expanduser().resolve()
    if source == target or (source.is_file() and target.is_file() and source.samefile(target)):
        raise DatabaseRestoreError("备份文件不能与当前生产库相同")
    if not source.is_file():
        raise DatabaseRestoreError(f"备份文件不存在: {source}")
    with TemporaryDirectory(prefix="diaohuo-restore-") as folder:
        staged = Path(folder) / "prepared.db"
        try:
            initial = file_state(source)
            if not initial.main or (expected_digest and (initial.main.sha256 != expected_digest or initial.wal)):
                raise DatabaseRestoreError("所选备份与生成时的摘要不一致，请核对文件。")
            if backup_format == "json":
                import_json_into_empty_database(source, staged)
            elif backup_format == "sqlite":
                version, integrity = database_version_and_integrity(source)
                if version > SCHEMA_VERSION:
                    raise DatabaseRestoreError("备份版本高于程序支持的版本")
                if integrity != "ok":
                    raise DatabaseRestoreError("备份文件完整性检查失败")
                copy_database(source, staged)
                if expected_schema is not None and database_version_and_integrity(staged)[0] != expected_schema:
                    raise DatabaseRestoreError(f"请选择 schema {expected_schema} 的 SQLite 备份。")
                migrate_database(staged)
            else:
                raise ValueError("不支持的备份类型")
            report = _require_clean_database(staged)
            if initial != file_state(source):
                raise DatabaseRestoreError("备份在预检期间已变化，请重新选择。")
            prepared = PreparedRestore(source, staged, report, initial.main.sha256, target,
                                       (initial, file_state(staged), file_state(target)))
        except DatabaseRestoreError:
            raise
        except Exception as exc:
            raise DatabaseRestoreError(f"恢复预检失败，当前库未替换：{exc}") from exc
        yield prepared


def require_unused_trial_target(target: Path) -> None:
    traces = [target, target.with_name("source-confirmed-v1"), target.parent / "backup"]
    traces.extend(target.with_name(target.name + suffix) for suffix in ("-wal", "-shm", "-journal"))
    if any(os.path.lexists(path) for path in traces):
        raise DatabaseRestoreError("此 Windows 用户已有业务库或备份记录。请在新的试用账户或虚拟机中创建试用库。")


def create_trial_database(prepared: PreparedRestore, target: Path) -> None:
    """Publish a complete verified snapshot only into a previously unused profile."""
    require_unused_trial_target(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent, prefix="trial-") as folder:
        ready = Path(folder) / "ready.db"
        copy_database(prepared.staged, ready)
        _require_clean_database(ready)
        require_unused_trial_target(target)
        # Both operations fail if another process has just created the target.
        if os.name == "nt":
            ready.rename(target)
        else:
            os.link(ready, target)


class RestoreRollbackError(DatabaseRestoreError):
    """The UI must exit without resuming business operations."""


@phase("restore")
def apply_database_restore(prepared: PreparedRestore, db_path=None) -> RestoreInfo:
    """Bind the user's confirmation to the exact source, staging copy and target."""
    target = Path(db_path or get_database_path()).expanduser().resolve()
    with restrict_database_writes(target):
        return _apply_checked_restore(prepared, target)


def _apply_checked_restore(prepared: PreparedRestore, target: Path) -> RestoreInfo:
    try:
        _require_clean_database(prepared.staged)
    except Exception as exc:
        raise DatabaseRestoreError(f"预检副本复核失败，当前库未替换：{exc}") from exc
    existed = target.exists()
    try:
        check_supported_schema(target)
    except NewerDatabaseError as exc:
        raise DatabaseRestoreError(f"目标库版本过高，禁止替换。\n{exc}") from exc
    except Exception as exc:
        raise DatabaseRestoreError(f"目标库版本检查失败，当前库未替换。\n{exc}") from exc
    safety = None
    try:
        prepared.require_unchanged(target)
        safety = create_backup(target, prefix="pre_restore", retain=False)
        if existed and safety is None:
            raise DatabaseRestoreError("无法创建恢复前安全备份")
        if safety:
            check_backup_file(safety.path, safety.sha256)
        prepared.require_unchanged(target)
    except DatabaseRestoreError as exc:
        raise DatabaseRestoreError(str(exc), safety) from exc
    except Exception as exc:
        raise DatabaseRestoreError(f"恢复前备份失败，当前库未替换：{exc}", safety) from exc
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with _allow_database_maintenance(target):
            copy_database(prepared.staged, target)
        _require_clean_database(target)
        with closing(connect(prepared.staged, read_only=True)) as source, \
                closing(connect(target, read_only=True)) as restored:
            source.execute("BEGIN")
            restored.execute("BEGIN")
            verify_copied_facts(source, restored)
    except Exception as exc:
        if safety:
            try:
                check_backup_file(safety.path, safety.sha256)
                with _allow_database_maintenance(target):
                    copy_database(safety.path, target)
                if database_version_and_integrity(target)[1] != "ok":
                    raise ValueError("安全备份回滚完整性检查失败")
            except Exception as rollback:
                raise RestoreRollbackError(f"恢复失败且回滚失败，停止使用并联系支持：{exc}；{rollback}", safety) from exc
        elif not existed:
            try:
                for path in (target, Path(str(target) + "-wal"), Path(str(target) + "-shm")):
                    path.unlink(missing_ok=True)
            except OSError as rollback:
                raise RestoreRollbackError(f"原目标不存在，清理失败，请联系支持：{rollback}") from exc
            raise DatabaseRestoreError(f"恢复失败，原目标不存在，已清理本次新建文件：{exc}") from exc
        raise DatabaseRestoreError(f"恢复失败，已还原恢复前状态：{exc}", safety) from exc
    return RestoreInfo(prepared.source, prepared.sha256, safety)


def restore_database(backup_path, db_path=None, *, backup_format="sqlite") -> RestoreInfo:
    """Programmatic full restore; UI uses prepare/apply to preview before confirmation."""
    with prepare_database_restore(backup_path, db_path, backup_format=backup_format) as prepared:
        return apply_database_restore(prepared, db_path)
