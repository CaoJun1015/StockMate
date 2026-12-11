"""Write/read helpers for the immutable inventory subledger."""

from __future__ import annotations

import sqlite3
from typing import Any


def normalize_sn_list(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        raw = value.replace("\r", "\n").replace(",", "\n").replace(" ", "\n")
        values = raw.splitlines()
    else:
        values = value
    return [str(item).strip() for item in values if str(item).strip()]


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def serialize_sn_list(value: str | list[str] | tuple[str, ...] | None) -> str:
    return ",".join(normalize_sn_list(value))


def insert_inventory_movement(
    conn: sqlite3.Connection,
    *,
    movement_date: str,
    movement_type: str,
    product_id: int,
    batch_id: int,
    quantity_delta: int,
    unit_cost_cents: int,
    source_type: str,
    source_id: int | str | None,
    idempotency_key: str,
    shipment_allocation_id: int | None = None,
    ledger_entry_id: int | None = None,
    sn_list: str | list[str] | None = None,
) -> int:
    if quantity_delta == 0:
        raise ValueError("inventory movement quantity cannot be zero")
    cursor = conn.execute(
        """
        INSERT INTO inventory_movements(
            movement_date,movement_type,product_id,batch_id,quantity_delta,
            unit_cost_cents,total_cost_cents,source_type,source_id,
            shipment_allocation_id,ledger_entry_id,sn_list,idempotency_key
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            movement_date, movement_type, product_id, batch_id, quantity_delta,
            unit_cost_cents, abs(quantity_delta) * unit_cost_cents, source_type,
            str(source_id) if source_id is not None else None,
            shipment_allocation_id, ledger_entry_id, serialize_sn_list(sn_list),
            idempotency_key,
        ),
    )
    return int(cursor.lastrowid)


def insert_shipment_allocation(
    conn: sqlite3.Connection,
    *,
    shipment_snapshot_id: int,
    batch_id: int,
    quantity: int,
    unit_cost_cents: int,
    sn_list: str | list[str] | None = None,
) -> int:
    cursor = conn.execute(
        """
        INSERT INTO shipment_allocations(
            shipment_snapshot_id,batch_id,quantity,unit_cost_cents,cost_cents,sn_list
        ) VALUES (?,?,?,?,?,?)
        """,
        (shipment_snapshot_id, batch_id, quantity, unit_cost_cents,
         quantity * unit_cost_cents, serialize_sn_list(sn_list)),
    )
    return int(cursor.lastrowid)


def inventory_balance(conn: sqlite3.Connection, batch_id: int) -> int:
    return int(conn.execute(
        "SELECT COALESCE(SUM(quantity_delta),0) FROM inventory_movements WHERE batch_id=?",
        (batch_id,),
    ).fetchone()[0])


def apply_inventory_delta(
    conn: sqlite3.Connection, *, batch_id: int, quantity_delta: int
) -> bool:
    row = conn.execute(
        "SELECT remaining FROM batches WHERE id=? AND deleted_at IS NULL", (batch_id,)
    ).fetchone()
    if row is None:
        return False
    movement_remaining = inventory_balance(conn, batch_id)
    if int(row["remaining"]) != movement_remaining:
        return False
    if quantity_delta < 0:
        if movement_remaining < -quantity_delta:
            return False
        cursor = conn.execute(
            "UPDATE batches SET remaining=remaining+? "
            "WHERE id=? AND deleted_at IS NULL AND remaining>=?",
            (quantity_delta, batch_id, -quantity_delta),
        )
    else:
        cursor = conn.execute(
            "UPDATE batches SET remaining=remaining+? WHERE id=? AND deleted_at IS NULL",
            (quantity_delta, batch_id),
        )
    return cursor.rowcount == 1


def list_shipment_allocations(
    conn: sqlite3.Connection, *, quote_id: int | None = None,
    snapshot_id: int | None = None
) -> list[dict[str, Any]]:
    if snapshot_id is not None:
        where, value = "sa.shipment_snapshot_id=?", snapshot_id
    elif quote_id is not None:
        where, value = "ss.quote_id=?", quote_id
    else:
        raise ValueError("quote_id or snapshot_id is required")
    allocations = [dict(row) for row in conn.execute(
        f"""
        SELECT sa.*,ss.quote_id,b.product_id,b.date AS batch_date,
               b.remaining,b.quantity AS batch_quantity,
               COALESCE((SELECT SUM(ra.quantity)
                         FROM sales_return_allocations ra
                         WHERE ra.shipment_allocation_id=sa.id),0) AS returned_quantity
               ,COALESCE((SELECT group_concat(ra.sn_list, ',')
                          FROM sales_return_allocations ra
                          WHERE ra.shipment_allocation_id=sa.id), '') AS returned_sn_list,
               COALESCE((SELECT group_concat(review.sn, ',') FROM sn_attribution_reviews review
                         WHERE review.shipment_allocation_id=sa.id AND review.product_id=b.product_id
                           AND review.attribution_kind='resale_chain' AND review.releases_occupation=1), '')
                   AS resold_sn_list
        FROM shipment_allocations sa
        JOIN shipment_snapshots ss ON ss.id=sa.shipment_snapshot_id
        JOIN batches b ON b.id=sa.batch_id
        WHERE {where} ORDER BY sa.id
        """, (value,)
    ).fetchall()]
    for allocation in allocations:
        original_sns = set(normalize_sn_list(allocation["sn_list"]))
        returned_sns = set(normalize_sn_list(allocation["returned_sn_list"]))
        resold_sns = original_sns.intersection(normalize_sn_list(allocation["resold_sn_list"]))
        allocation["resold_sn_list"] = serialize_sn_list(sorted(resold_sns))
        allocation["returnable_quantity"] = max(
            allocation["quantity"] - allocation["returned_quantity"] - len(resold_sns - returned_sns), 0
        )
    return allocations


def returned_quantity_for_allocation(
    conn: sqlite3.Connection, shipment_allocation_id: int
) -> int:
    return int(conn.execute(
        "SELECT COALESCE(SUM(quantity),0) FROM sales_return_allocations "
        "WHERE shipment_allocation_id=?", (shipment_allocation_id,),
    ).fetchone()[0])


def allocated_return_quantity_for_quote(conn, quote_id: int) -> int:
    return int(conn.execute(
        "SELECT COALESCE(SUM(ra.quantity),0) FROM sales_return_allocations ra "
        "JOIN sales_returns sr ON sr.id=ra.sales_return_id WHERE sr.quote_id=?",
        (quote_id,),
    ).fetchone()[0])


def returned_sns_for_allocation(
    conn: sqlite3.Connection, shipment_allocation_id: int
) -> set[str]:
    return {sn for row in conn.execute(
        "SELECT sn_list FROM sales_return_allocations WHERE shipment_allocation_id=?",
        (shipment_allocation_id,),
    ) for sn in normalize_sn_list(row[0])}


def insert_sales_return_allocation(conn, return_id, allocation_id, quantity,
                                   restock_quantity, sn_list):
    conn.execute(
        "INSERT INTO sales_return_allocations "
        "(sales_return_id,shipment_allocation_id,quantity,restock_quantity,sn_list) "
        "VALUES (?,?,?,?,?)",
        (return_id, allocation_id, quantity, restock_quantity, sn_list),
    )


def _active_shipped_sn_counts(conn) -> dict[str, int]:
    # A return releases only its original shipment. A later sale of that SN
    # is a separate allocation and must remain occupied.
    returned_by_allocation: dict[int, set[str]] = {}
    for row in conn.execute(
        "SELECT shipment_allocation_id,restock_quantity,sn_list FROM sales_return_allocations "
        "WHERE restock_quantity>0"
    ):
        returned_sns = normalize_sn_list(row["sn_list"])
        if len(returned_sns) == row["restock_quantity"]:
            returned_by_allocation.setdefault(row["shipment_allocation_id"], set()).update(
                returned_sns
            )
    counts: dict[str, int] = {}
    for row in conn.execute("SELECT id,sn_list FROM shipment_allocations"):
        returned = returned_by_allocation.get(row["id"], set())
        for sn in normalize_sn_list(row["sn_list"]):
            if sn not in returned:
                counts[sn] = counts.get(sn, 0) + 1
    return counts


def _reviewed_sn_allocations(conn) -> set[tuple[str, int, int]]:
    """Allocation-level attributions confirmed by a structured review row."""
    if not _table_exists(conn, "sn_attribution_reviews"):
        return set()
    return {
        (row["sn"].strip(), int(row["product_id"]), int(row["shipment_allocation_id"]))
        for row in conn.execute(
            "SELECT sn, product_id, shipment_allocation_id FROM sn_attribution_reviews "
            "WHERE shipment_allocation_id IS NOT NULL"
        )
    }


def _released_sn_allocations(conn) -> set[tuple[str, int, int]]:
    """Allocations whose occupation is released by a confirmed review row."""
    if not _table_exists(conn, "sn_attribution_reviews"):
        return set()
    return {
        (row["sn"].strip(), int(row["product_id"]), int(row["shipment_allocation_id"]))
        for row in conn.execute(
            "SELECT sn, product_id, shipment_allocation_id FROM sn_attribution_reviews "
            "WHERE shipment_allocation_id IS NOT NULL AND releases_occupation=1"
        )
    }


def _active_shipped_sn_product_counts(conn) -> dict[tuple[str, int], int]:
    """Count an SN's active outbound occupation per product_id.

    A return releases only its original shipment; a later sale of the same SN
    is a separate allocation and stays occupied.  The occupation key is
    (normalized_sn, product_id), so the same SN sold on two different product
    models (a confirmed cross-model reuse) is not reported as a duplicate.
    """
    returned_by_allocation: dict[int, set[str]] = {}
    for row in conn.execute(
        "SELECT shipment_allocation_id,restock_quantity,sn_list FROM sales_return_allocations "
        "WHERE restock_quantity>0"
    ):
        returned_sns = normalize_sn_list(row["sn_list"])
        if len(returned_sns) == row["restock_quantity"]:
            returned_by_allocation.setdefault(row["shipment_allocation_id"], set()).update(
                returned_sns
            )
    released = _released_sn_allocations(conn)
    counts: dict[tuple[str, int], int] = {}
    for row in conn.execute(
        """
        SELECT sa.id, sa.sn_list, b.product_id
        FROM shipment_allocations sa
        JOIN batches b ON b.id=sa.batch_id
        """
    ):
        returned = returned_by_allocation.get(row["id"], set())
        for sn in normalize_sn_list(row["sn_list"]):
            if sn in returned:
                continue
            if (sn, int(row["product_id"]), int(row["id"])) in released:
                continue
            key = (sn, int(row["product_id"]))
            counts[key] = counts.get(key, 0) + 1
    return counts


def shipped_sn_keys(conn: sqlite3.Connection) -> set[tuple[str, int]]:
    """Active outbound (SN, product_id) occupation keys for shipment checks."""
    return set(_active_shipped_sn_product_counts(conn))


def shipped_sns(conn: sqlite3.Connection) -> set[str]:
    """Active outbound SNs for legacy callers; kept for backward compatibility.

    New shipment checks should use :func:`shipped_sn_keys`, which respects the
    (product_id, SN) occupation dimension and does not flag confirmed
    cross-model reuse.
    """
    return set(_active_shipped_sn_counts(conn))


def duplicate_active_shipped_sns(conn: sqlite3.Connection) -> list[str]:
    """Same-model duplicated SNs that are NOT already covered by a review row.

    A confirmed historical split (review row, releases_occupation=0) keeps the
    occupation for return traceability but no longer counts as an unresolved
    duplicate; any future un-reviewed same-model re-sale is still reported.
    """
    reviewed = _reviewed_sn_allocations(conn)
    # Build per-(sn, product) the set of allocation ids still occupying it.
    returned_by_allocation: dict[int, set[str]] = {}
    for row in conn.execute(
        "SELECT shipment_allocation_id,restock_quantity,sn_list FROM sales_return_allocations "
        "WHERE restock_quantity>0"
    ):
        returned_sns = normalize_sn_list(row["sn_list"])
        if len(returned_sns) == row["restock_quantity"]:
            returned_by_allocation.setdefault(row["shipment_allocation_id"], set()).update(
                returned_sns
            )
    released = _released_sn_allocations(conn)
    allocations_by_key: dict[tuple[str, int], list[int]] = {}
    for row in conn.execute(
        """
        SELECT sa.id, sa.sn_list, b.product_id
        FROM shipment_allocations sa
        JOIN batches b ON b.id=sa.batch_id
        """
    ):
        returned = returned_by_allocation.get(row["id"], set())
        for sn in normalize_sn_list(row["sn_list"]):
            if sn in returned:
                continue
            if (sn, int(row["product_id"]), int(row["id"])) in released:
                continue
            key = (sn, int(row["product_id"]))
            allocations_by_key.setdefault(key, []).append(int(row["id"]))
    unresolved: list[str] = []
    for (sn, _product_id), allocation_ids in allocations_by_key.items():
        if len(allocation_ids) <= 1:
            continue
        # Report only if at least one occupying allocation lacks a review row.
        if any(
            (sn, _product_id, allocation_id) not in reviewed
            for allocation_id in allocation_ids
        ):
            unresolved.append(sn)
    return sorted(unresolved)


def list_inventory_movements(
    conn: sqlite3.Connection, *, batch_id: int | None = None
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM inventory_movements"
    params: tuple[Any, ...] = ()
    if batch_id is not None:
        sql += " WHERE batch_id=?"
        params = (batch_id,)
    sql += " ORDER BY movement_date,id"
    return [dict(row) for row in conn.execute(sql, params).fetchall()]
