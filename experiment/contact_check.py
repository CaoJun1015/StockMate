"""Check the two query templates by inlining the candidate's private helpers."""
import ast
from copy import deepcopy

from interfaces import FIRST
from run import git

CANDIDATE = "a098d3a40133eef3168bdb1df572df69e36b0cbb"
PATH = "src/models/queries.py"
TARGETS = ("list_customers", "get_customer", "list_suppliers", "get_supplier")
HELPERS = ("_list_contacts", "_get_contact")
SELECTS = ("_CUSTOMERS", "_SUPPLIERS")


class Substitute(ast.NodeTransformer):
    def __init__(self, names):
        self.names = names

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Load) and node.id in self.names:
            return deepcopy(self.names[node.id])
        return node

    def visit_BinOp(self, node):
        node = self.generic_visit(node)
        if isinstance(node.op, ast.Add) and all(isinstance(x, ast.Constant) and type(x.value) is str
                                                for x in (node.left, node.right)):
            return ast.Constant(node.left.value + node.right.value)
        return node

    def visit_JoinedStr(self, node):
        values = []
        for part in self.generic_visit(node).values:
            if isinstance(part, ast.FormattedValue):
                assert part.conversion == -1 and part.format_spec is None
                part = part.value
            assert isinstance(part, ast.Constant) and type(part.value) is str
            values.append(part.value)
        return ast.Constant("".join(values))


def inline(module):
    """Replace just the two leaf helpers at the four verified direct call sites."""
    constants, helpers = {}, {}
    for node in list(module.body):
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) in SELECTS:
            assert len(node.targets) == 1 and type(ast.literal_eval(node.value)) is str
            constants[node.targets[0].id] = node.value
        elif isinstance(node, ast.FunctionDef) and node.name in HELPERS:
            assert not node.decorator_list and not node.args.defaults and len(node.args.args) == 3
            helpers[node.name] = node
        else:
            continue
        module.body.remove(node)
    assert set(constants) == set(SELECTS) and set(helpers) == set(HELPERS)
    for fn in module.body:
        if isinstance(fn, ast.FunctionDef) and fn.name in TARGETS:
            ret, = fn.body
            assert isinstance(ret, ast.Return) and isinstance(ret.value, ast.Call)
            call = ret.value
            assert not call.keywords and all(isinstance(a, ast.Name) for a in call.args)
            helper = helpers[call.func.id]
            values = dict(zip([a.arg for a in helper.args.args], call.args, strict=True))
            values["select"] = constants[values["select"].id]
            fn.body = [Substitute(values).visit(deepcopy(stmt)) for stmt in helper.body]


def normalize(module, keyword_present):
    """Treat keyword truth as a shared input. Keep the keyword and ID values symbolic."""
    for fn in module.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name not in TARGETS:
            continue
        scope, = fn.body
        assert isinstance(scope, ast.With)
        if fn.name.startswith("get_"):
            scope.body = [Substitute({}).visit(s) for s in scope.body]
            continue
        env, result = {}, []
        guard, = [s for s in scope.body if isinstance(s, ast.If)]
        assert ast.unparse(guard.test) == "keyword" and not guard.orelse
        for child in scope.body:
            branch = (guard.body if keyword_present else []) if child is guard else [child]
            for statement in branch:
                stmt = Substitute(env).visit(statement)
                if isinstance(stmt, ast.AnnAssign) and ast.unparse(stmt.target) == "params":
                    stmt = ast.Assign([stmt.target], stmt.value)
                if isinstance(stmt, ast.Assign) and ast.unparse(stmt.targets[0]) in ("where","sql","rows"):
                    target, = stmt.targets
                    if target.id == "rows":
                        assert ast.unparse(stmt.value).endswith(".fetchall()")
                        assert ast.unparse(scope.body[-1]) == "return [dict(row) for row in rows]"
                        assert child is scope.body[-2]
                    else:
                        assert type(ast.literal_eval(stmt.value)) is str
                    env[target.id] = stmt.value
                elif isinstance(stmt, ast.AugAssign):
                    assert isinstance(stmt.op, ast.Add) and stmt.target.id in ("where","sql")
                    assert type(ast.literal_eval(stmt.value)) is str
                    env[stmt.target.id] = ast.Constant(env[stmt.target.id].value + stmt.value.value)
                else:
                    result.append(stmt)
        scope.body = result
    return ast.dump(module)


def equivalent(first, candidate):
    for present in (False, True):
        tree = ast.parse(candidate)
        inline(tree)
        if normalize(ast.parse(first), present) != normalize(tree, present):
            return False
    return True


if __name__ == "__main__":
    assert __debug__
    assert git("diff","--name-only",FIRST,CANDIDATE,"--","src","run.py","tests") == PATH
    original = git("show", FIRST+":"+PATH)
    candidate = git("show", CANDIDATE+":"+PATH)
    assert equivalent(original, candidate)
    for before, after in (("_get_contact(_SUPPLIERS,", "_get_contact(_CUSTOMERS,"),
                          ("_list_contacts(_CUSTOMERS,", "_list_contacts(_SUPPLIERS,"),
                          ("note,default_tax_rate FROM customers", "note FROM customers"),
                          ('sql = select + " WHERE deleted_at IS NULL"', 'sql = select + " WHERE 1=1"'),
                          ('sql + " ORDER BY name"', 'sql + " ORDER BY id"'),
                          (" AND matches_text(?,name,wechat,qq,phone,note,id)", " AND matches_text(?,name)")):
        assert before in candidate
        assert not equivalent(original, candidate.replace(before,after,1)), before
    print("Four contact functions match after inlining. Six negative controls rejected.")
