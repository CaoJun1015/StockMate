"""Smoke test only in Windows Sandbox or a managed disposable low-integrity profile."""
from contextlib import closing
import ctypes
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.models.migrations import migrate_database
from src.models.schema import SCHEMA_VERSION


def require_isolation():
    local = Path(os.environ["LOCALAPPDATA"]).resolve()
    sandbox = os.environ.get("USERNAME", "").lower() == "wdagutilityaccount"
    managed = (local.name.startswith("#!sandbox.") and "AC" in local.parts
               and b"S-1-16-4096" in subprocess.check_output(["whoami", "/groups"]))
    hosted = (os.environ.get("GITHUB_ACTIONS") == "true"
              and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
              and os.environ.get("USERNAME", "").lower() == "runneradmin")
    if not (sandbox or managed or hosted):
        raise RuntimeError("请在 Windows Sandbox 或受管低完整性隔离配置中运行。")
    if (local / "StockMate").exists():
        raise RuntimeError("隔离配置已含 StockMate 数据，请使用新的隔离环境。")
    return local


def main():
    local = require_isolation()
    exe = Path(sys.argv[1]).resolve(strict=True)
    env = os.environ.copy()
    env.pop("DIAOHUO_DATA_DIR", None)
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        output = Path(folder) / "diagnostics.zip"
        subprocess.run([str(exe), "--export-diagnostics", str(output)], env=env, check=True, timeout=90)
        with ZipFile(output) as bundle:
            info = json.loads(bundle.read("environment.json"))
            assert bundle.testzip() is None and len(info["build_id"]) == 32
        # Keep the destination open without delete sharing to verify WinError 5/32.
        import hashlib
        previous_hash = hashlib.sha256(output.read_bytes()).digest()
        with output.open("rb"):
            blocked = subprocess.run([str(exe), "--export-diagnostics", str(output)], env=env, timeout=90)
        assert blocked.returncode == 2
        assert hashlib.sha256(output.read_bytes()).digest() == previous_hash
        assert not list(output.parent.glob("*.tmp"))
        standard = local / "StockMate"
        db = standard / "diaohuo.db"
        assert not db.exists(), "纯诊断导出意外初始化数据库"
        # An already-confirmed schema-7 fixture exercises the normal main window.
        migrate_database(db)
        (standard / "source-confirmed-v1").touch()
        process = subprocess.Popen([str(exe)], env=env)
        try:
            for _ in range(120):
                if process.poll() is not None:
                    raise RuntimeError(f"主窗口提前退出 {process.returncode}")
                if list((standard / "backup").glob("diaohuo_backup_*.db")):
                    break
                time.sleep(.5)
            else:
                raise RuntimeError("未观察到启动备份")
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
                assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
                assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            # The one-file bootloader owns a child. Close only matching child windows.
            import ctypes.wintypes as w
            user = ctypes.WinDLL("user32", use_last_error=True)
            callback = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
            user.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
            user.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
            user.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
            user.EnumWindows.argtypes = [callback, w.LPARAM]
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            class ProcessEntry(ctypes.Structure):
                _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD),
                            ("heap", ctypes.c_size_t), ("module", w.DWORD), ("threads", w.DWORD),
                            ("parent", w.DWORD), ("priority", w.LONG), ("flags", w.DWORD),
                            ("exe", w.WCHAR * 260)]
            kernel.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
            kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
            kernel.CloseHandle.argtypes = [w.HANDLE]
            children = set()
            snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
            try:
                entry = ProcessEntry()
                entry.size = ctypes.sizeof(entry)
                for fn in (kernel.Process32FirstW, kernel.Process32NextW):
                    fn.argtypes = [w.HANDLE, ctypes.POINTER(ProcessEntry)]
                more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
                while more:
                    if entry.parent == process.pid:
                        children.add(entry.pid)
                    more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
            finally:
                kernel.CloseHandle(snapshot)
            def close_window(hwnd, unused):
                pid = w.DWORD()
                user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value in children | {process.pid}:
                    title = ctypes.create_unicode_buffer(256)
                    user.GetWindowTextW(hwnd, title, len(title))
                    if "StockMate v" in title.value:
                        user.PostMessageW(hwnd, 0x0010, 0, 0)
                return True
            for _ in range(30):
                user.EnumWindows(callback(close_window), 0)
                if process.poll() is not None:
                    break
                time.sleep(.5)
            assert process.wait(timeout=5) == 0
        finally:
            if process.poll() is None:
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], check=True)
        print("单文件导出、构建标识、固定目录启动、备份、完整性、正常退出通过", info["build_id"])


if __name__ == "__main__":
    main()
