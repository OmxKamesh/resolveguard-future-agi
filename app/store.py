"""SQLite store plus JSONL audit log for ResolveGuard."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"


def db_path() -> Path:
    override = os.getenv("RESOLVEGUARD_DB")
    if override:
        return Path(override)
    return DATA_DIR / "resolveguard.db"


def audit_path() -> Path:
    override = os.getenv("RESOLVEGUARD_AUDIT")
    if override:
        return Path(override)
    return DATA_DIR / "audit.jsonl"


_lock = threading.Lock()


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    customer_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    company TEXT NOT NULL,
    email TEXT NOT NULL,
    phone TEXT NOT NULL,
    tier TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    item TEXT NOT NULL,
    amount_inr INTEGER NOT NULL,
    status TEXT NOT NULL,
    delivered_on TEXT,
    refunded INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    order_id TEXT,
    message TEXT NOT NULL,
    intent TEXT,
    fingerprint TEXT,
    status TEXT NOT NULL,
    duplicate_of TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    ticket_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hitl (
    hitl_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    proposed_action TEXT NOT NULL,
    amount_inr INTEGER,
    order_id TEXT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decision_note TEXT
);
CREATE TABLE IF NOT EXISTS refunds (
    refund_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    amount_inr INTEGER NOT NULL,
    issued_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    run_id TEXT,
    event TEXT NOT NULL,
    detail TEXT NOT NULL
);
"""

CUSTOMERS = [
    ("CUST-1001", "Asha Mehta", "Northwind Supplies", "asha.mehta@northwind.example", "9810011223", "gold"),
    ("CUST-1002", "Rohan Iyer", "Bluepeak Logistics", "rohan.iyer@bluepeak.example", "9820033445", "standard"),
    ("CUST-1003", "Meera Shah", "Cedar Office Co", "meera.shah@cedar.example", "9830044556", "standard"),
]

# Demo clock is fixed at 2026-12-30 so eligibility does not drift.
ORDERS = [
    ("ORD-5001", "CUST-1001", "Barcode scanner", 4800, "delivered", "2026-12-24", 0),
    ("ORD-5002", "CUST-1002", "Label printer", 3200, "delivered", "2026-11-10", 0),
    ("ORD-5003", "CUST-1001", "Warehouse tablet kit", 86000, "delivered", "2026-12-26", 0),
    ("ORD-5004", "CUST-1003", "Desk lamp", 2100, "delivered", "2026-12-20", 1),
    ("ORD-5005", "CUST-1003", "Packing tape case", 1500, "shipped", None, 0),
]


def init_db(reset: bool = False) -> None:
    with _lock:
        conn = connect()
        try:
            if reset:
                conn.executescript(
                    "DROP TABLE IF EXISTS customers;"
                    "DROP TABLE IF EXISTS orders;"
                    "DROP TABLE IF EXISTS tickets;"
                    "DROP TABLE IF EXISTS runs;"
                    "DROP TABLE IF EXISTS hitl;"
                    "DROP TABLE IF EXISTS refunds;"
                    "DROP TABLE IF EXISTS audit;"
                )
            conn.executescript(SCHEMA)
            if conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 0:
                conn.executemany("INSERT INTO customers VALUES (?,?,?,?,?,?)", CUSTOMERS)
                conn.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?,?)", ORDERS)
            conn.commit()
        finally:
            conn.close()
    if reset:
        path = audit_path()
        if path.exists():
            path.unlink()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}


def audit(event: str, detail: dict[str, Any], run_id: str | None = None) -> None:
    at = now_iso()
    payload = json.dumps(detail, ensure_ascii=False)
    with _lock:
        conn = connect()
        try:
            conn.execute(
                "INSERT INTO audit (at, run_id, event, detail) VALUES (?,?,?,?)",
                (at, run_id, event, payload),
            )
            conn.commit()
        finally:
            conn.close()
        path = audit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": at, "run_id": run_id, "event": event, "detail": detail}, ensure_ascii=False) + "\n")
