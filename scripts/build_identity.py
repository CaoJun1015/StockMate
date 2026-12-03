"""Build provenance embedded in the single-file executable."""
import hashlib
import json
import subprocess
import uuid
from importlib.metadata import version
from datetime import datetime, timezone
from pathlib import Path
from src.diagnostics import code_locations
from src.version import APP_VERSION


def write_identity(root, work):
    files = [root / "run.py", root / "build.spec", Path(__file__), *sorted((root / "src").rglob("*.py"))]
    digest = hashlib.sha256()
    for file in files:
        digest.update(file.resolve().relative_to(root).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(file.read_bytes()).digest())
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root).strip()
    info = dict(app_version=APP_VERSION, build_id=uuid.uuid4().hex,
                source_commit=git("rev-parse", "HEAD").decode(),
                dirty=bool(git("status", "--porcelain")), source_sha256=digest.hexdigest(),
                build_time=datetime.now(timezone.utc).isoformat(), locations=sorted(code_locations()),
                dependencies={pkg: version(pkg) for pkg in ("PyQt6", "PyQt6-Qt6", "Pillow", "openpyxl", "PyInstaller")})
    work.mkdir(parents=True, exist_ok=True)
    path = work / "build_info.json"
    path.write_text(json.dumps(info), encoding="utf-8")
    return str(path)


def windows_version_info(version):
    from PyInstaller.utils.win32 import versioninfo as vi
    number = tuple(map(int, version.split("."))) + (0,)
    values = {"ProductName": "StockMate", "FileDescription": "StockMate",
              "FileVersion": version, "ProductVersion": version, "OriginalFilename": "StockMate.exe"}
    strings = [vi.StringStruct(key, value) for key, value in values.items()]
    return vi.VSVersionInfo(
        ffi=vi.FixedFileInfo(filevers=number, prodvers=number, mask=0x3F, flags=0,
                             OS=0x40004, fileType=1, subtype=0, date=(0, 0)),
        kids=[vi.StringFileInfo([vi.StringTable("040904B0", strings)]),
              vi.VarFileInfo([vi.VarStruct("Translation", [0x0409, 1200])])])

