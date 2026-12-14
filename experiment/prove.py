"""Pure mathematical claims only. Unsatisfiability is relative to the listed assumptions."""
import z3 as z

n, a, r, cash, paid, refunded, bound, units, take = z.Ints("n a r cash paid refunded bound units take")
sale = r - z.If(n-a < r, n-a, r)
released = z.If(a > n-r, a-(n-r), 0)
purchase = z.If(r < a, r, a)
amounts = [0 <= a, a <= n, 0 <= r, r <= n]


def prove(name, assumptions, claim):
    s = z.Solver()
    s.add(*assumptions)
    if s.check() != z.sat:
        raise AssertionError("Vacuous or unknown domain: "+name)
    s.add(z.Not(claim))
    if s.check() != z.unsat:
        raise AssertionError((name, s.sexpr(), s.check()))
    print(name, "negation UNSAT")


def run():
    print("Z3", z.get_version_string())
    prove("I01 sales cap equals release", amounts, sale == released)
    prove("I02 cap ordering", amounts, z.And(0 <= sale, sale <= purchase, purchase <= r, purchase <= a))
    prove("I03 allocation after sale", amounts, z.And(0 <= a-released, a-released <= n-r))
    prove("I04 retention", amounts+[0 <= cash, cash <= sale],
          z.And(released-cash >= 0, (a-released)+(released-cash)+cash == a))
    # Source invariant: paid = assigned + previously refunded + available.
    prove("I05 source after release and refund",
          [a >= 0, refunded >= 0, paid >= a+refunded, 0 <= bound, bound <= a, 0 <= cash, cash <= bound],
          paid - (a-bound) - (refunded+cash) >= 0)
    prove("I06 inventory step", [units >= 0, 0 < take, take <= units],
          z.And(units-take >= 0, (units-take)+take == units))
    # One request, serialized by a write transaction. A rollback publishes neither
    # the request nor a posting. Interleaving and lock acquisition are not axioms of SQLite here.
    saved, commit = z.Bools("saved commit")
    postings = z.Int("postings")
    accepted = z.And(z.Not(saved), commit)
    following = z.Or(saved, accepted)
    count = postings + z.If(accepted, 1, 0)
    consistent = postings == z.If(saved, 1, 0)
    prove("I07 request base", [z.Not(saved), postings == 0], consistent)
    prove("I07 serialized request step", [consistent],
          z.And(count == z.If(following, 1, 0), count <= 1))
    retry_count = count + z.If(following, 0, 1)
    prove("I08 successful retry converges after either outcome", [consistent, z.Not(saved)],
          retry_count == 1)
    # Countermodel for checking before acquiring a lock and never checking again.
    seen1, seen2 = z.Bools("seen1 seen2")
    unsafe = z.Solver()
    unsafe.add(z.Not(saved), seen1 == saved, seen2 == saved,
               z.If(seen1,0,1) + z.If(seen2,0,1) > 1)
    if unsafe.check() != z.sat:
        raise AssertionError("Expected stale-read countermodel")
    print("H02 two unchecked pre-lock misses permit two postings in the abstract model")
    s = z.Optimize()
    s.add(*amounts, n > 0, sale != purchase)
    for x in (n, a, r):
        s.minimize(x)
    if s.check() != z.sat:
        raise AssertionError("No H01 witness")
    witness = tuple(s.model().eval(x).as_long() for x in (n, a, r, sale, purchase))
    if witness != (2,1,1,0,1):
        raise AssertionError(witness)
    print("H01 counterexample (n,a,r,sale,purchase)", witness)


if __name__ == "__main__":
    run()
