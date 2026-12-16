"""Round 2. Run only via run.py evidence, inside its guarded checkout."""
from __future__ import annotations

import ast
from contextlib import closing
from decimal import Decimal, ROUND_HALF_UP
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock, patch

from __main__ import git
from src.models import connection, migrations, queries

MIG = "src/models/migrations.py"
QUERY = "src/models/queries.py"
OLD = "src/models/database.py"
REPAIR = "src/services/historical_repair_service.py"
DAY = "2026-10-01"


@cache
def source(ref, path):
    # Never check out old trees. Some of them tracked databases.
    assert path.endswith(".py")
    return git("show", f"{ref}:{path}", cwd=Path.cwd())


def extract(ref, path, names, *, owner=None, **deps):
    """Select reviewed definitions without executing historical module startup."""
    filename = f"{ref}:{path}"
    tree = ast.parse(source(ref, path))
    if owner:
        tree, = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == owner]
    selected = []
    for name in names.split():
        node, = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name]
        assert not node.decorator_list
        selected.append(node)
    ns = dict(sqlite3=sqlite3, Decimal=Decimal, ROUND_HALF_UP=ROUND_HALF_UP, closing=closing,
              DatabaseMigrationError=migrations.DatabaseMigrationError, **deps)
    exec(compile(ast.Module(selected, []), filename, "exec"), ns)
    return SimpleNamespace(**ns)


def memory():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    return closing(db)


def money(ref, value):
    pairs = migrations.LEGACY_MONEY_COLUMNS
    funcs = extract(ref, MIG, "_columns _to_cents _validate_v2_money", LEGACY_MONEY_COLUMNS=pairs)
    with memory() as db:
        for table, (field, cents) in pairs.items():
            extra = ",received_amount REAL,received_amount_cents INTEGER" if table == "quotes" else ""
            db.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY,{field} REAL,{cents} INTEGER{extra})")
            db.execute(f"INSERT INTO {table}({field}) VALUES (?)", (value/100,))
        db.execute("UPDATE quotes SET received_amount=?", (value/100,))
        db.commit()
        try:
            with db:
                funcs._validate_v2_money(db)
                funcs._validate_v2_money(db)
        except migrations.DatabaseMigrationError as exc:
            assert "REAL/整数分金额不一致" in str(exc) and "None" in str(exc)
            return "拒绝空分值"
        result = [db.execute(f"SELECT {field} FROM {table}").fetchone()[0]
                  for table, (_, field) in pairs.items()]
        result.append(db.execute("SELECT received_amount_cents FROM quotes").fetchone()[0])
        assert result == [value]*6
        for bad in (value/100 + 1, value/100 + .001):
            try:
                with db:
                    db.execute("UPDATE payments SET amount=?", (bad,))
                    funcs._validate_v2_money(db)
            except migrations.DatabaseMigrationError:
                assert db.execute("SELECT amount FROM payments").fetchone()[0] == value/100
            else:
                raise AssertionError("Conflicting or sub-cent payment accepted")
        return result


def balance(ref, name):
    funcs = extract(ref, "src/models/repositories.py", "insert_customer insert_supplier")
    with memory() as db:
        result = []
        for party in ("customer", "supplier"):
            db.execute(f"CREATE TABLE {party}s(id INTEGER PRIMARY KEY,name,wechat,qq,phone,note,"
                       "default_tax_rate,balance_cents INTEGER)")
            key = getattr(funcs, "insert_"+party)(db, name=name)
            result.append(db.execute(f"SELECT balance_cents FROM {party}s WHERE id=?", (key,)).fetchone()[0])
        return result


def snapshot(ref, path, size):
    tables = ("customers", "quotes")
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        for table in tables:
            writer.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY)")
            writer.executemany(f"INSERT INTO {table} VALUES (?)", [(n,) for n in range(size)])
        writer.commit()

        class Reader(sqlite3.Connection):
            def execute(self, sql, *args):
                if 'FROM "quotes"' in sql:
                    with writer:
                        for table in tables:
                            writer.execute(f"INSERT INTO {table} VALUES (?)", (size,))
                return super().execute(sql, *args)

        def connect(db_path, read_only):
            assert read_only and db_path == path
            db = sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, factory=Reader)
            db.row_factory = sqlite3.Row
            return db

        fn = extract(ref, QUERY, "export_backup_data", BACKUP_TABLES=tables, connect=connect)
        rows = fn.export_backup_data(path)
        assert all(writer.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == size+1 for t in tables)
        return [len(rows[t]) for t in tables]


def margin(ref, path, gap):
    from openpyxl import load_workbook
    from src.utils import excel_export
    deps = {k: v for k, v in vars(excel_export).items() if not k.startswith("_")}
    if ref != "a708607":
        helpers = extract(ref, "src/utils/quote_profit.py", "quote_profit summarize_quotes")
        deps.update(quote_profit=helpers.quote_profit, summarize_quotes=helpers.summarize_quotes)
    funcs = extract(ref, "src/utils/excel_export.py", "_save_workbook_atomically export_quotes_to_excel", **deps)
    row = dict(status="已出库", purchase_price_cents=100, quote_price_cents=300, quote_quantity=2,
               actual_sales_cents=600, actual_cost_cents=200+gap, quote_date=DAY)
    with closing(load_workbook(funcs.export_quotes_to_excel([row], path))) as book:
        return [round(book.active[key].value*100) for key in ("M2", "M3")]


def export_view(ref, count):
    filters = ("机型", DAY, DAY, "已出库")
    view = Mock(record_sort="id", _last_filter_key=filters, _all_quotes=list(range(count)),
                _page_quotes=[0], _page_size=1)
    view.record_search.text.return_value = filters[0]
    for date in (view.date_from, view.date_to):
        date.date.return_value.toString.return_value = DAY
    view.status_filter.currentText.return_value = filters[-1]
    view._filters.return_value = filters
    result = []

    def search(keyword, start, end, status, **kwargs):
        assert (keyword, start, end, status) == filters
        return list(range(count+1))  # One additional matching quote since refresh.

    def start(owner, key, fn, success, failure):
        fn()
        return True

    fn = extract(ref, "src/ui/record_tab.py", "on_export_records_excel", owner="RecordTab",
                 search_quotes=search, export_quotes_to_excel=result.extend, start_background_task=start)
    fn.on_export_records_excel(view)
    return result


def costs(ref, cost, drift):
    # Reduced v4 schema with the target tables already present. No schema version changes.
    funcs = extract(ref, MIG, "_migrate_v4_to_v5", _table_exists=migrations._table_exists,
                    _execute_current_schema=lambda db: None)
    with memory() as db:
        db.executescript("""
            CREATE TABLE batches(id,date,product_id,quantity,purchase_price_cents,sn_list,remaining);
            CREATE TABLE quotes(id,batch_id,sn_list);
            CREATE TABLE ledger_entries(id,event_type,source_type,source_id);
            CREATE TABLE shipment_snapshots(id,quote_id,quantity,unit_cost_cents,cost_cents,shipped_date,ledger_entry_id);
            CREATE TABLE shipment_allocations(id INTEGER PRIMARY KEY,shipment_snapshot_id,batch_id,quantity,
                                              unit_cost_cents,cost_cents,sn_list);
            CREATE TABLE inventory_movements(movement_date,movement_type,product_id,batch_id,quantity_delta,
                unit_cost_cents,total_cost_cents,source_type,source_id,shipment_allocation_id,ledger_entry_id,
                sn_list,idempotency_key);
            CREATE TABLE sales_returns(id,quote_id,quantity,restock_quantity,return_date,cost_cents,ledger_entry_id);
            CREATE TABLE purchase_returns(id,batch_id);
            INSERT INTO quotes VALUES(1,1,'');
        """)
        db.execute("INSERT INTO batches VALUES(1,?,1,2,?,'',1)", (DAY, cost+1))
        db.execute("INSERT INTO shipment_snapshots VALUES(1,1,2,?,?,?,1)", (cost, 2*cost+(drift=="sale"), DAY))
        db.execute("INSERT INTO sales_returns VALUES(1,1,1,1,?,?,2)", (DAY, cost+(drift=="return")))
        db.commit()
        try:
            with db:
                funcs._migrate_v4_to_v5(db)
        except migrations.DatabaseMigrationError as exc:
            assert ("原出库快照" if drift == "return" else "历史单位成本") in str(exc)
            assert not db.execute("SELECT * FROM inventory_movements").fetchall()
            assert not db.execute("SELECT * FROM shipment_allocations").fetchall()
            return "拒绝并回滚"
        unit, = db.execute("SELECT unit_cost_cents FROM shipment_allocations").fetchone()
        return [unit, *[r[0] for r in db.execute(
            "SELECT unit_cost_cents FROM inventory_movements WHERE movement_type LIKE 'sales_%' ORDER BY rowid")]]


def late_source(ref, root, location):
    from src.ui import startup_source
    root.mkdir()
    target = root/"diaohuo.db"
    migrations.migrate_database(target)
    (root/"source-confirmed-v1").touch()
    legacy = root/location/"diaohuo.db"
    legacy.parent.mkdir()
    with closing(sqlite3.connect(legacy)) as db:
        db.execute("CREATE TABLE products(id)")
    prompt = Mock(return_value=("", False))
    names = "select_source candidates"
    if ref != "20076d6":
        names += " _candidate_paths _legacy_signature"
    deps = dict(vars(startup_source))
    deps.update(hashlib=hashlib, get_database_path=lambda: target, get_app_path=lambda: root, diagnostics=Mock(),
                sys=SimpleNamespace(frozen=True), QInputDialog=SimpleNamespace(getItem=prompt),
                os=SimpleNamespace(environ={"DIAOHUO_DATA_DIR": str(legacy.parent)}))
    funcs = extract(ref, "src/ui/startup_source.py", names, **{k:v for k,v in deps.items()
                    if not k.startswith("__") and k not in ("sqlite3","closing")})
    before = [p.read_bytes() for p in (target, legacy)]
    with patch.dict(os.environ, DIAOHUO_DATA_DIR=str(legacy.parent)):
        result = funcs.select_source()
    assert before == [p.read_bytes() for p in (target, legacy)]
    if prompt.called:
        assert any(str(legacy) in choice for choice in prompt.call_args.args[3])
    return [prompt.call_count, result]


def serial_pair(sn, count):
    from test_backup_quote_profit import QuoteAndBackupTests, ProductService
    test = QuoteAndBackupTests()
    try:
        test.setUp()
        products = {}
        for n in range(count):
            pid = ProductService(test.db).create(series=f"机型{n}")
            products[pid] = test.stock.receive_batch(product_id=pid, purchase_price_cents=1,
                quantity=1, date=DAY, sn_list=sn, settlement_mode="paid", account_id=test.account)
        old = extract("ab72056", QUERY, "get_sn_lifecycle", connect=connection.connect)
        before = old.get_sn_lifecycle(sn, test.db)
        after = queries.get_sn_lifecycle(sn, test.db)
        assert sorted(e["batch_id"] for e in before["events"]) == sorted(products.values())
        assert {c.number for c in after["choices"]} == set(products)
        for pid, batch in products.items():
            result = queries.get_sn_lifecycle(sn, test.db, product_id=pid)
            assert [(e["product_id"], e["batch_id"]) for e in result["events"]] == [(pid, batch)]
        return [before["status"], len(before["events"])], [after["status"], len(after["events"])]
    finally:
        test.doCleanups()


def bulk(ref, funcs, db, amount, handles):
    """Use the original payment loop and its transaction scope, without starting the UI."""
    tree = ast.parse(source(ref, "src/main.py"))
    loop, = [n for n in ast.walk(tree) if isinstance(n, ast.For)
             and ast.unparse(n.iter) == "unpaid" and "apply_amount" in ast.unparse(n)]
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    if ref == "d698a3d":
        block = [loop]
    else:
        block = [parents[loop]]
        assert isinstance(block[0], ast.Try)
    wrapper = ast.parse("def collect():\n    remaining = data['amount']").body[0]
    wrapper.body.extend(block)
    box = Mock()
    ctx = dict(vars(funcs), conn=funcs.get_connection(), self=None, QMessageBox=box,
               data=dict(amount=amount*2, pay_date=DAY, method="现金", remark=""),
               unpaid=[(i,0,0,0,amount) for i in (1,2)], customer_id=1)
    exec(compile(ast.Module([wrapper], []), ref+":src/main.py", "exec"), ctx)
    try:
        ctx["collect"]()
    except sqlite3.IntegrityError as exc:
        assert ref == "d698a3d" and "second" in str(exc)
        assert not db.in_transaction
    else:
        assert "second" in str(box.critical.call_args) and not db.in_transaction
    finally:
        for handle in handles[1:]:
            handle.close()
    return [db.execute("SELECT count(*) FROM payments").fetchone()[0],
            db.execute("SELECT SUM(received_amount) FROM quotes").fetchone()[0]]


def legacy(ref, case, n):
    # Reopen the same synthetic database for old APIs that own their connections.
    uri = "file:legacy?mode=memory&cache=shared"

    handles = []

    def connect():
        db = sqlite3.connect(uri, uri=True)
        db.row_factory = sqlite3.Row
        handles.append(db)
        return db

    names = {"id":"add_quote", "paid":"add_payment", "delete":"delete_quote",
             "partial":"_update_quote_payment_status", "bulk":"add_payment"}[case]
    if ref == "8abbab8" and case in ("bulk","paid"):
        names += " _add_payment_raw"
    funcs = extract(ref, OLD, names, get_connection=connect)
    with closing(connect()) as db:
        db.executescript("""
            CREATE TABLE batches(id,remaining);
            INSERT INTO batches VALUES(1,0);
            CREATE TABLE quotes(id INTEGER PRIMARY KEY,batch_id,customer_id,quote_price,quote_quantity,
                                quote_date,remark,paid,status,received_amount,sn_list);
            CREATE TABLE payments(id INTEGER PRIMARY KEY,quote_id,customer_id,supplier_id,type,amount,
                                  pay_date,method,remark);
            CREATE TRIGGER fault BEFORE INSERT ON payments WHEN NEW.quote_id=2
                BEGIN SELECT RAISE(ABORT,'second'); END;
        """)
        if case == "id":
            db.execute("INSERT INTO quotes(id) VALUES (?)", (n,))
            db.commit()
            actual = funcs.add_quote(1, 1, 1, 1, DAY)
            assert db.execute("SELECT max(id) FROM quotes").fetchone()[0] == n+1
            return actual
        db.executemany("INSERT INTO quotes(id,batch_id,quote_price,quote_quantity,status,received_amount) "
                       "VALUES (?,1,1,?,?,0)", [(i,n,"已报价" if case=="partial" else "已出库") for i in (1,2)])
        db.commit()
        if case == "bulk":
            return bulk(ref, funcs, db, n, handles)
        if case == "delete":
            funcs.delete_quote(1)
            assert not db.execute("SELECT id FROM quotes WHERE id=1").fetchone()
            return db.execute("SELECT remaining FROM batches").fetchone()[0]
        if case == "paid":
            funcs.add_payment(quote_id=1, amount=n)
        else:
            db.execute("UPDATE quotes SET received_amount=? WHERE id=1", (n/2,))
            funcs._update_quote_payment_status(db, 1)
        return list(db.execute("SELECT paid,status FROM quotes WHERE id=1").fetchone())


def backup_error(ref, error):
    service = Mock()
    service._create_verified_backup.side_effect = OSError(error)
    funcs = extract(ref, REPAIR, "apply_missing_supplier_balances", owner="HistoricalRepairService",
                    DatabaseRestoreError=connection.DatabaseRestoreError)
    try:
        funcs.apply_missing_supplier_balances(service, {1: 10})
    except OSError as exc:
        assert str(exc) == error
        return "OSError"
    except connection.DatabaseRestoreError as exc:
        assert error in str(exc) and "安全备份失败" in str(exc) and exc.safety_backup is None
        return "DatabaseRestoreError"
    raise AssertionError("Backup failure ignored")


def stale(stage):
    from test_self_repair import SelfRepairTests, CustomerService, export_backup_data
    test = SelfRepairTests()
    try:
        test.setUp()
        test.corrupt_caches()  # Disposable fault fixture used by the existing repair suite.
        svc = test.service
        plan = svc.audit()
        create_backup = svc._create_verified_backup
        expected = []

        def change():
            CustomerService(test.db).create(name="隔离新增")
            expected.append(export_backup_data(test.db))

        def backup():
            result = create_backup()
            if stage == "备份后":
                change()
            return result

        if stage == "预览后":
            change()
        with patch.object(svc, "_create_verified_backup", side_effect=backup):
            with test.assertRaisesRegex(connection.DatabaseRestoreError, stage+"数据已变化"):
                svc.apply(plan, reason="隔离试算")
        assert expected == [export_backup_data(test.db)]
        return "拒绝且无额外写入"
    finally:
        test.doCleanups()


def cleanup_model(root):
    # No process lookup or filesystem operation. Execute the historical set filters with spies.
    script = "scripts/validate_packaged_startup.py"
    tree = ast.parse(source("91ef664", script))
    stop, = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and ast.unparse(n.func) == "stop_created_processes"]
    assert ast.unparse(stop.args[0]) == "process_ids_for_executable(exe) - existing_pids"
    remove = Mock()
    paths = {root/"_MEIold", root/"_MEInew", root.parent/"_MEIoutside"}
    funcs = extract("a29cd88", script, "cleanup_created_mei", Path=Path,
                    tempfile=SimpleNamespace(gettempdir=lambda: root),
                    transient_mei_dirs=lambda: paths, shutil=SimpleNamespace(rmtree=remove))
    funcs.cleanup_created_mei({root/"_MEIold"})
    remove.assert_called_once_with(root/"_MEInew", ignore_errors=True)
    assert "cleanup_created_mei" not in source("HEAD", script)
    assert "require_isolation()" in source("HEAD", script)
    return "历史 PID 差集及模拟目录过滤"


def tax(app, width):
    from PyQt6.QtCore import QPoint, QRect
    from src.ui.quote_panel import QuotePanel
    panel = QuotePanel()
    try:
        panel.resize(width, 720)
        panel.show()
        app.processEvents()
        combo = panel.tax_combo
        assert combo.isEditable()
        combo.setEditText("6.5%")
        assert combo.currentText() == "6.5%"
        controls = [combo, panel.purchase_tax_check, panel.quote_tax_check, panel.quote_img_btn]
        rects = []
        for item in controls:
            rect = QRect(item.mapTo(panel, QPoint()), item.size())
            assert item.isVisible() and panel.rect().contains(rect)
            assert not any(rect.intersects(other) for other in rects)
            rects.append(rect)
        return panel.width()
    finally:
        panel.close()


def run(work):
    from PyQt6.QtWidgets import QApplication
    from src.ui.style import APP_STYLE
    assert __debug__
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(APP_STYLE)
    revision = git("rev-parse", "HEAD", cwd=Path.cwd())
    records = []

    def record(case, sample, old, new, expected, now):
        assert now == expected, (case, sample, now, expected)
        row = [case, sample, old, new, now]
        records.append(row)
        with (work/"trace.jsonl").open("a", encoding="utf8") as out:
            print(json.dumps(row, ensure_ascii=False), file=out)

    def pair(case, sample, fn, pre, post, red, green, *, historical=False):
        before = fn(pre)
        after = fn(post)
        assert red != green and before == red and after == green, (case, sample, before, after)
        record(case, sample, before, after, None if historical else green, None if historical else fn(revision))

    for n in (0, 1, 125, 123456):
        pair("H15.money", n, lambda r: money(r, n), "d790a74", "09473d0", "拒绝空分值", [n]*6)
    for name in ("A", "合成甲"):
        pair("H15.balance", name, lambda r: balance(r, name), "0177a7e", "75bb69b", [None,None], [0,0])
    for n in (0, 1, 5):
        pair("H16.snapshot", n, lambda r: snapshot(r, work/f"{r}-{n}.db", n),
             "a708607", "b5f054d", [n,n+1], [n,n])
    for n in (1, 50, 301):
        pair("H16.margin", n, lambda r: margin(r, work/f"{r}-{n}.xlsx", n),
             "a708607", "b5f054d", [400,400], [400-n]*2)
    for n in (2, 7):
        pair("H16.refresh", n, lambda r: export_view(r, n), "a708607", "b5f054d",
             list(range(n)), list(range(n+1)))
    for n in (1, 125):
        for drift in ("", "sale", "return"):
            pair("H17.cost", [n,drift], lambda r: costs(r, n, drift), "8db27fb", "20076d6",
                 [n+1]*3, "拒绝并回滚" if drift else [n]*3)
    for folder in ("data", "override"):
        pair("H17.late", folder, lambda r: late_source(r, work/f"{r}-{folder}", folder),
             "20076d6", "342e2c5", [0,True], [1,False])
    for n in (2, 3):
        old, new = serial_pair(f"SN000{n}", n)
        assert old == ["未知/异常", n]
        record("H18.serial", n, old, None, ["请选择机型",0], new)
    for n in (1, 2, 17):
        for key, pre, post, red, green in (
            ("id", "54c1f40", "d698a3d", None, n+1),
            ("paid", "d698a3d", "8abbab8", ["否","已收款"], ["是","已收款"]),
            ("delete", "d698a3d", "8abbab8", 0, n),
            ("bulk", "d698a3d", "8abbab8", [1,n], [0,0]),
            ("partial", "8abbab8", "3bbd372", ["否","待确认"], ["否","已报价"]),
        ):
            pair("H19."+key, n, lambda r: legacy(r, key, n), pre, post, red, green, historical=True)
    record("H20.filters", "91ef664/a29cd88", None, None, "历史 PID 差集及模拟目录过滤", cleanup_model(work))
    assert "QPushButton#primaryBtn" in APP_STYLE
    assert 'setObjectName("primaryBtn")' in source("9852110", "src/main.py")
    assert source("b6fd36f", "src/ui/quote_panel.py") == source("b4f78eb", "src/ui/quote_panel.py")
    for width in (640, 960, 1280):
        record("H21.tax", width, None, None, width, tax(app, width))
    for msg in ("磁盘满", "拒绝访问"):
        pair("H22.backup", msg, lambda r: backup_error(r, msg), "75bb69b", "da08ec4",
             "OSError", "DatabaseRestoreError", historical=True)
    for stage in ("预览后", "备份后"):
        record("H22.stale", stage, None, None, "拒绝且无额外写入", stale(stage))
    print("history and guarded controls", len(records))
