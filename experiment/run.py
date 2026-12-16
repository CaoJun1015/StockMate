"""Run an experiment in a disposable, offline checkout, independent of the launch CWD."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.request import url2pathname

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
BASE = "79c8ea413a69b445aeda4db436fbde5d731f9672"
TAG = "baseline/stockmate-1.19.0"
PATHS = ("DIAOHUO_DATA_DIR", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "TMPDIR",
         "HYPOTHESIS_STORAGE_DIRECTORY", "USERPROFILE", "HOME")


def git(*args, cwd=REPO):
    return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=cwd,
                                   env=dict(os.environ)).decode().strip()


def launch(action, ref, seed):
    if git("rev-parse", TAG) != BASE or git("remote") or git("branch", "--show-current") != "experiment/stockmate":
        raise RuntimeError("Unexpected tag, remote or branch")
    revision = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    dest = (REPO / "test-output").resolve()
    if dest.parent != REPO:
        raise RuntimeError("External output directory")
    dest.mkdir(exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix=action+"-", dir=dest))
    code = run / "code"
    print(run, revision, flush=True)
    # An offline pack includes historical migration fixtures without sharing refs or objects.
    git("init", "-q", str(code))
    pack = subprocess.check_output(["git", "pack-objects", "--stdout", "--revs"],
                                   input=(revision+"\n").encode(), cwd=REPO)
    subprocess.run(["git", "index-pack", "--stdin"], input=pack, cwd=code,
                   stdout=subprocess.DEVNULL, check=True)
    git("checkout", "--detach", "-q", revision, cwd=code)
    if git("rev-parse", "HEAD", cwd=code) != revision or git("status", "--porcelain", cwd=code):
        raise RuntimeError("Checkout mismatch")
    env = dict(os.environ, PYTHONPATH="", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
               QT_QPA_PLATFORM="offscreen", STOCKMATE_RUN=str(run))
    if action == "dpi":
        if seed not in (100, 125, 150, 200):
            raise ValueError("Use --seed 100, 125, 150 or 200 for the Qt scale percentage")
        env["QT_SCALE_FACTOR"] = str(seed / 100)
    for key in PATHS:
        path = run / key
        path.mkdir()
        env[key] = str(path)
    (run / "manifest.json").write_text(json.dumps(dict(action=action, revision=revision, seed=seed,
        runner=git("rev-parse","HEAD"), python=sys.version), indent=2), encoding="utf8")
    subprocess.run([sys.executable, "-B", str(HERE/"run.py"), action, "--worker",
                    "--seed", str(seed)], cwd=code, env=env, check=True, timeout=1800)
    print("PASS", action, revision, flush=True)
    return run


def isolate():
    work = Path(os.environ["STOCKMATE_RUN"]).resolve()
    if work.parent != REPO/"test-output" or Path.cwd().resolve() != work/"code":
        raise RuntimeError("Unexpected worker directory")

    def inside(path):
        if not Path(path).resolve().is_relative_to(work):
            raise RuntimeError(f"Unsafe path: {path}")

    def check(env):
        for key in PATHS:
            if not env.get(key):
                raise RuntimeError(key)
            inside(env[key])

    check(os.environ)
    inside(tempfile.gettempdir())

    def guard(event, args):
        if event == "sqlite3.connect":
            name = os.fsdecode(args[0])
            if name.startswith("file:"):
                name = url2pathname(name[5:].split("?")[0])
            if name != ":memory:":
                inside(name)
        if event == "subprocess.Popen":
            inside(args[2] or Path.cwd())
            check(args[3] if args[3] is not None else os.environ)

    sys.addaudithook(guard)
    sys.path[:0] = [str(Path.cwd()), str(Path.cwd()/"tests")]
    from PyQt6.QtCore import QSettings
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, os.environ["APPDATA"])
    from src.models import connection
    inside(connection.__file__)
    inside(connection.get_database_path())
    inside(connection.get_backup_dir())
    inside(Path(os.environ["LOCALAPPDATA"])/"StockMate"/"diagnostics")
    inside(Path.cwd())
    return work


def suite(work):
    import unittest
    # Windows loses empty Git configuration values on mock.patch.dict restoration.
    # Preserve the original Python environment mapping for the real Git commands.
    original = subprocess.check_output

    def explicit_env(argv, *args, **kwargs):
        if argv[0] == "git":
            kwargs.setdefault("env", dict(os.environ))
        return original(argv, *args, **kwargs)

    subprocess.check_output = explicit_env
    passed = []

    class Result(unittest.TextTestResult):
        def addSuccess(self, test):
            passed.append(test.id())
            super().addSuccess(test)

    tests = unittest.defaultTestLoader.discover("tests")
    with (work/"regression.log").open("w", encoding="utf8") as log:
        result = unittest.TextTestRunner(stream=log, verbosity=2, resultclass=Result).run(tests)
    (work/"passed.txt").write_text("\n".join(sorted(passed))+"\n", encoding="utf8")
    print(result, "passed", len(passed))
    expected = (HERE/"baseline"/"passed.txt").read_text(encoding="utf8").splitlines()
    if len(set(expected)) != 231:
        raise RuntimeError("Baseline test inventory changed")
    # Historical revisions predate the additional PR #13 regression cases.
    if Path("tests/test_backup_collision.py").is_file():
        expected.extend("test_backup_collision.BackupCollisionTests." + name for name in (
            "test_concurrent_publication", "test_distinct_snapshots_and_safety_backups",
            "test_hash_failure_never_publishes_or_rotates", "test_rotation_after_names_expire",
            "test_stale_directory_scan_and_orphan_wal",
        ))
    if sorted(passed) != sorted(expected):
        raise RuntimeError("Regression test identities changed; see regression.log")
    if not result.wasSuccessful() or len(set(passed)) != result.testsRun:
        raise RuntimeError("Missing, skipped, failed or duplicate tests; see regression.log")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["suite", "refund", "mutant", "properties", "browse", "advance", "age", "challenge", "evidence", "parties", "replay", "word", "png", "dpi"])
    parser.add_argument("--ref", default=TAG)
    parser.add_argument("--seed", type=int, default=19009)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.worker:
        launch(args.action, args.ref, args.seed)
    else:
        work = isolate()
        if args.action == "suite":
            suite(work)
        elif args.action in ("refund", "mutant"):
            import refund
            refund.run(work, args.action == "mutant", args.seed)
        elif args.action == "properties":
            import properties
            properties.run(work, args.seed)
        elif args.action == "advance":
            import advance
            advance.run(args.seed)
        elif args.action == "age":
            import age
            age.run(work)
        elif args.action == "challenge":
            import challenge
            challenge.run()
        elif args.action == "evidence":
            import evidence
            evidence.run(work)
        elif args.action == "parties":
            import parties
            parties.run(work, args.seed)
        elif args.action == "replay":
            import replay
            replay.run(work, git("rev-parse", "HEAD", cwd=Path.cwd()))
        elif args.action in ("word", "png", "dpi"):
            import formats
            formats.run(work, args.action, args.seed, git("rev-parse", "HEAD", cwd=Path.cwd()))
        else:
            import browse
            browse.run(work, args.seed)
