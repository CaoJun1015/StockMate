"""Versioned JSON backup import/export using canonical integer-cent fields."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from itertools import count
from pathlib import Path
from tempfile import NamedTemporaryFile

from src.models.finance_repository import (
    clear_import_defaults,
    update_import_finance_settings,
    update_import_ledger_links,
)
from src.models.backup_contract import validate_records, verify_import
from src.models.amount_checks import unique_object, FACT_COLUMNS, validate_facts, verify_imported_facts
from src.models.queries import export_backup_data, BACKUP_TABLES
from src.models.schema import SCHEMA_VERSION
from src.models.repositories import (
    import_group, import_record, require_empty_import_target, update_import_payment_links,
)
from src.utils.tax import valid_tax_rate
from src.version import APP_VERSION


BACKUP_FORMAT = "stockmate-json-2"


def _publish_new_json(temporary: Path, preferred: Path) -> Path:
    """Claim a unique name atomically, including when other exports finish concurrently."""
    for index in count():
        target = preferred if not index else preferred.with_stem(f"{preferred.stem}_{index}")
        try:
            if os.name == "nt":
                temporary.rename(target)  # Windows refuses an existing destination.
            else:
                os.link(temporary, target)
        except FileExistsError:
            continue
        return target


def _write_backup(stream, document):
    """Frame the envelope once, encode whole rows without duplicating a large document."""
    encode = json.JSONEncoder(ensure_ascii=False, allow_nan=False).encode
    stream.write("{")
    for index, (key, value) in enumerate(document.items()):
        if index:
            stream.write(",")
        stream.write("\n  " + encode(key) + ": ")
        if key != "data":
            json.dump(value, stream, ensure_ascii=False, allow_nan=False)
            continue
        stream.write("{")
        for number, (table, rows) in enumerate(value.items()):
            if number:
                stream.write(",")
            stream.write("\n    " + encode(table) + ": [")
            for position, record in enumerate(rows):
                if position:
                    stream.write(",")
                stream.write("\n      " + encode(record))
            stream.write("\n    ]")
        stream.write("\n  }")
    stream.write("\n}")


def export_all_to_json(output_path=None, db_path=None):
    """Keep every automatic export. An explicit output path retains replace semantics."""
    automatic = not output_path
    now = datetime.now()
    if automatic:
        desktop = Path(os.path.expanduser("~")) / "Desktop"
        timestamp = now.strftime("%Y%m%d_%H%M%S")
        output_path = desktop / f"调货助手备份_{timestamp}.json"
    output_path = Path(output_path)
    document = {
        # Readers that only know yuan accept any file containing "version" and "data".
        # A distinct envelope makes those readers reject cent-only files before writing.
        "backup_format": BACKUP_FORMAT,
        "app_version": f"v{APP_VERSION}",
        "schema_version": SCHEMA_VERSION,
        "export_time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "money_unit": "cents",
        "data": export_backup_data(db_path),
    }
    validate_records(document["data"])
    stream = NamedTemporaryFile(mode="w", encoding="utf-8", dir=output_path.parent,
                                prefix=".stockmate-", suffix=".tmp", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            _write_backup(stream, document)
        if automatic:
            output_path = _publish_new_json(temporary, output_path)
        else:
            os.replace(temporary, output_path)
    finally:
        temporary.unlink(missing_ok=True)
    return str(output_path)


_LEGACY_YUAN = {
    "quotes": ("quote_price", "received_amount"),
    "batches": ("purchase_price",),
    "customers": ("balance",),
    "suppliers": ("balance",),
    "payments": ("amount",),
}


def _normalize_values(table, row, version):
    for key in _LEGACY_YUAN.get(table, ()):
        field = key + "_cents"
        value = row.get(field)
        # Only schema 0–2 stored yuan. Never let a missing value become an explicit zero.
        if key in row and row[key] is not None:
            raw = row[key]
            try:
                if type(raw) not in (int, Decimal, str):
                    raise ValueError
                amount = Decimal(raw)
                if not amount.is_finite() or amount.copy_abs() > 10**17:
                    raise ValueError
                cents = int(amount * 100)
                if Decimal(cents).scaleb(-2) != amount:
                    raise ValueError
            except (InvalidOperation, ValueError, TypeError, OverflowError):
                raise ValueError(f"{table}#{row['id']} 的 {key} 无法精确换算为整数分") from None
            if value is None and version < 3:
                row[field] = cents
            elif value != cents:
                raise ValueError(f"{table}#{row['id']} 的 {field} 与 {key} 冲突")
    if table in FACT_COLUMNS:
        validate_facts(table, row)
    for key in ("tax_rate", "default_tax_rate"):
        rate = row.get(key)
        if isinstance(rate, Decimal) and 0 <= rate <= 1 and (not rate or float(rate)):
            row[key] = float(rate)
        if not valid_tax_rate(row.get(key)):
            raise ValueError(f"{table}#{row['id']} 的 {key} 须为 0 到 1 之间的税率")


def _remap(value, mapping):
    if value is None:
        return None
    if value not in mapping:
        raise ValueError(f"关联记录缺失：#{value}")
    return mapping[value]


def read_json_backup(json_path):
    with Path(json_path).open("r", encoding="utf-8") as stream:
        document = json.load(stream, parse_float=Decimal, object_pairs_hook=unique_object)
    if not isinstance(document, dict) or not isinstance(document.get("data"), dict):
        raise ValueError("无效的备份文件格式")
    modern = "backup_format" in document
    if modern:
        if (document["backup_format"] != BACKUP_FORMAT or "version" in document
                or not document.get("app_version") or "schema_version" not in document):
            raise ValueError("备份格式标识无效或版本不支持")
        if (set(document) != {"backup_format", "app_version", "export_time", "schema_version", "money_unit", "data"}
                or not isinstance(document["app_version"], str)
                or not re.fullmatch(r"v?\d+\.\d+\.\d+", document["app_version"])
                or not isinstance(document["export_time"], str)):
            raise ValueError("新版备份元信息无效")
        datetime.strptime(document["export_time"], "%Y-%m-%d %H:%M:%S")
    elif not document.get("version") or "app_version" in document:
        raise ValueError("备份缺少版本标识")
    version = document.get("schema_version", 0)
    if type(version) is not int or version < 0 or version > SCHEMA_VERSION:
        raise ValueError("备份版本高于程序支持的版本或版本格式无效")
    if modern and (version < 9 or tuple(map(int, document["app_version"].lstrip("v").split("."))) < (1,19,2)):
        raise ValueError("JSON 2 文件头与 schema 版本不匹配")
    if not modern:
        tag = document["version"]
        if not isinstance(tag, str) or not re.fullmatch(r"v?\d+\.\d+(?:\.\d+)?", tag):
            raise ValueError("旧版备份标识无效")
        app = tuple(map(int, tag.lstrip("v").split(".")))
        if (version > 9 or app >= (1, 19, 2)
                or (app >= (1, 18, 1) and version != 9)
                or (app >= (1, 17, 1) and version < 7)):
            raise ValueError("旧版备份标识与程序版本不匹配")
    if version >= 3 and document.get("money_unit") != "cents":
        raise ValueError("此版本备份必须明确使用整数分（money_unit=cents）")
    required = {"products", "suppliers", "customers", "batches", "quotes", "payments"}
    tables = document["data"].keys()
    if (tables - set(BACKUP_TABLES) or (version < 9 and "sn_attribution_reviews" in tables)
            or (version < 8 and "business_requests" in tables)):
        raise ValueError("备份含未知数据表或与声明的版本不符")
    missing = required - tables
    if missing:
        raise ValueError("备份缺少必要数据表：" + "、".join(sorted(missing)))
    for table, rows in document["data"].items():
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError(f"{table} 必须是记录列表")
        ids = [row.get("id") for row in rows]
        if any(type(value) is not int or value <= 0 for value in ids) or len(set(ids)) != len(ids):
            raise ValueError(f"{table} 包含无效或重复记录 ID")
    if version >= 4:
        validate_records(document["data"], version)
    for table, rows in document["data"].items():
        for row in rows:
            _normalize_values(table, row, version)
    if version >= 4 and (len(document["data"]["finance_settings"]) != 1
                         or document["data"]["finance_settings"][0].get("id") != 1):
        raise ValueError("备份缺少有效财务设置")
    return document


def populate_json_database(conn, document):
    """Populate an empty database; transaction and validation belong to the service."""
    require_empty_import_target(conn)
    payload = document["data"]
    version = document.get("schema_version", 0)
    full = version >= 4
    if full:
        validate_records(payload, version)
        original = {name: [dict(row) for row in rows] for name, rows in payload.items()}
    tables = ("products", "suppliers", "customers", "batches", "quotes", "payments")
    stats = {table: 0 for table in tables}
    map_tables = (
        *tables, "ledger_accounts", "finance_categories", "ledger_entries",
        "shipment_snapshots", "shipment_allocations", "sales_returns", "purchase_returns",
        "payment_refund_allocations",
    )
    maps: dict[str, dict[int, int]] = {table: {} for table in map_tables}

    clear_import_defaults(conn, accounts="ledger_accounts" in payload,
                          categories="finance_categories" in payload)
    for account in payload.get("ledger_accounts", []):
        new_id = import_record(conn, "ledger_accounts", dict(account))
        maps["ledger_accounts"][account["id"]] = new_id
    for category in payload.get("finance_categories", []):
        new_id = import_record(conn, "finance_categories", dict(category))
        maps["finance_categories"][category["id"]] = new_id

    for product in payload.get("products", []):
        new_id = import_record(conn, "products", dict(product))
        maps["products"][product["id"]] = new_id
        stats["products"] += 1

    for supplier in payload.get("suppliers", []):
        row = dict(supplier)
        new_id = import_record(conn, "suppliers", row)
        maps["suppliers"][supplier["id"]] = new_id
        stats["suppliers"] += 1

    for customer in payload.get("customers", []):
        row = dict(customer)
        new_id = import_record(conn, "customers", row)
        maps["customers"][customer["id"]] = new_id
        stats["customers"] += 1

    for batch in payload.get("batches", []):
        row = dict(batch)
        row["product_id"] = _remap(row.get("product_id"), maps["products"])
        row["supplier_id"] = _remap(row.get("supplier_id"), maps["suppliers"])
        if row["product_id"] is None:
            raise ValueError(f"批次#{batch.get('id')} 缺少对应机型")
        new_id = import_record(conn, "batches", row)
        maps["batches"][batch["id"]] = new_id
        stats["batches"] += 1

    for quote in payload.get("quotes", []):
        row = dict(quote)
        row["batch_id"] = _remap(row.get("batch_id"), maps["batches"])
        row["customer_id"] = _remap(row.get("customer_id"), maps["customers"])
        if row["batch_id"] is None:
            raise ValueError(f"报价#{quote.get('id')} 缺少对应批次")
        new_id = import_record(conn, "quotes", row)
        maps["quotes"][quote["id"]] = new_id
        stats["quotes"] += 1

    pending_links: list[tuple[int, int | None, int | None]] = []
    for payment in payload.get("payments", []):
        row = dict(payment)
        old_reversal = row.pop("reversal_of_id", None)
        old_supersedes = row.pop("supersedes_id", None)
        row["quote_id"] = _remap(row.get("quote_id"), maps["quotes"])
        row["customer_id"] = _remap(row.get("customer_id"), maps["customers"])
        row["supplier_id"] = _remap(row.get("supplier_id"), maps["suppliers"])
        row["account_id"] = _remap(
            row.get("account_id"), maps["ledger_accounts"]
        )
        new_id = import_record(conn, "payments", row)
        maps["payments"][payment["id"]] = new_id
        pending_links.append((new_id, old_reversal, old_supersedes))
        stats["payments"] += 1

    for payment_id, old_reversal, old_supersedes in pending_links:
        update_import_payment_links(
            conn,
            payment_id,
            reversal_of_id=_remap(old_reversal, maps["payments"]),
            supersedes_id=_remap(old_supersedes, maps["payments"]),
        )

    for allocation in payload.get("payment_allocations", []):
        row = dict(allocation)
        row["payment_id"] = _remap(row.get("payment_id"), maps["payments"])
        row["quote_id"] = _remap(row.get("quote_id"), maps["quotes"])
        if row["payment_id"] is None or row["quote_id"] is None:
            raise ValueError(f"付款分配#{allocation.get('id')} 关联记录缺失")
        import_record(conn, "payment_allocations", row)

    pending_entry_links: list[tuple[int, int | None, int | None]] = []
    for entry in payload.get("ledger_entries", []):
        row = dict(entry)
        old_reversal = row.pop("reversal_of_id", None)
        old_supersedes = row.pop("supersedes_id", None)
        new_id = import_record(conn, "ledger_entries", row)
        maps["ledger_entries"][entry["id"]] = new_id
        pending_entry_links.append((new_id, old_reversal, old_supersedes))
    for entry_id, old_reversal, old_supersedes in pending_entry_links:
        update_import_ledger_links(
            conn,
            entry_id,
            reversal_of_id=_remap(
                old_reversal,
                maps["ledger_entries"],
            ),
            supersedes_id=_remap(
                old_supersedes,
                maps["ledger_entries"],
            ),
        )

    with import_group(conn, "ledger_lines", full=full) as append:
        for line in payload.get("ledger_lines", []):
            row = dict(line)
            row["entry_id"] = _remap(
                row.get("entry_id"), maps["ledger_entries"]
            )
            row["account_id"] = _remap(
                row.get("account_id"), maps["ledger_accounts"]
            )
            row["customer_id"] = _remap(
                row.get("customer_id"), maps["customers"]
            )
            row["supplier_id"] = _remap(
                row.get("supplier_id"), maps["suppliers"]
            )
            row["quote_id"] = _remap(row.get("quote_id"), maps["quotes"])
            row["batch_id"] = _remap(row.get("batch_id"), maps["batches"])
            row["category_id"] = _remap(
                row.get("category_id"), maps["finance_categories"]
            )
            append(row)

    for snapshot in payload.get("shipment_snapshots", []):
        row = dict(snapshot)
        row["quote_id"] = _remap(row.get("quote_id"), maps["quotes"])
        row["ledger_entry_id"] = _remap(
            row.get("ledger_entry_id"), maps["ledger_entries"]
        )
        new_id = import_record(conn, "shipment_snapshots", row)
        maps["shipment_snapshots"][snapshot["id"]] = new_id

    for allocation in payload.get("shipment_allocations", []):
        row = dict(allocation)
        row["shipment_snapshot_id"] = _remap(
            row.get("shipment_snapshot_id"), maps["shipment_snapshots"]
        )
        row["batch_id"] = _remap(row.get("batch_id"), maps["batches"])
        new_id = import_record(conn, "shipment_allocations", row)
        maps["shipment_allocations"][allocation["id"]] = new_id

    for allocation in payload.get("supplier_payment_allocations", []):
        row = dict(allocation)
        row["payment_id"] = _remap(
            row.get("payment_id"), maps["payments"]
        )
        row["batch_id"] = _remap(row.get("batch_id"), maps["batches"])
        import_record(conn, "supplier_payment_allocations", row)

    for record in payload.get("sales_returns", []):
        row = dict(record)
        row["quote_id"] = _remap(row.get("quote_id"), maps["quotes"])
        row["account_id"] = _remap(
            row.get("account_id"), maps["ledger_accounts"]
        )
        row["ledger_entry_id"] = _remap(
            row.get("ledger_entry_id"), maps["ledger_entries"]
        )
        new_id = import_record(conn, "sales_returns", row)
        maps["sales_returns"][record["id"]] = new_id

    for record in payload.get("purchase_returns", []):
        row = dict(record)
        row["batch_id"] = _remap(row.get("batch_id"), maps["batches"])
        row["supplier_id"] = _remap(
            row.get("supplier_id"), maps["suppliers"]
        )
        row["account_id"] = _remap(
            row.get("account_id"), maps["ledger_accounts"]
        )
        row["ledger_entry_id"] = _remap(
            row.get("ledger_entry_id"), maps["ledger_entries"]
        )
        new_id = import_record(conn, "purchase_returns", row)
        maps["purchase_returns"][record["id"]] = new_id

    for allocation in payload.get("payment_refund_allocations", []):
        row = dict(allocation)
        row["payment_id"] = _remap(row.get("payment_id"), maps["payments"])
        row["sales_return_id"] = _remap(
            row.get("sales_return_id"), maps["sales_returns"]
        )
        row["purchase_return_id"] = _remap(
            row.get("purchase_return_id"), maps["purchase_returns"]
        )
        import_record(conn, "payment_refund_allocations", row)

    for allocation in payload.get("sales_return_allocations", []):
        row = dict(allocation)
        row["sales_return_id"] = _remap(row.get("sales_return_id"), maps["sales_returns"])
        row["shipment_allocation_id"] = _remap(
            row.get("shipment_allocation_id"), maps["shipment_allocations"]
        )
        import_record(conn, "sales_return_allocations", row)

    with import_group(conn, "inventory_movements", full=full) as append:
        for movement in payload.get("inventory_movements", []):
            row = dict(movement)
            row["product_id"] = _remap(row.get("product_id"), maps["products"])
            row["batch_id"] = _remap(row.get("batch_id"), maps["batches"])
            row["shipment_allocation_id"] = _remap(
                row.get("shipment_allocation_id"), maps["shipment_allocations"]
            )
            row["ledger_entry_id"] = _remap(
                row.get("ledger_entry_id"), maps["ledger_entries"]
            )
            source_table = {
                "batch": "batches",
                "quote": "quotes",
                "sales_return": "sales_returns",
                "purchase_return": "purchase_returns",
            }.get(row.get("source_type"), row.get("source_type"))
            source_map = maps.get(source_table)
            if source_map is not None and row.get("source_id") is not None:
                try:
                    old_source_id = int(row["source_id"])
                except (TypeError, ValueError):
                    old_source_id = None
                if old_source_id is not None:
                    mapped_source = _remap(old_source_id, source_map)
                    row["source_id"] = (
                        str(mapped_source) if mapped_source is not None else None
                    )
            # Full restore preserves IDs and event keys; repeated restores do not invent events.
            append(row)

    settings = payload.get("finance_settings", [])
    if settings:
        setting = settings[0]
        update_import_finance_settings(
            conn,
            enabled_at=setting.get("enabled_at"),
            initialized_at=setting.get("initialized_at"),
            created_at=setting.get("created_at"),
        )

    # Full imports preserve explicit IDs, including the input's business references.
    with import_group(conn, "business_requests", full=full) as append:
        for record in payload.get("business_requests", []):
            append(record)

    with import_group(conn, "audit_events", full=full) as append:
        for event in payload.get("audit_events", []):
            row = dict(event)
            entity_map = maps.get(row.get("entity_type"))
            if entity_map is not None:
                row["entity_id"] = _remap(row.get("entity_id"), entity_map)
            if row.get("entity_type") == "sales_returns" and row.get("after_json"):
                # Validate references without reserializing historical audit text.
                detail = json.loads(row["after_json"], object_pairs_hook=unique_object)
                for item in detail.get("allocations", []):
                    _remap(item.get("shipment_allocation_id"), maps["shipment_allocations"])
                    _remap(item.get("batch_id"), maps["batches"])
            append(row)

    for review in payload.get("sn_attribution_reviews", []):
        row = dict(review)
        row["product_id"] = _remap(row.get("product_id"), maps["products"])
        row["shipment_allocation_id"] = _remap(
            row.get("shipment_allocation_id"), maps["shipment_allocations"]
        )
        import_record(conn, "sn_attribution_reviews", row)

    for table in ("operation_logs", "price_snapshots", "price_snapshot_items"):
        with import_group(conn, table, full=full) as append:
            for record in payload.get(table, []):
                append(dict(record))
    if full:
        verify_import(conn, original)
    else:
        verify_imported_facts(conn, payload)
    return stats


def import_from_json(json_path, db_path=None):
    """Compatibility API for explicit, empty staging databases only."""
    from src.services.database_service import import_json_into_empty_database
    try:
        stats = import_json_into_empty_database(json_path, db_path)
        return True, "导入成功", stats
    except Exception as exc:
        return False, f"导入失败: {exc}", {}


def validate_json_file(json_path):
    try:
        document = read_json_backup(json_path)
        payload = document["data"]
        stats = {
            table: len(payload.get(table, []))
            for table in ("products", "suppliers", "batches", "customers", "quotes", "payments")
        }
        return True, "有效的备份文件", stats
    except FileNotFoundError:
        return False, "文件不存在", {}
    except json.JSONDecodeError:
        return False, "文件格式错误", {}
    except Exception as exc:
        return False, f"验证失败: {exc}", {}
