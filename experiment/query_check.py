"""Prove a narrow syntactic correspondence for the read-only connection refactor."""
import ast
import sys
from run import BASE, git


def expected(source):
    tree = ast.parse(source)
    total = 0
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef):
            continue
        for i, node in enumerate(fn.body):
            if not (i and isinstance(node, ast.Try) and not node.handlers and not node.orelse):
                continue
            if (ast.unparse(fn.body[i-1]) != "conn = connect(db_path, read_only=True)"
                    or ast.unparse(node.finalbody) != "conn.close()"):
                continue
            if any(isinstance(n, ast.Name) and n.id=="conn" and isinstance(n.ctx, ast.Store)
                   for n in ast.walk(node)):
                raise AssertionError(fn.name)
            new = ast.parse("with closing(connect(db_path, read_only=True)) as conn: pass").body[0]
            new.body = node.body
            fn.body[i-1:i+1] = [new]
            total += 1
            break
    return tree, total


def run(ref):
    for name in ["queries","finance_queries"]:
        path = "src/models/"+name+".py"
        tree, count = expected(git("show", BASE+":"+path))
        other = ast.parse(git("show", ref+":"+path))
        imports = [n for n in other.body if ast.unparse(n) == "from contextlib import closing"]
        if len(imports) != 1:
            raise AssertionError("missing or duplicate closing import")
        other.body.remove(imports[0])
        if ast.dump(tree) != ast.dump(other):
            raise AssertionError(path)
        print(path, count, "identical except closing rewrite")


if __name__ == "__main__":
    run(sys.argv[1])
