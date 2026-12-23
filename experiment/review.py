"""Reproduce both sides or verify retained local traces. Never launches a packaged app."""
import argparse
import hashlib
import json
from pathlib import Path

from compare import compare, read
from measure import report
from prove import run as prove
from query_check import run as check_queries
from run import BASE, HERE, REPO, launch, git

CANDIDATE = "11cdf50da0b07b60ff5a94a548448345e34e350d"
SEEDS = (19009, 20261214)


def paired(saved=None):
    folders, results = {}, []
    for action in ("suite", "refund", "properties", "browse"):
        for seed in (SEEDS[:1] if action=="suite" else SEEDS):
            key = f"{action}-{seed}"
            if saved:
                names = saved[key]
                dirs = [REPO/"test-output"/name for name in names]
            else:
                dirs = [launch(action, ref, seed) for ref in (BASE, CANDIDATE)]
            folders[key] = [d.name for d in dirs]
            for path, ref in zip(dirs, (BASE,CANDIDATE), strict=True):
                info = json.loads((path/"manifest.json").read_text(encoding="utf8"))
                if (info["revision"], info["action"], info["seed"]) != (ref,action,seed):
                    raise ValueError(key)
            if action == "suite":
                frozen = (HERE/"baseline"/"passed.txt").read_text(encoding="utf8")
                for path in dirs:
                    if ((path/"passed.txt").read_text(encoding="utf8") != frozen or
                            not (path/"regression.log").read_text(encoding="utf8").rstrip().endswith("\nOK")):
                        raise ValueError("Regression evidence mismatch")
                count, digest = len(frozen.splitlines()), hashlib.sha256(frozen.encode()).hexdigest()
            else:
                compare(*dirs)
                _, lines, digest = read(dirs[0])
                count = len(lines)
            results.append(dict(action=action, seed=seed, count=count, sha256=digest))
    return folders, results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--saved", type=Path, help="Local pairs from a previous run")
    args = parser.parse_args()
    if git("rev-parse",CANDIDATE) != CANDIDATE:
        raise ValueError(CANDIDATE)
    prove()
    check_queries(CANDIDATE)
    for ref in (BASE,CANDIDATE):
        report(ref)
    saved = json.loads(args.saved.read_text(encoding="utf8")) if args.saved else None
    pairs, results = paired(saved)
    if not saved:
        launch("mutant", BASE, SEEDS[0])
        for ref in (BASE,CANDIDATE):
            launch("challenge", ref, SEEDS[0])
            launch("advance", ref, SEEDS[1])
            launch("age", ref, SEEDS[1])
    output = REPO/"test-output"
    (output/"pairs.json").write_text(json.dumps(pairs,indent=2)+"\n",encoding="utf8")
    result = dict(baseline=BASE,candidate=CANDIDATE,comparisons=results)
    (output/"summary.json").write_text(json.dumps(result,indent=2)+"\n",encoding="utf8")
    print("Compared steps excluding suite:", sum(r["count"] for r in results if r["action"]!="suite"))
