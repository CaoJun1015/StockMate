"""Report immutable revision metrics and the entry-point inventory, without importing product code."""
import argparse
import ast
import csv
from io import BytesIO
from pathlib import Path
import subprocess
from zipfile import ZipFile

from run import BASE, REPO, TAG, git


def collect(ref):
    data = subprocess.check_output(["git", "archive", "--format=zip", ref, "src", "run.py", "tests"], cwd=REPO)
    with ZipFile(BytesIO(data)) as files:
        return {p: files.read(p).decode("utf-8-sig").splitlines()
                for p in sorted(files.namelist()) if p.endswith(".py")}


def entries(nodes, prefix=""):
    for node in nodes:
        if isinstance(node, ast.ClassDef):
            yield from entries(node.body, prefix+node.name+".")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield prefix+node.name, node.lineno, ast.unparse(node.args)


def count(lines):
    return sum(bool(s.strip()) and not s.strip().startswith("#") for s in lines)


def write(path, header, rows):
    with path.open("w", encoding="utf8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def report(ref):
    if git("rev-parse", TAG) != BASE:
        raise ValueError(TAG)
    rev = git("rev-parse", "--verify", "--end-of-options", ref+"^{commit}")
    output = REPO/"test-output"/rev[:12]
    output.mkdir(exist_ok=True, parents=True)
    initial, now = collect(BASE), collect(rev)
    metrics, inventory = [], []
    for path in sorted(initial.keys() | now.keys()):
        lines = now.get(path, [])
        old, new = count(initial.get(path, [])), count(lines)
        metrics.append((path, len(lines), old, new, old-new))
        if not path.startswith("tests/"):
            inventory.extend((path, *entry) for entry in entries(ast.parse("\n".join(lines)).body))
    write(output/"files.csv", ["file", "physical", "base", "current", "saved"], metrics)
    write(output/"entries.csv", ["file", "symbol", "line", "parameters"], inventory)
    prod = [r for r in metrics if not r[0].startswith("tests/")]
    total = sum(r[3] for r in prod)
    tests = sum(r[3] for r in metrics)-total
    if rev == BASE and (len(prod), sum(r[1] for r in prod), total, tests) != (80,24617,22204,4224):
        raise ValueError("Unexpected baseline")
    # Review moves to non-Python files or out of src manually before claiming any savings.
    changes = git("diff", "--numstat", "--no-renames", BASE, rev)
    (output/"changes.txt").write_text(changes, encoding="utf8")
    print(rev, "production", total, "tests", tests, "raw delta", 22204-total, "entries", len(inventory))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("ref", nargs="?", default=TAG)
    report(parser.parse_args().ref)
