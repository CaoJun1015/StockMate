"""Additional native-revision witnesses. No historic database files or packaged processes."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
from unittest.mock import patch

DAY = "2026-10-01"
PAIRS = {
    "H15.balance": ("0177a7e", "75bb69b"),
    "H16.margin": ("a708607", "b5f054d"),
    "H17.late": ("20076d6", "342e2c5"),
    "H18.serial": ("ab72056", "79c8ea4"),
    "H22.backup": ("75bb69b", "da08ec4"),
    "H22.stale": ("9b5241e", "15db413"),
}
CONTROLS = ("79c8ea4", "11cdf50", "a098d3a")


def balance(root, n):
    from test_pending_regressions import MigrationReconcileRestoreTests
    from src.models.connection import transaction
    from src.models.queries import export_backup_data
    from src.services.party_service import CustomerService
    test = MigrationReconcileRestoreTests()
    try:
        test.setUp()
        # Model the nullable column left by older upgrades, with no implicit default.
        with transaction(test.db) as db:
            for table in ("customers", "suppliers"):
                db.execute(f"ALTER TABLE {table} RENAME COLUMN balance_cents TO existing_balance")
                db.execute(f"ALTER TABLE {table} ADD COLUMN balance_cents INTEGER")
                db.execute(f"UPDATE {table} SET balance_cents=existing_balance")
                db.execute(f"ALTER TABLE {table} DROP COLUMN existing_balance")
        customer = CustomerService(test.db).create(name=f"新增{n}")
        batch = test.stock.receive_batch(product_id=test.product, purchase_price_cents=n, quantity=1,
            date=test.day, supplier_name=f"供应商{n}", settlement_mode="paid", account_id=test.account)
        rows = export_backup_data(test.db)
        assert rows["customers"][-1]["id"] == customer and rows["batches"][-1]["id"] == batch
        assert rows["batches"][-1]["supplier_id"] == rows["suppliers"][-1]["id"]
        return [rows[t][-1]["balance_cents"] for t in ("customers","suppliers")]
    finally:
        test.doCleanups()


def stock_db(root):
    from src.models.migrations import migrate_database
    from src.services.finance_service import FinanceService
    from src.services.inventory_service import InventoryService
    db = root/"diaohuo.db"
    migrate_database(db)
    account, = FinanceService(db).initialize_finance(DAY, [dict(name="现金", opening_balance_cents=100000)])
    return db, account, InventoryService(db)


def margin(root, gap):
    from openpyxl import load_workbook
    from src.models.queries import search_quotes
    from src.services.order_service import OrderService
    from src.services.party_service import CustomerService
    from src.services.product_service import ProductService
    from src.utils.excel_export import export_quotes_to_excel
    db, account, stock = stock_db(root)
    product = ProductService(db).create(series="隔离机型")
    customer = CustomerService(db).create(name="样本")
    batches = [stock.receive_batch(product_id=product, purchase_price_cents=cost, quantity=1,
               date=DAY, settlement_mode="paid", account_id=account) for cost in (100,100+gap)]
    quote = OrderService(db).create_quote(batch_id=batches[0], customer_id=customer,
        quote_price_cents=300, quote_quantity=2, quote_date=DAY)
    stock.ship_quote(quote, shipped_date=DAY, allocations=[dict(batch_id=b,quantity=1) for b in batches])
    rows = search_quotes(date_to=DAY, db_path=db)
    assert [r["id"] for r in rows] == [quote]
    with closing(load_workbook(export_quotes_to_excel(rows, root/"check.xlsx"))) as book:
        return [round(book.active[k].value*100) for k in ("M2","M3")]


def late(root, folder):
    from src.models.migrations import migrate_database
    from src.ui import startup_source
    target = root/"diaohuo.db"
    migrate_database(target)
    (root/"source-confirmed-v1").touch()
    legacy = root/folder/"diaohuo.db"
    legacy.parent.mkdir()
    migrate_database(legacy)
    before = [p.read_bytes() for p in (target,legacy)]
    with patch.object(startup_source, "get_database_path", return_value=target), \
         patch.object(startup_source, "get_app_path", return_value=root), \
         patch.object(startup_source, "diagnostics"), \
         patch.object(sys, "frozen", True, create=True), \
         patch.dict(os.environ, DIAOHUO_DATA_DIR=str(legacy.parent)), \
         patch.object(startup_source.QInputDialog, "getItem", return_value=("",False)) as prompt:
        result = startup_source.select_source()
        if prompt.called:
            assert any(str(legacy) in line for line in prompt.call_args.args[3])
    assert before == [p.read_bytes() for p in (target,legacy)]
    return [prompt.call_count, result]


def serial(root, n):
    from src.models.queries import get_sn_lifecycle
    from src.services.product_service import ProductService
    db, account, stock = stock_db(root)
    sn = f"SN000{n}"
    products = {}
    for i in range(n):
        pid = ProductService(db).create(series=f"机型{i}")
        products[pid] = stock.receive_batch(product_id=pid, purchase_price_cents=1, quantity=1,
            sn_list=sn, date=DAY, settlement_mode="paid", account_id=account)
    result = get_sn_lifecycle(sn, db)
    if result["events"]:
        assert sorted(e["batch_id"] for e in result["events"]) == sorted(products.values())
    else:
        assert {c.number for c in result["choices"]} == set(products)
        for pid,batch in products.items():
            rows = get_sn_lifecycle(sn, db, product_id=pid)["events"]
            assert [(e["product_id"],e["batch_id"]) for e in rows] == [(pid,batch)]
    return [result["status"],len(result["events"])]


def backup(root, message):
    from test_pending_regressions import MigrationReconcileRestoreTests
    from src.models.connection import DatabaseRestoreError
    from src.models.queries import export_backup_data
    from src.services.historical_repair_service import HistoricalRepairService
    t = MigrationReconcileRestoreTests()
    try:
        t.setUp()
        supplier = t._legacy_supplier_missing_balance()
        before = export_backup_data(t.db)
        error = OSError(message)
        with patch("src.services.historical_repair_service.create_backup", side_effect=error):
            try:
                HistoricalRepairService(t.db).apply_missing_supplier_balances({supplier:-600})
            except OSError as exc:
                assert exc is error
                result = "OSError"
            except DatabaseRestoreError as exc:
                assert exc.__cause__ is error and exc.safety_backup is None
                assert "安全备份失败" in str(exc) and message in str(exc)
                result = "DatabaseRestoreError"
            else:
                raise AssertionError("No backup failure")
        assert before == export_backup_data(t.db)
        return result
    finally:
        t.doCleanups()


def stale(root, stage):
    from test_pending_regressions import _Base
    from src.models.connection import DatabaseRestoreError, transaction
    from src.models.queries import export_backup_data
    from src.services.party_service import CustomerService
    from src.services.historical_repair_service import HistoricalRepairService
    t = _Base()
    try:
        t.setUp()
        batch = t.stock.receive_batch(product_id=t.product, purchase_price_cents=1, quantity=1,
            date=t.day, settlement_mode="paid", account_id=t.account)
        quote = t.order.create_quote(batch_id=batch, customer_id=t.customer, quote_price_cents=2,
            quote_quantity=1, quote_date=t.day)
        t.stock.ship_quote(quote, shipped_date=t.day)
        t.payments.receive_customer_payment(t.customer, 1, t.day, account_id=t.account)
        svc = HistoricalRepairService(t.db)
        assert svc.audit().report.is_clean
        # One deliberate discrepancy on a disposable synthetic copy.
        with transaction(t.db) as db:
            db.execute("UPDATE quotes SET received_amount_cents=0 WHERE id=?", (quote,))
        plan = svc.audit()
        assert len(plan.repairable) == 1 and plan.repairable[0].entity_id == quote
        real = svc._create_verified_backup
        snapshot = []

        def edit():
            CustomerService(t.db).create(name="另一个客户")
            snapshot.append(export_backup_data(t.db))

        def save():
            result = real()
            if stage == "备份后":
                edit()
            return result

        if stage == "预览后":
            edit()
        with patch.object(svc, "_create_verified_backup", side_effect=save):
            try:
                svc.apply(plan, reason="隔离验证")
            except DatabaseRestoreError as exc:
                assert stage+"数据已变化" in str(exc)
                assert [export_backup_data(t.db)] == snapshot
                return "拒绝且无额外写入"
        assert snapshot[0]["quotes"][0]["received_amount_cents"] == 0
        assert export_backup_data(t.db)["quotes"][0]["received_amount_cents"] == 1
        return "过期预览仍提交"
    finally:
        t.doCleanups()


def finance_branch(work):
    """Isolated 31e39bc path only. Check that reinitialization preserves an enabled ledger."""
    from src.models.connection import connect, transaction
    from src.models.finance_queries import list_operating_entries
    from src.models.migrations import migrate_database
    from src.services.database_service import initialize_database
    from src.services.finance_service import FinanceService
    from src.services.payment_service import PaymentService
    from src.services.reconciliation_service import ReconciliationService
    for amount in (1, 500):
        path = work/f"finance-{amount}.db"
        migrate_database(path)
        account, = FinanceService(path).initialize_finance(DAY, [dict(name="现金", opening_balance_cents=12345)])
        with transaction(path) as db:
            supplier = db.execute("INSERT INTO suppliers(name) VALUES ('合成')").lastrowid
        PaymentService(path).record_supplier_payment(supplier,amount,DAY,account_id=account)
        for cycle in range(3):
            if cycle:
                initialize_database(path)
            with closing(connect(path, read_only=True)) as db:
                cash = db.execute("SELECT SUM(debit_cents-credit_cents) FROM ledger_lines WHERE account_id=?",
                                  (account,)).fetchone()[0]
                balance = db.execute("SELECT balance_cents FROM suppliers WHERE id=?", (supplier,)).fetchone()[0]
            rows = list_operating_entries(business_cash_only=True, exclude_opening=True, limit=None, db_path=path)
            assert [(r["event_type"],r["cash_change_cents"]) for r in rows] == [("supplier_payment",-amount)]
            assert (cash, balance) == (12345-amount, -amount)
            assert ReconciliationService(path).run().is_clean
            yield ["H20.finance", [amount,cycle], [cash,balance,len(rows)]]


def run(work, revision):
    assert __debug__
    cases = [
        ("H15.balance", balance, (1,125), lambda n: ([None,None],[0,0])),
        ("H16.margin", margin, (1,50,301), lambda n: ([400,400],[400-n]*2)),
        ("H17.late", late, ("data","override"), lambda n: ([0,True],[1,False])),
        ("H18.serial", serial, (2,3), lambda n: (["未知/异常",n],["请选择机型",0])),
        ("H22.backup", backup, ("磁盘满","拒绝访问"), lambda n: ("OSError","DatabaseRestoreError")),
        ("H22.stale", stale, ("预览后","备份后"), lambda n: ("过期预览仍提交","拒绝且无额外写入")),
    ]
    records = []
    for key, fn, samples, oracle in cases:
        old, new = PAIRS[key]
        if revision[:7] not in (*CONTROLS,old,new):
            continue
        for index, sample in enumerate(samples):
            root = work/f"{key}-{index}"
            root.mkdir()
            actual = fn(root, sample)
            expected = oracle(sample)[int(revision[:7] != old)]
            assert actual == expected, (revision,key,sample,actual,expected)
            records.append([revision,key,sample,actual])
    if revision.startswith("31e39bc"):
        records.extend([revision,*row] for row in finance_branch(work))
    assert records
    (work/"native.json").write_text(json.dumps(records,ensure_ascii=False),encoding="utf8")


if __name__ == "__main__":
    from run import REPO, git, launch
    import tempfile
    refs = list(dict.fromkeys([r for pair in PAIRS.values() for r in pair]+list(CONTROLS)+["31e39bc"]))
    (REPO/"test-output").mkdir(exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="native-",dir=REPO/"test-output"))
    print(directory, flush=True)
    for ref in refs:
        files = git("ls-tree", "-r", "--name-only", ref).lower().splitlines()
        if any(p.endswith((".db",".sqlite",".sqlite3",".bak")) or ".db." in p for p in files):
            raise ValueError("Tracked database or backup", ref)
        folder = launch("replay",ref,19009)
        data = json.loads((folder/"native.json").read_text(encoding="utf8"))
        with (directory/"native.jsonl").open("a",encoding="utf8") as out:
            for row in data:
                print(json.dumps(row,ensure_ascii=False),file=out)
    print("PASS",directory)
