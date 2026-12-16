"""Round 3 source checks. No imports from the application and no database access."""
import ast
from decimal import Decimal, ROUND_HALF_UP
from itertools import product

import z3 as z

from round3_review import SECOND
from run import git

CANDIDATE = "da47ecdf5982b5b1be46054fe95ec7ff8305426c"
PATH = "src/utils/word_parser.py"


def definition(tree, name):
    node, = [n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==name]
    return node


def substitutions(fn):
    calls = sorted((n for n in ast.walk(fn) if isinstance(n,ast.Call)
                    and ast.unparse(n.func)=="re.sub"),key=lambda n:n.lineno)
    return [(ast.literal_eval(c.args[0]),ast.literal_eval(c.args[1])) for c in calls
            if ast.literal_eval(c.args[0]).startswith("/")]


def suffixes(pattern):
    """For this restricted family the only variable part is a literal unit and optional B."""
    prefix, end = r"\b(\d+)\s*", r"\b"
    assert pattern.startswith(prefix) and pattern.endswith(end)
    body = pattern[len(prefix):-len(end)]
    lookup = {"G":{"G"}, "[Tt]":{"T","t"}, "[Gg][Bb]?":{"G","g","GB","Gb","gB","gb"},
              "[Tt][Bb]?":{"T","t","TB","Tb","tB","tb"}}
    return lookup[body]


def checks(before, after):
    assert ast.dump(definition(before,"parse_word_pricelist")) == ast.dump(definition(after,"parse_word_pricelist"))
    a = definition(before,"_parse_single_record")
    b = definition(after,"_parse_single_record")
    helper = definition(after,"_expand_sizes")
    rules = substitutions(helper)
    assert len(rules)==4 and substitutions(a)==rules*2 and not substitutions(b)
    calls = [n for n in ast.walk(b) if isinstance(n,ast.Call) and ast.unparse(n.func)=="_expand_sizes"]
    assert [ast.unparse(n) for n in calls] == ["_expand_sizes(remainder)"]*2

    def assignments(fn, key):
        return [n.value for n in ast.walk(fn) if isinstance(n,ast.Assign) and ast.unparse(n.targets[0])==key]

    for target in ("ram_m","storage_m"):
        regexes = sorted(assignments(a,target),key=lambda n:n.lineno)
        assert all(ast.unparse(n.func)=="re.search" and ast.unparse(n.args[1])=="remainder"
                   and len(n.args)==2 and not n.keywords for n in regexes)
        general, narrower, *extra = [ast.literal_eval(n.args[0]) for n in regexes]
        assert suffixes(narrower) <= suffixes(general)
        # At any match of the narrow pattern the optional B can be absent at the same
        # word boundary. Neither digits, whitespace, nor the shared input has changed.
        if target=="ram_m":
            ram = general
            assert not extra and ast.dump(assignments(b,target)[0]) == ast.dump(regexes[0])
        else:
            loops = [n for n in ast.walk(b) if isinstance(n,ast.For) and ast.unparse(n.target)=="(unit, pattern)"]
            loop, = loops
            assert extra == [ram] and ast.literal_eval(loop.iter)==(("T",general),("G",ram))
            assert ast.unparse(assignments(b,target)[0])=="re.search(pattern, remainder)"

    # The two orders are identical apart from repeated prefix offsets. All accepted
    # prefix starts point at a non-whitespace character, even for overlapping names.
    old, = assignments(before,"KNOWN_PREFIXES")
    new, = assignments(after,"KNOWN_PREFIXES")
    prefixes = ast.literal_eval(old)
    assert prefixes == ast.literal_eval(new) and all(p and not p[0].isspace() for p in prefixes)
    assert any(x!=y and x.startswith(y) for x,y in product(prefixes,repeat=2))
    split = definition(after,"_split_by_prefix")
    assert ast.unparse(assignments(split,"starts")[0])=="sorted(positions)"
    assert ast.unparse(assignments(split,"ends")[0])=="starts[1:] + [len(text)]"
    assert ast.unparse(split.body[-1])=="return [text[start:end].strip() for start, end in zip(starts, ends)]"


def prefix_proof():
    # Induction on sorted prefix offsets. Starting at the first offset, both
    # algorithms have produced the empty interval list and have the same cursor.
    # The last input is the exclusive end of the document. No matches -> [text].
    old, new, offset, length = z.Ints("old new offset length")
    seq = z.SeqSort(z.IntSort())
    left, right = z.Consts("left right", seq)
    same = z.And(old==new, left==right)
    valid = z.And(0<=old, old<length, old<=offset, offset<=length)

    def append(history, start):
        return z.Concat(history, z.Unit(start), z.Unit(offset))

    # A positive length interval begins at a non-space, so strip cannot empty it.
    # The original advances even on ties but discards the empty slice.
    old_output = z.If(offset-old>0, append(left,old), left)
    new_output = z.If(offset==new, right, append(right,new))
    cursor = z.If(offset==new, new, offset)
    solver = z.Solver()
    solver.add(same,valid,z.Or(old_output!=new_output,offset!=cursor))
    assert solver.check()==z.unsat
    # Without filtering ties the old representation would leak extra records.
    witness = z.Solver()
    witness.add(same,valid,offset==new,append(left,old)!=new_output)
    assert witness.check()==z.sat


def estimate(quote, cost, rate):
    value = Decimal(quote)/(Decimal(1)+Decimal(str(rate))) - Decimal(cost)
    return int(value.quantize(Decimal(1),rounding=ROUND_HALF_UP))


def run():
    assert __debug__
    assert git("diff","--name-only",SECOND,CANDIDATE,"--","src","tests","run.py")==PATH
    before = ast.parse(git("show", SECOND+":"+PATH))
    source = git("show", CANDIDATE+":"+PATH)
    checks(before,ast.parse(source))
    prefix_proof()
    for original, replacement in [(r"[Gg][Bb]?",r"[Gg]"), ('("T", r', '("G", r'),
                                  (r"/(\d+)/(\d+)T",r"/(\d+)/(\d+)X"),
                                  ('"ThinkPad", "ThinkBook"', '"ThinkPad", "Book"'),
                                  ("starts[1:] + [len(text)]", "starts[1:]")]:
        assert original in source
        try:
            checks(before,ast.parse(source.replace(original,replacement,1)))
        except AssertionError:
            continue
        raise AssertionError("Survived: "+original)
    print("Suffix inclusions valid, offset step UNSAT, duplicate witness SAT, five controls rejected")
    print("Counterexample, estimated profit in cents",[(r,estimate(30001,10000,r)) for r in (.065,.08,.13)])


if __name__ == "__main__":
    run()
