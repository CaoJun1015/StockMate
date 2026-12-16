"""Compare two worker traces; fail on the first missing, changed or unexpected step."""
import hashlib
import json
from itertools import zip_longest
from pathlib import Path
import sys


def read(folder):
    root = Path(folder)
    manifest = json.loads((root/"manifest.json").read_text(encoding="utf8"))
    data = (root/"trace.jsonl").read_bytes()
    records = [json.loads(line) for line in data.splitlines()]
    return manifest, records, hashlib.sha256(data).hexdigest()


def compare(left, right):
    if Path(left).resolve() == Path(right).resolve():
        raise ValueError("Need independent runs")
    a, first, sha = read(left)
    b, second, other = read(right)
    if a["action"] != b["action"] or a["seed"] != b["seed"]:
        raise ValueError("Different action or seed")
    if a["action"] == "refund":
        labels = [r[1] for r in first]
        if len(first) != 631 or labels.count("retry") != 104 or labels.count("missing-source") != 1:
            raise ValueError("Incomplete trace")
    if not first:
        raise ValueError("Empty trace")
    for number, (x,y) in enumerate(zip_longest(first, second), 1):
        if x != y:
            if x and y and x[:3] == y[:3] and isinstance(x[3], dict):
                diff = [k for k in x[3].keys() | y[3].keys() if x[3].get(k) != y[3].get(k)]
                raise AssertionError((number, x[:3], diff))
            raise AssertionError((number, x, y))
    print(a["action"], a["revision"], b["revision"], len(first), "equal", sha, other)


if __name__ == "__main__":
    compare(*sys.argv[1:])
