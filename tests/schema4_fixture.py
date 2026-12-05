import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile


def create_schema4_fixture(destination):
    destination = Path(destination).resolve()
    if destination.exists():
        raise FileExistsError(destination)
    with tempfile.TemporaryDirectory() as directory:
        old = Path(directory)
        archive = subprocess.check_output(["git", "archive", "--format=zip", "a560d56", "src"])
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            bundle.extractall(old)
        seed = """
from src.models.connection import get_database_path
from src.models.migrations import migrate_database
from src.models.schema import SCHEMA_VERSION
from src.services.finance_service import FinanceService
from src.services.inventory_service import InventoryService
from src.services.product_service import ProductService
from src.services.party_service import CustomerService
from src.services.order_service import OrderService
from src.services.return_service import ReturnService

assert SCHEMA_VERSION == 4
migrate_database(get_database_path())
day = "2026-10-01"
account, = FinanceService().initialize_finance(day, [dict(name="模拟现金", opening_balance_cents=100000)])
product = ProductService().create(series="模拟机型")
customer = CustomerService().create(name="模拟客户")
stock = InventoryService()
batch = stock.receive_batch(product_id=product, purchase_price_cents=1234, quantity=3,
                            date=day, settlement_mode="paid", account_id=account)
quote = OrderService().create_quote(batch_id=batch, customer_id=customer, quote_price_cents=2345,
                                    quote_quantity=2, quote_date=day)
stock.ship_quote(quote, shipped_date=day)
ReturnService().return_sale(quote, quantity=1, return_date=day, restock=True, reason="模拟退货")
"""
        env = dict(os.environ, PYTHONPATH=str(old), DIAOHUO_DATA_DIR=str(destination.parent))
        if destination.name != "diaohuo.db":
            raise ValueError("The historical services create diaohuo.db")
        subprocess.run([sys.executable, "-B", "-c", seed], cwd=old, env=env, check=True, timeout=30)


if __name__ == "__main__":
    create_schema4_fixture(sys.argv[1])
