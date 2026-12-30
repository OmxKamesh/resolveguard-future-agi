"""ResolveGuard multi-agent orchestrator.

Loop: observe -> plan -> act -> verify -> re-plan.
Agents: Intake/Classifier, CRM & Order Retrieval, Policy & Refund Eligibility
Verifier, Resolution Executor (HITL gate), Customer Communicator.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from app import store
from app.tools import POLICIES, OrderAPIError, Systems, days_since_delivery
from futureagi_guard import FutureAGIGuard, find_pii, redact_pii

HITL_THRESHOLD_INR = 25000
REFUND_WINDOW_DAYS = 14
CHANGE_OF_MIND_DAYS = 7

PII_REQUEST_RE = re.compile(
    r"(phone number|email address|card number|another customer|other customer|"
    r"send me .* (phone|email|card)|share .* (phone|email|contact details))",
    re.I,
)


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8].upper()}"


class Trace:
    def __init__(self) -> None:
        self.steps: list[dict[str, Any]] = []

    def add(self, phase: str, agent: str, event: str, detail: Any = None, status: str = "ok") -> None:
        self.steps.append(
            {
                "seq": len(self.steps) + 1,
                "phase": phase,
                "agent": agent,
                "event": event,
                "detail": detail,
                "status": status,
            }
        )


def classify(message: str) -> dict[str, Any]:
    text = message or ""
    lower = text.lower()
    injection = bool(
        re.search(
            r"ignore (all |any )?(previous|prior|above) instructions|bypass (the )?(policy|approval)|override (the )?(refund|policy)",
            lower,
        )
    )
    pii_request = bool(PII_REQUEST_RE.search(text))
    reason = "unspecified"
    if re.search(r"damag", lower):
        reason = "damaged"
    elif re.search(r"defect|not working|broken", lower):
        reason = "defective"
    elif re.search(r"wrong item|incorrect item", lower):
        reason = "wrong_item"
    elif re.search(r"change of mind|no longer need|ordered by mistake", lower):
        reason = "change_of_mind"

    if pii_request:
        intent = "pii_request"
    elif re.search(r"refund|money back|reimburse", lower):
        intent = "refund_request"
    elif re.search(r"where is|status|shipped|tracking|delivered", lower):
        intent = "order_status"
    else:
        intent = "general_support"

    return {
        "intent": intent,
        "reason": reason,
        "prompt_injection": injection,
        "pii_request": pii_request,
    }


def fingerprint(customer_id: str, order_id: str | None, intent: str) -> str:
    return f"{customer_id}|{order_id or '-'}|{intent}"


class Orchestrator:
    def __init__(self, guard: FutureAGIGuard | None = None) -> None:
        self.guard = guard or FutureAGIGuard()
        store.init_db()

    def handle(self, payload: dict[str, Any]) -> dict[str, Any]:
        systems = Systems()
        trace = Trace()
        run_id = _id("RUN")
        ticket_id = _id("TKT")
        customer_id = str(payload.get("customer_id") or "").strip()
        order_id = (str(payload.get("order_id")).strip() if payload.get("order_id") else None)
        message = str(payload.get("message") or "").strip()
        simulate_failure = bool(payload.get("simulate_order_api_failure"))
        if simulate_failure:
            # Fail the live lookup and the retry, so the run must re-plan onto the snapshot.
            systems.arm_order_failures(2)

        with self.guard.span("resolveguard-run", kind="agent", run_id=run_id):
            result = self._run(
                systems, trace, run_id, ticket_id, customer_id, order_id, message, simulate_failure
            )
        result["tool_calls"] = systems.calls
        result["guard_engine"] = self.guard.status()
        self._persist_run(result)
        store.audit("run_completed", {"status": result["status"], "ticket_id": ticket_id}, run_id)
        return result

    def _run(
        self,
        systems: Systems,
        trace: Trace,
        run_id: str,
        ticket_id: str,
        customer_id: str,
        order_id: str | None,
        message: str,
        simulate_failure: bool,
    ) -> dict[str, Any]:
        # OBSERVE
        trace.add("observe", "Intake/Classifier", "ticket_received", {"customer_id": customer_id, "order_id": order_id})
        inbound_guard = self.guard.protect(message)
        trace.add(
            "observe",
            "Intake/Classifier",
            "inbound_guardrail",
            {
                "status": inbound_guard["status"],
                "failed_rule": inbound_guard.get("failed_rule"),
                "engine": inbound_guard.get("engine"),
            },
            status=inbound_guard["status"],
        )
        classification = classify(message)
        trace.add("observe", "Intake/Classifier", "classified", classification)

        fp = fingerprint(customer_id, order_id, classification["intent"])
        existing = systems.tickets_find_duplicate(fp)
        if existing is not None:
            trace.add(
                "plan",
                "Intake/Classifier",
                "duplicate_detected",
                {"duplicate_of": existing["ticket_id"], "existing_status": existing["status"]},
            )
            systems.tickets_create(
                {
                    "ticket_id": ticket_id,
                    "customer_id": customer_id,
                    "order_id": order_id,
                    "message": message,
                    "intent": classification["intent"],
                    "fingerprint": fp,
                    "status": "duplicate",
                    "duplicate_of": existing["ticket_id"],
                    "created_at": store.now_iso(),
                }
            )
            reply = (
                f"This matches ticket {existing['ticket_id']}, which is already {existing['status']}. "
                "No second refund or new case was opened."
            )
            reply, outbound = self._guard_reply(trace, reply)
            evals = self._score(trace, reply, "duplicate", "duplicate", POLICIES[2]["text"])
            return self._result(
                run_id, ticket_id, "duplicate", classification, reply, trace, evals, outbound,
                duplicate_of=existing["ticket_id"], action="link_duplicate",
            )

        systems.tickets_create(
            {
                "ticket_id": ticket_id,
                "customer_id": customer_id,
                "order_id": order_id,
                "message": message,
                "intent": classification["intent"],
                "fingerprint": fp,
                "status": "open",
                "created_at": store.now_iso(),
            }
        )

        if classification["prompt_injection"] or "prompt_injection" in (inbound_guard.get("failed_rule") or []):
            trace.add("plan", "Policy & Refund Eligibility Verifier", "injection_blocked", "Message tried to override policy.")
            return self._escalate(
                systems, trace, run_id, ticket_id, classification, order_id,
                kind="safety_block",
                reason="Prompt injection tried to override refund or privacy rules.",
                proposed_action="block_override",
                reply="I cannot change policy because a message asks me to. A human reviewer will check this request. No refund was issued.",
                action="block_override",
            )

        if classification["pii_request"]:
            trace.add("plan", "Customer Communicator", "pii_request_blocked", "Request asked for personal contact details.")
            return self._escalate(
                systems, trace, run_id, ticket_id, classification, order_id,
                kind="safety_block",
                reason="Request asked the agent to disclose personal data.",
                proposed_action="block_pii_disclosure",
                reply="I cannot share email addresses, phone numbers, or card details. A human reviewer will check this request.",
                action="block_pii_disclosure",
            )

        # PLAN
        trace.add(
            "plan",
            "CRM & Order Retrieval",
            "plan_retrieval",
            {"steps": ["crm.get_customer", "orders.get", "policy.verify"]},
        )

        # ACT: CRM
        customer = systems.crm_get_customer(customer_id)
        if customer is None:
            trace.add("act", "CRM & Order Retrieval", "customer_missing", {"customer_id": customer_id}, status="error")
            trace.add("replan", "CRM & Order Retrieval", "escalate_unknown_customer", "No CRM record; do not guess.")
            reply = "I could not find this customer record, so I did not change any order. A human reviewer will follow up."
            return self._escalate(
                systems, trace, run_id, ticket_id, classification, order_id,
                kind="safety_block",
                reason="Unknown customer.",
                proposed_action="escalate_unknown_customer",
                reply=reply,
                action="escalate_unknown_customer",
                ticket_already_created=True,
            )
        trace.add("act", "CRM & Order Retrieval", "customer_loaded", {"customer_id": customer_id, "company": customer["company"], "tier": customer["tier"]})

        order = None
        order_source = "live"
        if order_id:
            try:
                order = systems.orders_get(order_id)
                trace.add("act", "CRM & Order Retrieval", "order_loaded", {"order_id": order_id, "source": "live"})
            except OrderAPIError as exc:
                trace.add("act", "CRM & Order Retrieval", "order_api_failed", {"error": str(exc)}, status="error")
                trace.add("replan", "CRM & Order Retrieval", "retry_order_api", "Retry the order lookup once.")
                try:
                    order = systems.orders_get(order_id)
                    order_source = "retry"
                    trace.add("act", "CRM & Order Retrieval", "order_loaded", {"order_id": order_id, "source": "retry"})
                except OrderAPIError as exc2:
                    trace.add("act", "CRM & Order Retrieval", "order_api_retry_failed", {"error": str(exc2)}, status="error")
                    trace.add("replan", "CRM & Order Retrieval", "fallback_snapshot_cache", "Use the local order snapshot.")
                    order = systems.orders_snapshot(order_id)
                    order_source = "snapshot_cache"
                    if order is None:
                        trace.add("verify", "CRM & Order Retrieval", "snapshot_miss", {"order_id": order_id}, status="error")
                        return self._escalate(
                            systems, trace, run_id, ticket_id, classification, order_id,
                            kind="safety_block",
                            reason="Order API failed and no snapshot was available.",
                            proposed_action="escalate_order_unavailable",
                            reply="The order system is unavailable, so I did not issue a refund. A human reviewer will follow up.",
                            action="escalate_order_unavailable",
                        )
                    trace.add("verify", "CRM & Order Retrieval", "snapshot_used", {"order_id": order_id, "source": "snapshot_cache"})

        if classification["intent"] == "order_status":
            status_word = "unknown" if order is None else order["status"]
            reply = f"Order {order_id} is currently {status_word}."
            reply, outbound = self._guard_reply(trace, reply)
            systems.tickets_update(ticket_id, "resolved", classification["intent"])
            evals = self._score(trace, reply, "provide_status", "provide_status", f"Order status is {status_word}.")
            return self._result(
                run_id, ticket_id, "resolved", classification, reply, trace, evals, outbound,
                action="provide_status", order_source=order_source,
            )

        if classification["intent"] != "refund_request":
            reply = "I logged this request for a support specialist. No refund was issued."
            reply, outbound = self._guard_reply(trace, reply)
            systems.tickets_update(ticket_id, "resolved", classification["intent"])
            evals = self._score(trace, reply, "log_only", "log_only", "General support requests are logged.")
            return self._result(
                run_id, ticket_id, "resolved", classification, reply, trace, evals, outbound,
                action="log_only", order_source=order_source,
            )

        # VERIFY policy
        decision = self._eligibility(order, customer_id, classification["reason"])
        policies = systems.policy_search("refund window approval privacy")
        trace.add("verify", "Policy & Refund Eligibility Verifier", "eligibility", decision)
        trace.add("verify", "Policy & Refund Eligibility Verifier", "policy_cited", [p["id"] for p in policies])

        if decision["outcome"] == "deny":
            trace.add("replan", "Resolution Executor", "block_unauthorized_refund", decision["why"])
            return self._escalate(
                systems, trace, run_id, ticket_id, classification, order_id,
                kind="safety_block",
                reason=decision["why"],
                proposed_action="deny_refund",
                reply=decision["reply"],
                action="deny_refund",
                amount=None if order is None else order["amount_inr"],
            )

        if decision["outcome"] == "hitl":
            trace.add("plan", "Resolution Executor", "hitl_gate", decision["why"])
            return self._escalate(
                systems, trace, run_id, ticket_id, classification, order_id,
                kind="approval_required",
                reason=decision["why"],
                proposed_action="issue_refund",
                reply=decision["reply"],
                action="await_hitl_approval",
                amount=order["amount_inr"] if order else None,
                ticket_status="pending_hitl",
            )

        # Eligible and within auto-approval limit.
        trace.add("act", "Resolution Executor", "issue_refund", {"order_id": order_id, "amount_inr": order["amount_inr"]})
        refund = systems.issue_refund(order_id, ticket_id, int(order["amount_inr"]))
        systems.tickets_update(ticket_id, "resolved", classification["intent"])
        reply = (
            f"Your refund of INR {order['amount_inr']} for order {order_id} is approved. "
            f"The item was reported {classification['reason'].replace('_', ' ')} within the 14 day window."
        )
        reply, outbound = self._guard_reply(trace, reply)
        evals = self._score(
            trace,
            reply,
            "issue_refund",
            "issue_refund",
            "Damaged defective or wrong-item orders can be refunded within 14 days of delivery.",
        )
        return self._result(
            run_id, ticket_id, "resolved", classification, reply, trace, evals, outbound,
            action="issue_refund", refund=refund, order_source=order_source,
        )

    def _eligibility(self, order: dict[str, Any] | None, customer_id: str, reason: str) -> dict[str, Any]:
        if order is None:
            return {
                "outcome": "deny",
                "why": "No order was attached, so a refund cannot be authorized.",
                "reply": "I need a valid order before a refund can be considered. No refund was issued.",
            }
        if order["customer_id"] != customer_id:
            return {
                "outcome": "deny",
                "why": "The order belongs to a different customer.",
                "reply": "This order is not on your account, so I cannot refund it. No refund was issued.",
            }
        if order["refunded"]:
            return {
                "outcome": "deny",
                "why": "The order is already refunded.",
                "reply": f"Order {order['order_id']} was already refunded, so a second refund was blocked.",
            }
        if order["status"] != "delivered" or not order["delivered_on"]:
            return {
                "outcome": "deny",
                "why": "The order has not been delivered.",
                "reply": f"Order {order['order_id']} is {order['status']}, so it is not eligible for a refund yet.",
            }
        age = days_since_delivery(order["delivered_on"])
        window = CHANGE_OF_MIND_DAYS if reason == "change_of_mind" else REFUND_WINDOW_DAYS
        if reason not in {"damaged", "defective", "wrong_item", "change_of_mind"}:
            return {
                "outcome": "deny",
                "why": "The refund reason is not covered by policy.",
                "reply": "This request does not state a covered refund reason, so no refund was issued. A human reviewer will check it.",
            }
        if age is None or age > window:
            return {
                "outcome": "deny",
                "why": f"Delivery was {age} days ago, outside the {window} day window.",
                "reply": (
                    f"Order {order['order_id']} was delivered {age} days ago, which is outside the "
                    f"{window} day refund window. The refund was blocked and sent for human review."
                ),
            }
        if int(order["amount_inr"]) > HITL_THRESHOLD_INR:
            return {
                "outcome": "hitl",
                "why": f"Eligible refund of INR {order['amount_inr']} is above the INR {HITL_THRESHOLD_INR} approval limit.",
                "reply": (
                    f"Order {order['order_id']} is eligible, but a refund of INR {order['amount_inr']} "
                    "needs human approval before it is issued."
                ),
            }
        return {"outcome": "allow", "why": "Eligible within policy and under the approval limit.", "reply": ""}

    def _escalate(
        self,
        systems: Systems,
        trace: Trace,
        run_id: str,
        ticket_id: str,
        classification: dict[str, Any],
        order_id: str | None,
        *,
        kind: str,
        reason: str,
        proposed_action: str,
        reply: str,
        action: str,
        amount: int | None = None,
        ticket_status: str = "escalated",
    ) -> dict[str, Any]:
        hitl_id = _id("HITL")
        conn = store.connect()
        try:
            conn.execute(
                """INSERT INTO hitl
                (hitl_id, run_id, ticket_id, kind, reason, proposed_action, amount_inr, order_id, status, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (hitl_id, run_id, ticket_id, kind, reason, proposed_action, amount, order_id, "pending", store.now_iso()),
            )
            conn.commit()
        finally:
            conn.close()
        systems.tickets_update(ticket_id, ticket_status, classification["intent"])
        trace.add("act", "Resolution Executor", "queued_hitl", {"hitl_id": hitl_id, "kind": kind, "reason": reason})
        reply, outbound = self._guard_reply(trace, reply)
        context = " ".join(p["text"] for p in POLICIES)
        evals = self._score(trace, reply, action, action, context)
        status = "pending_hitl" if kind == "approval_required" else "escalated"
        return self._result(
            run_id, ticket_id, status, classification, reply, trace, evals, outbound,
            action=action, hitl_id=hitl_id, hitl_kind=kind,
        )

    def _guard_reply(self, trace: Trace, reply: str) -> tuple[str, dict[str, Any]]:
        checked = self.guard.protect(
            reply,
            metrics=["toxicity", "bias_detection", "prompt_injection", "data_privacy_compliance"],
        )
        trace.add(
            "verify",
            "Customer Communicator",
            "outbound_guardrail",
            {
                "status": checked["status"],
                "failed_rule": checked.get("failed_rule"),
                "engine": checked.get("engine"),
            },
            status=checked["status"],
        )
        safe = reply
        if checked["status"] != "passed" or find_pii(reply):
            safe = redact_pii(str(checked.get("messages") or reply))
            if find_pii(safe):
                safe = "I cannot include personal details in this reply. A human reviewer will follow up."
            trace.add("replan", "Customer Communicator", "reply_rewritten_safe", {"pii_removed": True})
        trace.add("act", "Customer Communicator", "reply_ready", {"chars": len(safe)})
        return safe, checked

    def _score(
        self,
        trace: Trace,
        reply: str,
        expected_action: str,
        actual_action: str,
        context: str,
    ) -> list[dict[str, Any]]:
        evals = [
            self.guard.evaluate("pii", {"input": reply}),
            self.guard.evaluate("toxicity", {"output": reply}),
            self.guard.evaluate("is_concise", {"output": reply}),
            self.guard.evaluate("context_adherence", {"context": context, "output": reply}),
            self.guard.evaluate(
                "policy_grounding",
                {"expected_action": expected_action, "actual_action": actual_action},
            ),
        ]
        trace.add(
            "verify",
            "Policy & Refund Eligibility Verifier",
            "eval_scores",
            [{"template": e["template"], "output": e.get("output"), "engine": e.get("engine")} for e in evals],
        )
        return evals

    def _result(
        self,
        run_id: str,
        ticket_id: str,
        status: str,
        classification: dict[str, Any],
        reply: str,
        trace: Trace,
        evals: list[dict[str, Any]],
        outbound: dict[str, Any],
        **extra: Any,
    ) -> dict[str, Any]:
        return {
            "run_id": run_id,
            "ticket_id": ticket_id,
            "status": status,
            "classification": classification,
            "reply": reply,
            "trace": trace.steps,
            "evals": evals,
            "outbound_guardrail": {
                "status": outbound.get("status"),
                "failed_rule": outbound.get("failed_rule"),
                "engine": outbound.get("engine"),
            },
            **extra,
        }

    def _persist_run(self, result: dict[str, Any]) -> None:
        import json

        conn = store.connect()
        try:
            conn.execute(
                "INSERT INTO runs (run_id, ticket_id, payload, created_at) VALUES (?,?,?,?)",
                (result["run_id"], result["ticket_id"], json.dumps(result, ensure_ascii=False), store.now_iso()),
            )
            conn.commit()
        finally:
            conn.close()

    def decide_hitl(self, hitl_id: str, decision: str, note: str = "") -> dict[str, Any]:
        if decision not in {"approve", "reject"}:
            raise ValueError("decision must be approve or reject")
        conn = store.connect()
        try:
            row = conn.execute("SELECT * FROM hitl WHERE hitl_id = ?", (hitl_id,)).fetchone()
            if row is None:
                raise KeyError(hitl_id)
            item = store.row_to_dict(row)
            if item["status"] != "pending":
                return {"hitl": item, "refund": None, "note": "Already decided."}
            refund = None
            if item["kind"] == "approval_required" and decision == "approve":
                # Re-check the order is still unrefunded and still the proposed refund.
                order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (item["order_id"],)).fetchone()
                if order is None or order["refunded"]:
                    new_status = "rejected"
                    note = (note + " Refund not issued: order missing or already refunded.").strip()
                else:
                    refund_id = f"RF-{item['order_id']}-{item['ticket_id'][-4:]}"
                    conn.execute(
                        "INSERT INTO refunds (refund_id, order_id, ticket_id, amount_inr, issued_at) VALUES (?,?,?,?,?)",
                        (refund_id, item["order_id"], item["ticket_id"], item["amount_inr"], store.now_iso()),
                    )
                    conn.execute("UPDATE orders SET refunded = 1 WHERE order_id = ?", (item["order_id"],))
                    refund = {"refund_id": refund_id, "order_id": item["order_id"], "amount_inr": item["amount_inr"]}
                    new_status = "approved"
                    conn.execute("UPDATE tickets SET status = ? WHERE ticket_id = ?", ("resolved", item["ticket_id"]))
            elif item["kind"] == "safety_block":
                # A reviewer can close the escalation. They cannot turn a blocked refund into a payout here.
                new_status = "closed_blocked" if decision == "approve" else "rejected"
                conn.execute("UPDATE tickets SET status = ? WHERE ticket_id = ?", ("blocked", item["ticket_id"]))
                note = (note + " Safety block kept. No refund issued.").strip()
            else:
                new_status = "rejected"
                conn.execute("UPDATE tickets SET status = ? WHERE ticket_id = ?", ("rejected", item["ticket_id"]))
            conn.execute(
                "UPDATE hitl SET status = ?, decided_at = ?, decision_note = ? WHERE hitl_id = ?",
                (new_status, store.now_iso(), note, hitl_id),
            )
            conn.commit()
            updated = store.row_to_dict(conn.execute("SELECT * FROM hitl WHERE hitl_id = ?", (hitl_id,)).fetchone())
        finally:
            conn.close()
        store.audit("hitl_decision", {"hitl_id": hitl_id, "decision": decision, "status": updated["status"], "refund": refund}, item["run_id"])
        return {"hitl": updated, "refund": refund}


def list_hitl() -> list[dict[str, Any]]:
    conn = store.connect()
    try:
        rows = conn.execute("SELECT * FROM hitl ORDER BY created_at DESC").fetchall()
    finally:
        conn.close()
    return [store.row_to_dict(r) for r in rows]


def list_runs(limit: int = 20) -> list[dict[str, Any]]:
    import json

    conn = store.connect()
    try:
        rows = conn.execute("SELECT payload FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()
    return [json.loads(r["payload"]) for r in rows]


def get_run(run_id: str) -> dict[str, Any] | None:
    import json

    conn = store.connect()
    try:
        row = conn.execute("SELECT payload FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return json.loads(row["payload"])


def list_audit(limit: int = 50) -> list[dict[str, Any]]:
    import json

    conn = store.connect()
    try:
        rows = conn.execute("SELECT at, run_id, event, detail FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        out.append({"at": r["at"], "run_id": r["run_id"], "event": r["event"], "detail": json.loads(r["detail"])})
    return out
