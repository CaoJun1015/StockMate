"""Static compatibility inventory. Never imports application or executes build code."""
import argparse
import ast
from collections import defaultdict, Counter
import csv
from io import BytesIO
import re
import subprocess
from zipfile import ZipFile

from measure import write
from run import HERE, REPO, git

FIRST = "11cdf50da0b07b60ff5a94a548448345e34e350d"
DOC = "docs/API接口文档.md"
FROZEN = HERE/"round2"
HEADER = ["path", "symbol", "kind", "contract", "line", "imports_product", "imports_tests",
          "imports_scripts", "name_or_attribute_examples", "signal_examples", "literal_examples", "doc_line"]


def sources(ref):
    data = subprocess.check_output(["git", "archive", "--format=zip", ref, "src", "run.py",
                                    "tests", "scripts", DOC], cwd=REPO)
    with ZipFile(BytesIO(data)) as files:
        return {p: files.read(p).decode("utf-8-sig") for p in sorted(files.namelist())
                if p.endswith(".py") or p == DOC}


def definitions(nodes, prefix=""):
    for n in nodes:
        if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if n.name.startswith("_") and n.name != "__init__":
                continue
            decorators = "".join("@"+ast.unparse(d)+" " for d in n.decorator_list)
            if isinstance(n, ast.ClassDef):
                args = ", ".join(map(ast.unparse, [*n.bases, *n.keywords]))
                yield prefix+n.name, "class", decorators+"("+args+")", n.lineno
                yield from definitions(n.body, prefix+n.name+".")
            else:
                result = " -> "+ast.unparse(n.returns) if n.returns else ""
                kind = "async" if isinstance(n, ast.AsyncFunctionDef) else "def"
                yield prefix+n.name, kind, decorators+"("+ast.unparse(n.args)+")"+result, n.lineno
        elif isinstance(n, (ast.Assign, ast.AnnAssign)):
            for target in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                if isinstance(target, ast.Name) and not target.id.startswith("_"):
                    signature = ast.unparse(n)
                    yield prefix+target.id, "field" if prefix else "binding", signature, n.lineno


def docs(text):
    path = None
    for number, line in enumerate(text.splitlines(), 1):
        file = re.match(r"\*\*文件\*\*:\s*`(src/[^`]+)", line)
        if file:
            path = file[1]
        title = re.match(r"^#{3,4} `(\w+)(.*)`", line)
        if title:
            assert path
            yield path, title[1], title[2], number


def scan(ref):
    contents = sources(ref)
    documented = list(docs(contents.pop(DOC)))
    locations = {(p,n): line for p,n,_,line in documented}
    imports = defaultdict(set)
    examples = defaultdict(set)
    definitions_found = []
    for path, code in contents.items():
        tree = ast.parse(code)
        scope = path.split("/")[0] if path.startswith(("tests/","scripts/")) else "product"
        if scope == "product":
            definitions_found.extend((path, *row) for row in definitions(tree.body))
        for n in ast.walk(tree):
            if not hasattr(n, "lineno"):
                continue
            loc = f"{path}:{n.lineno}"
            if isinstance(n, ast.ImportFrom) and n.module:
                for alias in n.names:
                    imports[n.module.replace(".", "/")+".py",alias.name,scope].add(loc)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                examples[n.id,"read"].add(loc)
            if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Load):
                examples[n.attr,"read"].add(loc)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.isidentifier():
                examples[n.value,"literal"].add(loc)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "connect":
                for arg in n.args:
                    for child in ast.walk(arg):
                        if isinstance(child, (ast.Name, ast.Attribute)):
                            examples[getattr(child, "attr", None) or child.id,"signal"].add(loc)
    rows = []
    for path, name, kind, sig, line in sorted(definitions_found):
        short = name.split(".")[-1]
        refs = [" ".join(sorted(imports[path,name,k])) for k in ("product","tests","scripts")]
        hints = [" ".join(sorted(examples[short,k])[:3]) for k in ("read","signal","literal")]
        rows.append((path,name,kind,sig,line,*refs,*hints,locations.get((path,name),"")))
    legacy = []
    for p, name, sig, line in documented:
        matches = [path+"."+n for path,n,*_ in rows if n.split(".")[-1] == name]
        status = "same_path" if p+"."+name in matches else "other_name_match" if matches else "absent"
        legacy.append((line,p,name,sig,status," ".join(matches)))
    return rows, legacy


def verify(ref):
    rev = git("rev-parse", "--verify", "--end-of-options", ref+"^{commit}")
    rows, legacy = scan(rev)
    with (FROZEN/"interfaces.csv").open(encoding="utf8", newline="") as f:
        frozen = list(csv.reader(f))
    assert frozen[0] == HEADER
    previous = Counter(tuple(row[:4]) for row in frozen[1:])
    current = Counter(row[:4] for row in rows)
    if previous != current:
        raise ValueError(("Interface change", previous-current, current-previous))
    with (FROZEN/"legacy.csv").open(encoding="utf8", newline="") as f:
        assert list(csv.reader(f))[1:] == [list(map(str,row)) for row in legacy]
    print(rev, len(rows), "unchanged contracts", Counter(row[4] for row in legacy))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("ref", nargs="?", default=FIRST)
    parser.add_argument("--freeze", action="store_true")
    args = parser.parse_args()
    if args.freeze:
        assert args.ref == FIRST
        FROZEN.mkdir(exist_ok=True)
        if any((FROZEN/file).exists() for file in ("interfaces.csv", "legacy.csv")):
            raise FileExistsError("Existing inventory")
        data, legacy = scan(FIRST)
        write(FROZEN/"interfaces.csv", HEADER, data)
        write(FROZEN/"legacy.csv", ["doc_line","path","symbol","documented","status","matches"], legacy)
    verify(args.ref)
