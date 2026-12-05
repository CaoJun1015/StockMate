"""Compile the fixed installation script for the inspected single-file candidate."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

from PyInstaller.archive.readers import CArchiveReader

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.version import APP_VERSION


def compile_installer(executable, destination, iscc):
    archive = CArchiveReader(str(executable))
    identity = json.loads(archive.extract("build_info.json"))
    if identity["app_version"] != APP_VERSION or executable.name != "StockMate.exe":
        raise ValueError("候选 EXE 与当前源码版本或名称不一致")
    subprocess.run([iscc, f"/DAppVersion={APP_VERSION}", f"/DAppBinary={executable.resolve()}",
                    f"/O{destination.resolve()}", str(ROOT / "StockMate.iss")], check=True)
    return destination / f"StockMate-Setup-{APP_VERSION}.exe"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--iscc", default="ISCC.exe")
    args = parser.parse_args()
    compile_installer(ROOT / "dist/StockMate.exe", ROOT / "dist", args.iscc)


if __name__ == "__main__":
    main()
