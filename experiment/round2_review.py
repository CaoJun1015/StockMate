"""Run the frozen second-round matrix in fresh offline workers."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import tempfile

from compare import compare, read
from interfaces import FIRST, verify
from measure import report
from run import BASE, HERE, REPO, git, launch

SEEDS = (19009, 221215)
MATRIX = [("suite", SEEDS[0]), ("evidence", SEEDS[0])]
MATRIX += [(action, s) for action in ("refund","properties","browse","parties") for s in SEEDS]
MATRIX += [(action, SEEDS[1]) for action in ("advance","age","challenge")]


def checks(rev, directory):
    if rev != BASE:
        verify(rev)
    report(rev)
    for action, seed in MATRIX:
        folder = launch(action, rev, seed)
        (directory/f"{action}-{seed}").write_text(folder.name, encoding="utf8")


def inspect(directory, rev, action, seed):
    folder = REPO/"test-output"/(directory/f"{action}-{seed}").read_text(encoding="utf8")
    manifest = json.loads((folder/"manifest.json").read_text(encoding="utf8"))
    if (manifest["revision"],manifest["action"],manifest["seed"]) != (rev,action,seed):
        raise ValueError(folder)
    if action == "suite":
        frozen = (HERE/"baseline"/"passed.txt").read_text(encoding="utf8")
        if ((folder/"passed.txt").read_text(encoding="utf8") != frozen or
                not (folder/"regression.log").read_text(encoding="utf8").rstrip().endswith("\nOK")):
            raise ValueError("Regression evidence mismatch")
        return folder, len(frozen.splitlines()), hashlib.sha256(frozen.encode()).hexdigest()
    if action in ("advance","age","challenge"):
        return folder, None, None
    _, records, digest = read(folder)
    if action in ("evidence","parties","browse") and len(records) != {"evidence":47,"parties":74,"browse":154}[action]:
        raise ValueError("Incomplete trace", folder, len(records))
    if action == "evidence" and records != [json.loads(s) for s in
            (HERE/"round2"/"evidence.jsonl").read_text(encoding="utf8").splitlines()]:
        raise ValueError("Historical witness changed")
    return folder, len(records), digest


def review(candidate):
    assert __debug__
    refs = [BASE, FIRST, git("rev-parse", "--verify", "--end-of-options", candidate+"^{commit}")]
    if len(set(refs)) != 3 or git("diff","--name-only",FIRST,refs[2],"--","src","run.py","tests") != "src/models/queries.py":
        raise ValueError("Unexpected candidate scope")
    (REPO/"test-output").mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(dir=REPO/"test-output", prefix="round2-"))
    print(root, flush=True)
    dirs = [root/r[:12] for r in refs]
    for directory in dirs:
        directory.mkdir()
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(checks, refs, dirs))
    results = []
    for action, seed in MATRIX:
        group = [inspect(d, r, action, seed) for d,r in zip(dirs,refs,strict=True)]
        first, count, digest = group[0]
        for other, n, checksum in group[1:]:
            if count and action != "suite":
                compare(first, other)
            if (count,digest) != (n,checksum):
                raise ValueError("Trace mismatch", action, seed)
        results.append(dict(action=action, seed=seed, count=count, sha256=digest, passed=True))
    summary = dict(baseline=BASE, first=FIRST, candidate=refs[2], results=results)
    (root/"summary.json").write_text(json.dumps(summary, indent=2)+"\n", encoding="utf8")
    print("PASS", root, "steps excluding suite", sum(r["count"] or 0 for r in results[1:]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("candidate")
    review(parser.parse_args().candidate)
