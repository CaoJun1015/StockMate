"""Build and verify a local StockMate release candidate from this checkout."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
from datetime import datetime
from importlib.metadata import version
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.models.schema import SCHEMA_VERSION
from src.version import APP_VERSION
from scripts.build_installer import compile_installer


LOCKED_PACKAGES = (
    "PyQt6", "pypinyin", "python-docx", "Pillow", "openpyxl", "PyInstaller",
)


def run(command, *, env=None) -> None:
    print("+", subprocess.list2cmdline([str(part) for part in command]), flush=True)
    subprocess.run(command, cwd=ROOT, env=env, check=True)


def git_output(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def find_executable(dist_path: Path) -> Path:
    executables = sorted(dist_path.rglob("*.exe"))
    if len(executables) != 1:
        raise RuntimeError(f"打包产物应恰好有一个 EXE，实际为 {len(executables)} 个")
    return executables[0]


def contains_bytes(path: Path, marker: bytes) -> bool:
    tail = b""
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            if marker in tail + chunk:
                return True
            tail = (tail + chunk)[-max(len(marker) - 1, 0):]
    return False


def report_path(output: Path) -> Path:
    return output / "release-validation.json"


def write_portable_metadata(output: Path, executable: Path, report: dict) -> None:
    """Write only portable release files beside the candidate executable."""
    artifact = output / executable.name
    shutil.copy2(executable, artifact)
    report["artifact"] = {
        "path": str(artifact),
        "name": artifact.name,
        "size_bytes": artifact.stat().st_size,
        "sha256": sha256(artifact),
    }
    (output / "README-使用说明.txt").write_text(
        "货管家 · StockMate\n\n"
        "请通过安装包安装。首次启动请确认业务库来源，旧版用户可手动定位旧库。\n"
        "只想试用 schema 4 旧库：在旧版“数据安全”菜单创建 SQLite 备份。"
        "在干净的 Windows 虚拟机中安装本候选版，从开始菜单选择“StockMate - 从旧库备份创建试用库”。"
        "选择备份，核对来源、试用库位置和对账结果后确认。试用结束后回到原环境继续使用旧版。\n"
        "请不要把客户数据、数据库备份或 crash.log 放入程序发布目录。\n\n"
        f"应用版本：{APP_VERSION}\n"
        f"数据库 schema：{SCHEMA_VERSION}\n",
        encoding="utf-8",
    )
    (output / "version.json").write_text(
        json.dumps(
            {
                "app_version": APP_VERSION,
                "schema_version": SCHEMA_VERSION,
                "source_commit": report["source_commit"],
                "python": report["python"],
                "build_time": report["build_time"],
                "candidate_status": report["candidate_status"],
                "artifact": artifact.name,
                "sha256": report["artifact"]["sha256"],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (output / "SHA256SUMS.txt").write_text(
        f"{report['artifact']['sha256']}  {artifact.name}\n", encoding="utf-8"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="candidate directory (must not exist)")
    parser.add_argument("--iscc", default="ISCC.exe", help="Inno Setup compiler path")
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 11):
        raise RuntimeError("发布验证固定使用 Python 3.11；请按 requirements-release.lock 重建环境")

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output = (args.output or ROOT / "release-candidates" / timestamp).resolve()
    output.mkdir(parents=True, exist_ok=False)
    status = git_output("status", "--porcelain=v1")
    report = {
        "candidate_status": "local-validation-only" if status else "local-release-candidate",
        "release_eligible": False,  # Machine upgrade/uninstall and cross-session acceptance are separate.
        "source_commit": git_output("rev-parse", "HEAD"),
        "workspace_status": status.splitlines(),
        "app_version": APP_VERSION,
        "schema_version": SCHEMA_VERSION,
        "build_time": datetime.now().isoformat(timespec="seconds"),
        "python": sys.version,
        "dependencies": {package: version(package) for package in LOCKED_PACKAGES},
        "requirements_lock_sha256": sha256(ROOT / "requirements-release.lock"),
        "validation": {},
    }
    stage = "build"
    try:
        with TemporaryDirectory(prefix="stockmate-release-build-") as temporary:
            work = Path(temporary)
            dist_path = output / "artifact"
            external = work / "external-dll-tool"
            external.mkdir()
            marker = f"StockMate external DLL guard {uuid4().hex}".encode()
            (external / "icuuc.dll").write_bytes(marker)
            build_env = {**os.environ, "PATH": str(external) + os.pathsep + os.environ.get("PATH", "")}
            run([
                sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "build.spec",
                "--distpath", str(dist_path), "--workpath", str(work / "work"),
            ], env=build_env)
            executable = find_executable(dist_path)
            if contains_bytes(executable, marker):
                raise RuntimeError("外部 DLL 工具目录的冲突文件混入了候选产物")
            report["validation"]["build"] = "passed"
            stage = "dll-check"
            report["validation"]["dll_source"] = "passed (external icuuc.dll marker absent)"
            stage = "packaged-startup"
            run([sys.executable, "scripts/validate_packaged_startup.py", str(executable)], env=build_env)
            report["validation"]["packaged_startup"] = "passed"
            stage = "installer"
            setup = compile_installer(executable, output, args.iscc)
            report["installer"] = {"name": setup.name, "sha256": sha256(setup)}
            stage = "candidate-output"
            write_portable_metadata(output, executable, report)
            shutil.rmtree(dist_path, ignore_errors=True)
            allowed = {
                executable.name,
                setup.name,
                "README-使用说明.txt",
                "SHA256SUMS.txt",
                "version.json",
            }
            unexpected = [path.name for path in output.iterdir() if path.name not in allowed]
            if unexpected:
                raise RuntimeError(f"便携目录包含禁止文件：{unexpected}")
    except Exception as exc:
        report["validation"]["failed_stage"] = stage
        report["validation"]["failure"] = str(exc)
        report_path(output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"发布验证失败，报告：{report_path(output)}", file=sys.stderr)
        return 1

    report_path(output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"发布验证通过，报告：{report_path(output)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
