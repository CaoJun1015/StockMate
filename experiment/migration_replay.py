"""H15 and H17. Replay schema 2 and 4 upgrades, retaining synthetic backups and failures."""
from contextlib import closing
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from zipfile import ZipFile

from run import BASE, PATHS, REPO, TAG, git, isolate

SEED = "a560d56baaee5642511d4cb2e7940e621a21553b"
BEFORE = "8db27fbe77167b6f96259a0595474cce7c2ef5d3"
AFTER = "20076d67631382109d2623d21e91d8ee10b71fcc"
REVISIONS = (BEFORE, AFTER, BASE, "a098d3a40133eef3168bdb1df572df69e36b0cbb",
             "da47ecdf5982b5b1be46054fe95ec7ff8305426c")
V2 = "591163184d853d02bffcf1e55ad4fcad0a60e899"
PRE_MONEY = "d790a74e0397bfe48e5ee46ae4f560aedb4bdb6c"
POST_MONEY = "09473d02adb877d060eef3b52a34fd4897181943"
MONEY = (PRE_MONEY, POST_MONEY, *REVISIONS[2:])


def seed(path):
    from src.models.migrations import migrate_database
    from src.models.schema import SCHEMA_VERSION
    from src.services.finance_service import FinanceService
    from src.services.inventory_service import InventoryService
    from src.services.order_service import OrderService
    from src.services.party_service import CustomerService
    from src.services.product_service import ProductService
    from src.services.return_service import ReturnService
    assert SCHEMA_VERSION == 4 and not path.exists()
    migrate_database(path)
    day = "2026-10-01"
    account, = FinanceService(path).initialize_finance(day,[dict(name="模拟现金",opening_balance_cents=100000)])
    product = ProductService(path).create(series="样机")
    customer = CustomerService(path).create(name="客户")
    stock = InventoryService(path)
    batch = stock.receive_batch(product_id=product, purchase_price_cents=1234, quantity=3, date=day,
                                settlement_mode="paid", account_id=account)
    quote = OrderService(path).create_quote(batch_id=batch, customer_id=customer, quote_price_cents=2345,
                                            quote_quantity=2, quote_date=day)
    stock.ship_quote(quote, shipped_date=day)
    ReturnService(path).return_sale(quote,quantity=1,return_date=day,restock=True,reason="模拟退货")


def snapshot(path):
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        return db.execute("PRAGMA user_version").fetchone()[0], list(db.iterdump())


def seed_v2(path):
    from src.models.migrations import migrate_database
    from src.models.schema import SCHEMA_VERSION
    assert SCHEMA_VERSION == 2 and not path.exists()
    migrate_database(path)
    # A fresh schema has NOT NULL. The historical ALTER TABLE route created
    # a nullable column. Model that layout before inserting any business rows.
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute("SELECT 1 FROM customers").fetchall()
        db.execute("ALTER TABLE customers DROP COLUMN balance_cents")
        db.execute("ALTER TABLE customers ADD COLUMN balance_cents INTEGER")


def verify_backup(work, backup, before):
    assert backup and backup.path.resolve().is_relative_to(work)
    assert hashlib.sha256(backup.path.read_bytes()).hexdigest()==backup.sha256
    assert snapshot(backup.path)==before


def check_money(work, revision):
    from src.models.migrations import DatabaseMigrationError, migrate_database
    from src.models.schema import SCHEMA_VERSION
    source = work/"seed.db"
    initial = snapshot(source)
    assert initial[0]==2
    for label, amounts in (("known",[(0.01,1)]), ("zero",[(0,None)]), ("cent",[(0.01,None)]),
                           ("opposite",[(0.01,None),(-0.01,None)]), ("conflict",[(0.01,2)])):
        directory = work/label
        directory.mkdir()
        path = directory/"diaohuo.db"
        with closing(sqlite3.connect(source.as_uri()+"?mode=ro",uri=True)) as src, \
                closing(sqlite3.connect(path)) as db:
            src.backup(db)
            with db:
                db.executemany("INSERT INTO customers(name,balance,balance_cents) VALUES (?,?,?)",
                               [(f"客户{i}",real,cents) for i,(real,cents) in enumerate(amounts)])
        before = snapshot(path)
        try:
            backup = migrate_database(path)
        except DatabaseMigrationError as exc:
            assert snapshot(path)==before
            if label=="conflict" or (revision==PRE_MONEY and label!="known"):
                assert "REAL/整数分金额不一致" in str(exc), str(exc)
                reason = "REAL/cents"
            else:
                assert label=="cent" and "sum:customers.balance_cents: 0 -> 1" in str(exc), str(exc)
                reason = "sum:customers.balance_cents: 0 -> 1"
            backup = exc.backup
            observed = ["rolled back",2,reason]
        else:
            assert label=="known" or (revision!=PRE_MONEY and label in ("zero","opposite"))
            end = snapshot(path)
            assert end[0]==SCHEMA_VERSION
            with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
                values = [r[0] for r in db.execute("SELECT balance_cents FROM customers ORDER BY id")]
                assert values=={"known":[1],"zero":[0],"opposite":[1,-1]}[label]
            assert migrate_database(path) is None and snapshot(path)==end
            observed = ["migrated",SCHEMA_VERSION,values]
        verify_backup(work,backup,before)
        assert snapshot(source)==initial
        with (work/"result.jsonl").open("a",encoding="utf8") as out:
            print(json.dumps([revision,label,observed,"backup verified"]),file=out)


def check(work, revision):
    from src.models.migrations import DatabaseMigrationError, migrate_database
    from src.models.schema import SCHEMA_VERSION
    source = work/"seed.db"
    initial = snapshot(source)
    assert initial[0]==4
    faults = {"clean":None, "batch":"UPDATE batches SET purchase_price_cents=2000",
              "sale":"UPDATE shipment_snapshots SET cost_cents=cost_cents+1",
              "return":"UPDATE sales_returns SET cost_cents=cost_cents+1"}
    for label, fault in faults.items():
        directory = work/label
        directory.mkdir()
        path = directory/"diaohuo.db"
        with closing(sqlite3.connect(source.as_uri()+"?mode=ro",uri=True)) as src, \
                closing(sqlite3.connect(path)) as db:
            src.backup(db)
            if fault:
                with db:
                    assert db.execute(fault).rowcount == 1
        before = snapshot(path)
        assert before[0]==4
        reject = revision != BEFORE and label in ("sale","return")
        try:
            backup = migrate_database(path)
        except DatabaseMigrationError as exc:
            assert reject and ("历史单位成本" if label=="sale" else "原出库快照") in str(exc), str(exc)
            assert exc.rollback_status=="活动迁移事务已回滚" and snapshot(path)==before
            backup = exc.backup
            observed = ["rolled back",4]
        else:
            assert not reject
            end = snapshot(path)
            assert end[0]==SCHEMA_VERSION
            with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
                costs = db.execute("SELECT unit_cost_cents,cost_cents FROM shipment_allocations").fetchall()
                rows = db.execute("SELECT movement_type,unit_cost_cents,total_cost_cents FROM inventory_movements "
                                  "WHERE movement_type IN ('sales_shipment','sales_return') ORDER BY id").fetchall()
                unit = 2000 if label=="batch" and revision==BEFORE else 1234
                total = 2468+(label=="sale")
                assert costs==[(unit,total)] and rows==[("sales_shipment",unit,total),("sales_return",unit,unit)], (costs,rows)
            assert migrate_database(path) is None and snapshot(path)==end
            observed = ["migrated",SCHEMA_VERSION,costs,rows]
        verify_backup(work,backup,before)
        assert snapshot(source)==initial
        with (work/"result.jsonl").open("a",encoding="utf8") as out:
            print(json.dumps([revision,label,observed,"backup verified"]),file=out)


def worker(stage, revision, version):
    assert __debug__ and version in ("v2","v4") and stage in ("seed","target")
    assert revision in (REVISIONS if version=="v4" else MONEY)
    code = Path.cwd()/stage
    sys.path.insert(0,str(code))
    work = isolate()
    from src.models import connection
    assert Path(connection.__file__).resolve().is_relative_to(code)
    if stage=="seed":
        (seed if version=="v4" else seed_v2)(work/"seed.db")
    else:
        (check if version=="v4" else check_money)(work,revision)


def main(version):
    assert __debug__ and git("rev-parse",TAG)==BASE and not git("remote")
    assert git("branch","--show-current")=="experiment/stockmate"
    root = (REPO/"test-output").resolve()
    assert root.parent==REPO
    root.mkdir(exist_ok=True)
    assert version in ("v2","v4")
    for revision in (REVISIONS if version=="v4" else MONEY):
        work = Path(tempfile.mkdtemp(prefix=version+"-",dir=root))
        print(work,revision,flush=True)
        env = dict(os.environ, PYTHONPATH="", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
                   QT_QPA_PLATFORM="offscreen", STOCKMATE_RUN=str(work))
        for key in PATHS:
            (work/key).mkdir()
            env[key] = str(work/key)
        for stage, ref in (("seed",SEED if version=="v4" else V2),("target",revision)):
            code = work/"code"/stage
            data = subprocess.check_output(["git","archive","--format=zip",ref,"src"],cwd=REPO)
            with ZipFile(BytesIO(data)) as bundle:
                for file in bundle.namelist():
                    if file.endswith(".py"):
                        assert (code/file).resolve().is_relative_to(code/"src")
                        bundle.extract(file,code)
            subprocess.run([sys.executable,"-B",str(Path(__file__).resolve()),stage,revision,version],
                           env=env,cwd=work/"code",check=True,timeout=90)
        print((work/"result.jsonl").read_text(encoding="utf8"),flush=True)


if __name__=="__main__":
    if len(sys.argv)==2:
        main(sys.argv[1])
    else:
        worker(*sys.argv[1:])
