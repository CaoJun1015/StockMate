"""Compare baseline, round 2 and a single Word parser candidate using frozen inputs."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile

from compare import compare, read
from formats import OLD_IMAGE
from interfaces import verify
from measure import report
from round2_review import inspect
from run import BASE, REPO, git, launch

SECOND = "a098d3a40133eef3168bdb1df572df69e36b0cbb"
IMAGE_FIX = "6d961a44127a97f630db918e60b45f6bae2bddb2"
SEEDS = (19009, 314159)
FILES = [("word", s) for s in SEEDS] + [("png",19009)]
FILES += [("dpi", s) for s in (100,125,150,200)]
MATRIX = FILES + [("suite",19009),("evidence",19009)]
MATRIX += [(a,s) for a in ("refund","properties","browse","parties") for s in SEEDS]
MATRIX += [(a,SEEDS[1]) for a in ("advance","age","challenge")]
COUNTS = {"word":377,"png":11,"dpi":12}
RUNNERS = ("run.py","formats.py","round3_review.py","round2_review.py","compare.py",
           "properties.py","refund.py","browse.py","parties.py","evidence.py","interfaces.py",
           "age.py","advance.py","challenge.py","measure.py")


def collect(root, rev):
    if rev != BASE:
        verify(rev)
    directory = root/rev[:12]
    directory.mkdir()
    report(rev)
    for action, seed in MATRIX:
        folder = launch(action, rev, seed)
        (directory/f"{action}-{seed}").write_text(folder.name, encoding="utf8")


def history(root):
    records = []
    for rev in (OLD_IMAGE,IMAGE_FIX):
        tracked = git("ls-tree","-r","--name-only",rev).lower().splitlines()
        assert not any(p.endswith((".db",".sqlite",".sqlite3",".bak")) or ".db." in p for p in tracked)
        folder = launch("png", rev, 19009)
        _, rows, _ = read(folder)
        records.extend([[rev,*row] for row in rows if row[0]=="H23.encode"])
    assert len(records)==4
    (root/"history.json").write_text(json.dumps(records,indent=2)+"\n",encoding="utf8")


def verify_results(root, refs, actions):
    results = []
    for action, seed in actions:
        group = [inspect(root/r[:12],r,action,seed) for r in refs]
        first, count, digest = group[0]
        if action in COUNTS:
            assert count==COUNTS[action], (action,count)
        for other,n,checksum in group[1:]:
            if count and action!="suite":
                compare(first,other)
            assert (count,digest)==(n,checksum)
        results.append(dict(action=action, seed=seed, count=count, sha256=digest, passed=True))
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--controls", type=Path, help="Completed control run in test-output")
    parser.add_argument("--candidate", help="Fixed candidate commit")
    args = parser.parse_args()
    assert __debug__ and not git("status","--porcelain","--","experiment")
    assert git("rev-parse","candidate/stockmate-round2")==SECOND
    output = REPO/"test-output"
    output.mkdir(exist_ok=True)
    assert output.resolve().parent==REPO
    if not args.controls:
        assert not args.candidate
        root = Path(tempfile.mkdtemp(prefix="round3-",dir=output))
        print(root,flush=True)
        (root/"runner").write_text(git("rev-parse","HEAD"),encoding="utf8")
        with ThreadPoolExecutor(max_workers=3) as pool:
            workers = [pool.submit(collect,root,r) for r in (BASE,SECOND)]
            history(root)
            for worker in workers:
                worker.result()
        verify_results(root,[BASE,SECOND],MATRIX)
        (root/"complete").touch()
        print("Controls verified",root)
        return
    root = args.controls.resolve()
    assert root.parent==output
    runner = (root/"runner").read_text(encoding="utf8")
    assert not git("diff","--name-only",runner,"HEAD","--",*["experiment/"+p for p in RUNNERS])
    candidate = git("rev-parse","--verify","--end-of-options",args.candidate+"^{commit}")
    assert git("diff","--name-only",SECOND,candidate,"--","src","run.py","tests") == "src/utils/word_parser.py"
    collect(root,candidate)
    assert (root/"complete").is_file()
    results = verify_results(root,[BASE,SECOND,candidate],MATRIX)
    summary = dict(baseline=BASE, second=SECOND, candidate=candidate, runner=runner,
                   results=results, steps=sum(x["count"] or 0 for x in results if x["action"]!="suite"))
    with (root/"summary.json").open("x",encoding="utf8") as f:
        print(json.dumps(summary,indent=2),file=f)
    print("PASS",root,summary["steps"])


if __name__ == "__main__":
    main()
