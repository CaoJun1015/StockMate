"""F15: same property on both sides of b5f054d, using the APIs available in schema 7."""
from datetime import date, timedelta
from src.models.migrations import migrate_database
from src.models.queries import list_stale_quotes
from src.services.finance_service import FinanceService
from src.services.inventory_service import InventoryService
from src.services.order_service import OrderService
from src.services.party_service import CustomerService
from src.services.product_service import ProductService


def run(work):
    db = work/"age.db"
    migrate_database(db)
    day = "2026-10-01"
    cash, = FinanceService(db).initialize_finance(day, [dict(name="现金", opening_balance_cents=1000)])
    product = ProductService(db).create(series="样机")
    customer = CustomerService(db).create(name="合成客户")
    stock = InventoryService(db)
    batch = stock.receive_batch(product_id=product, purchase_price_cents=1, quantity=1,
                                date=day, settlement_mode="paid", account_id=cash)
    q = OrderService(db).create_quote(batch_id=batch, customer_id=customer, quote_price_cents=2,
                                      quote_quantity=1, quote_date=day)
    shipped = date(2026,10,20)
    stock.ship_quote(q, shipped_date=shipped.isoformat())
    for threshold in (1,3,7,14):
        for days in (0,threshold-1,threshold,threshold+1,30):
            today = shipped + timedelta(days=days)
            rows = list_stale_quotes("已出库", (today-timedelta(days=threshold)).isoformat(),
                                     today.isoformat(), db)
            actual = [(r["id"], r["days_ago"]) for r in rows]
            expected = [(q,days)] if days > threshold else []
            if actual != expected:
                raise AssertionError(("age must use shipment date", threshold, days, actual, expected))
