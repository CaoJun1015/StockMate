"""Index code changes against first parents, including merges. No historical application imports."""
import csv
import re
import subprocess
from run import BASE, REPO, git

def scan():
    commits = git("log", "--reverse", "--topo-order", "--format=%H%x09%P%x09%s", BASE).splitlines()
    for line in commits:
        oid, parents, title = line.split("\t", 2)
        revisions = [parents.split()[0], oid] if parents else ["--root", oid]
        patch = subprocess.check_output(["git", "-c", "core.quotePath=false", "diff-tree", "-r",
            "-p", "--no-commit-id", "--no-renames", "--no-ext-diff", "--no-textconv", "-U0",
            *revisions, "--", "*.py", "*.spec", "*.iss", "*.ps1", "*.yml"], cwd=REPO).decode("utf8","replace")
        files = re.findall(r"^diff --git a/(.*?) b/", patch, re.M)
        def tests(sign):
            return sorted(set(re.findall("^"+sign+r"\s*def (test_\w+)\(", patch, re.M)))
        plus, minus = tests(r"\+"), tests("-")
        changed = set(re.findall(r"^@@.*?@@\s*(?:async )?def (\w+)\(", patch, re.M))
        added = sum(line.startswith("+") and not line.startswith("+++") for line in patch.splitlines())
        removed = sum(line.startswith("-") and not line.startswith("---") for line in patch.splitlines())
        yield [oid[:7], len(parents.split()), title, added, removed, len(files),
               ";".join(sorted(changed)), ";".join(plus), ";".join(minus)]


if __name__ == "__main__":
    rows = list(scan())
    if len(rows) != 87:
        raise ValueError("History incomplete")
    output = REPO/"test-output"/"history.csv"
    output.parent.mkdir(exist_ok=True)
    with output.open("w", encoding="utf8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["commit","parents","title","added","removed","files","hunk_functions","added_tests","removed_tests"])
        w.writerows(rows)
    for ref, parents, _, add, drop, files, symbols, tests, deleted in rows:
        print(ref, files, add, drop, symbols[:45], tests[:36])
