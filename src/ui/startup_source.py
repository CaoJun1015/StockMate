"""Explicit first-run selection before business initialization."""
import hashlib
import os
import sys
from pathlib import Path
from uuid import uuid4

from PyQt6.QtWidgets import QFileDialog, QInputDialog, QMessageBox

from src import diagnostics
from src.models.connection import (
    connect, copy_database, get_app_path, get_database_path, database_version_and_integrity, file_sha256,
    require_no_pending_restore,
)
from src.models.migrations import NewerDatabaseError, check_supported_schema
from src.models.schema import SCHEMA_VERSION
from src.services.data_safety import candidate_paths
from src.services.database_service import (
    apply_database_restore, create_trial_database, current_database_is_empty, database_source_summary,
    prepare_database_restore, require_unused_trial_target,
)


def _candidate_paths(target):
    paths = candidate_paths(target, get_app_path())
    found = {}
    for label, path in paths:
        path = path.resolve()
        if path.is_file() and path not in found:
            found[path] = label
    return found


def candidates(target):
    found = _candidate_paths(target)
    for path, label in found.items():
        try:
            details = database_source_summary(path)
        except Exception:
            details = "无法读取业务摘要"
        found[path] = f"{label} · {details} · {path}"
    return found


def _legacy_signature(target):
    # The receipt remembers only the legacy files presented to the user.
    files = []
    for path in _candidate_paths(target):
        if path != target:
            wal = Path(str(path) + "-wal")
            for file in (path, wal):
                try:
                    stat = file.stat()
                except OSError:
                    continue
                files.append((str(file), stat.st_ino, stat.st_size, stat.st_mtime_ns))
    if files:
        return hashlib.sha256(repr(sorted(files)).encode("utf-8")).digest()


def select_trial_backup():
    target = get_database_path()
    require_unused_trial_target(target)
    filename, _ = QFileDialog.getOpenFileName(None, "选择旧版生成的 schema 4 SQLite 备份", "", "SQLite (*.db);;所有文件 (*)")
    if not filename:
        return False
    with prepare_database_restore(filename, target, expected_schema=4) as prepared:
        message = (
            f"备份：{prepared.source}\n试用库：{target}\n\n"
            f"副本已升级到 schema {SCHEMA_VERSION}。{prepared.report.format_text()}\n\n"
            "请确认当前是专用试用账户。继续后，试用操作将保存在上述试用库中。"
        )
        if QMessageBox.question(None, "创建独立试用库", message, defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return False
        create_trial_database(prepared, target)
    diagnostics.describe_database(target, "local_appdata" if getattr(sys, "frozen", False) else "source",
                                  SCHEMA_VERSION, SCHEMA_VERSION)
    return True


def select_source():
    target = get_database_path()
    require_no_pending_restore(target.resolve())
    marker = target.with_name("source-confirmed-v1")
    frozen = getattr(sys, "frozen", False)
    confirmed = frozen and marker.is_file() and target.is_file()
    signature = None
    if frozen and (not confirmed or current_database_is_empty(target)):
        signature = _legacy_signature(target)
    receipt = target.with_name("empty-source-choice-v1")
    reconsider = (confirmed and signature is not None and
                  not (receipt.is_file() and receipt.read_bytes() == signature))
    keep_standard = False
    if frozen and (not confirmed or reconsider):
        found = candidates(target)
        options = list(found.values()) + ["手动定位旧库…"]
        if not target.exists():
            options.append("首次使用，创建空库")
        prompt = "请选择实际使用的业务库。旧版用户请先关闭旧程序；若列表缺少旧库，请手动定位。"
        if reconsider:
            prompt = "当前标准库没有业务记录，检测到其他位置的数据库。请核对下列路径和记录数，再选择要使用的库。"
        choice, ok = QInputDialog.getItem(None, "选择权威业务库", prompt, options, -1, False)
        if not ok or choice not in options:
            return False
        source = next((p for p, label in found.items() if label == choice), None)
        if choice == "手动定位旧库…":
            filename, _ = QFileDialog.getOpenFileName(None, "定位旧业务库", "", "SQLite (*.db);;所有文件 (*)")
            if not filename:
                return False
            source = Path(filename).resolve()
        keep_standard = signature is not None and (source == target or choice == "首次使用，创建空库")
        if source and source != target:
            require_no_pending_restore(source.resolve())
            check_supported_schema(source)
            check_supported_schema(target)
            backup = target.parent / "backup" / f"legacy_{uuid4().hex}.db"
            backup.parent.mkdir(parents=True, exist_ok=True)
            copy_database(source, backup)
            if database_version_and_integrity(backup)[1] != "ok":
                raise ValueError("旧库快照完整性检查失败")
            with prepare_database_restore(backup, target) as prepared:
                text = (f"旧库：{source}\n验证备份：{backup}\nSHA-256：{file_sha256(backup)}\n"
                        f"当前：{database_source_summary(target) if target.exists() else '将新建数据库'}\n"
                        f"切换后：{database_source_summary(prepared.staged)}\n"
                        f"隔离升级和对账通过，未逐笔比较，数量相同也可能内容不同。\n"
                        f"整库切换到：{target}\n已有目标库会先备份，切换不会合并数据。继续？")
                if QMessageBox.question(None, "确认整库切换", text, defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                    return False
                apply_database_restore(prepared, target)
    source = "local_appdata" if frozen else ("env_override" if os.environ.get("DIAOHUO_DATA_DIR") else "source")
    try:
        actual = check_supported_schema(target)
    except NewerDatabaseError as exc:
        diagnostics.describe_database(target, source, exc.actual, SCHEMA_VERSION)
        raise
    except Exception:
        diagnostics.describe_database(target, source, None, SCHEMA_VERSION)
        raise
    if target.is_file() and frozen:
        conn = connect(target, read_only=True)
        try:
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"products", "batches", "quotes"}.issubset(names):
                raise ValueError("所选标准库缺少业务表，请核实数据来源。")
        finally:
            conn.close()
    diagnostics.describe_database(target, source, actual, SCHEMA_VERSION)
    if keep_standard:
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_bytes(signature)
    return True
