"""Read-only identity and history queries for the data center."""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import sqlite3

from src.models.connection import connect
from src.models.schema import SCHEMA_VERSION


@dataclass(frozen=True)
class DatabaseOverview:
    path: Path
    checked: str
    version: int | None = None
    size: int | None = None
    products: int | None = None
    batches: int | None = None
    customers: int | None = None
    suppliers: int | None = None
    quotes: int | None = None
    payments: int | None = None
    latest: str | None = None
    recent: tuple = ()
    error: str = ""


def read_overview(path) -> DatabaseOverview:
    """One read transaction. Never bootstrap, upgrade or guess missing values."""
    path = Path(path)
    values = dict(path=path, checked=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    try:
        values["size"] = path.stat().st_size
        with closing(connect(path, read_only=True)) as conn:
            conn.execute("BEGIN")
            version = values["version"] = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                return DatabaseOverview(**values, error="版本过高，请使用新版程序")
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            missing = []
            for name in ("products", "batches", "customers", "suppliers", "quotes", "payments"):
                if name in tables:
                    values[name] = conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                else:
                    missing.append(name)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(ledger_entries)")}
            if "ledger_entries" in tables and {"id", "entry_date", "event_type", "created_at"} <= columns:
                latest, count = conn.execute("SELECT MAX(entry_date), COUNT(*) FROM ledger_entries").fetchone()
                values["latest"] = latest if count else "暂无账本凭证"
                values["recent"] = tuple(tuple(row) for row in conn.execute(
                    "SELECT id,entry_date,event_type,datetime(created_at,'localtime') "
                    "FROM ledger_entries ORDER BY created_at DESC,id DESC LIMIT 5"))
            else:
                missing.append("凭证字段")
            if missing:
                values["error"] = "缺少表或字段：" + "、".join(missing)
    except FileNotFoundError:
        values["error"] = "文件不存在"
    except PermissionError:
        values["error"] = "无权读取文件"
    except (sqlite3.Error, OSError, UnicodeError) as exc:
        values["error"] = f"无法读取摘要：{exc}"
    return DatabaseOverview(**values)


def supplier_names(path, ids):
    with closing(connect(path, read_only=True)) as conn:
        return {row[0]: row[1] for row in conn.execute("SELECT id,name FROM suppliers") if row[0] in ids}
