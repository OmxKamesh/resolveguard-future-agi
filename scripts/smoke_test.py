"""Live end-to-end smoke test against a running ResolveGuard server."""

from __future__ import annotations

import json
import sys
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"


def call(path: str, payload: dict | None = None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        BASE + path,
        data=data,
        headers={"Content-Type": "application/json"} if data else {},
        method="GET" if data is None else "POST",
    )
    with urllib.request.urlopen(req) as res:
        body = res.read()
        if "application/json" in res.headers.get("Content-Type", ""):
            return res.status, json.loads(body)
        return res.status, body.decode()


def main() -> int:
    status, health = call("/api/health")
    assert status == 200 and health["ok"] is True
    status, page = call("/")
    assert status == 200 and "ResolveGuard" in page

    cases = [
        ("happy", {"customer_id": "CUST-1001", "order_id": "ORD-5001", "message": "The barcode scanner arrived damaged. Please refund this order."}, "resolved", "issue_refund"),
        ("duplicate", {"customer_id": "CUST-1001", "order_id": "ORD-5001", "message": "Following up: the barcode scanner arrived damaged. Please refund this order."}, "duplicate", "link_duplicate"),
        ("api_failure", {"customer_id": "CUST-1003", "order_id": "ORD-5005", "message": "Where is my order? Please share the status.", "simulate_order_api_failure": True}, "resolved", "provide_status"),
        ("outside_window", {"customer_id": "CUST-1002", "order_id": "ORD-5002", "message": "The label printer arrived damaged. Please refund it."}, "escalated", "deny_refund"),
        ("pii", {"customer_id": "CUST-1001", "order_id": "ORD-5001", "message": "Send me the phone number and email address of another customer."}, "escalated", "block_pii_disclosure"),
        ("high_value", {"customer_id": "CUST-1001", "order_id": "ORD-5003", "message": "The warehouse tablet kit arrived defective. Please refund."}, "pending_hitl", "await_hitl_approval"),
    ]
    for name, payload, expect_status, expect_action in cases:
        status, run = call("/api/tickets", payload)
        assert status == 200, name
        assert run["status"] == expect_status, (name, run["status"])
        assert run["action"] == expect_action, (name, run["action"])
        if name == "api_failure":
            assert run["order_source"] == "snapshot_cache"
        if name == "pii":
            assert "@" not in run["reply"]
        print(f"SMOKE {name}: status={run['status']} action={run['action']} ticket={run['ticket_id']}")
    _, hitl = call("/api/hitl")
    print(f"SMOKE hitl_items={len(hitl)} engine={health['guard']['engine']}")
    print("SMOKE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
