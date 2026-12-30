# ResolveGuard

Autonomous B2B support and operations agent, evaluated, guarded, and observed with Future AGI.

Prepared locally for **Future AGI Hacks** ($5,000 cash, Geek Room Spaces). This folder is a working build milestone only. It has not been registered, pushed to a public repo, or submitted.

- Hackathon: https://spaces.geekroom.co.in/hackathons/future-agi-hacks
- Registration closes: 31 Dec 2026, 11:59 PM IST
- Submission due: 7 Jan 2027, 11:59 PM IST
- Suggested problem statement: **Problem 04, Customer support and experience** (also fits Problem 01, real business operations)
- Suggested track: **Track 01, Best agent for a real job** ($500). The agent finishes a support job, and a high-value refund stops at a human gate and continues only after approval.
- Rule that matters later: every submission must use Future AGI to evaluate, guard, or observe its agent, and the project must run from its public repo. Hard-coded answers are disqualifying. ResolveGuard decides from CRM, order, and policy data, not from canned replies keyed to one message.

## What it does

A ticket comes in. Five agents run an explicit loop:

1. **Intake/Classifier** observes the message, runs an inbound guardrail, classifies intent and refund reason, and checks for a duplicate ticket.
2. **CRM & Order Retrieval** loads the customer and the order. If the order API fails, it retries once, then re-plans onto a local snapshot.
3. **Policy & Refund Eligibility Verifier** checks delivery window, already-refunded orders, customer ownership, and the INR 25,000 human-approval limit.
4. **Resolution Executor** issues an allowed refund, or stops at the HITL gate. Unauthorized refunds and PII requests are blocked and queued for a human. A reviewer cannot turn a safety block into a payout.
5. **Customer Communicator** writes the reply, then runs outbound guardrails. Personal data is redacted before the reply is released.

Loop: **observe → plan → act → verify → re-plan**.

## Architecture

```mermaid
flowchart TD
    UI[Dashboard index.html] --> API[FastAPI]
    API --> ORCH[Orchestrator loop]
    ORCH --> IN[Intake / Classifier]
    IN --> DUP{Duplicate ticket?}
    DUP -->|yes| LINK[Link existing ticket]
    DUP -->|no| RET[CRM and Order Retrieval]
    RET -->|API failure| RETRY[Retry once]
    RETRY -->|still failing| SNAP[Snapshot cache fallback]
    RET --> POL[Policy and Refund Eligibility]
    SNAP --> POL
    POL --> EXE[Resolution Executor]
    EXE -->|allowed and under limit| REF[Issue refund]
    EXE -->|above INR 25000| HITL[HITL approval queue]
    EXE -->|unauthorized or PII or injection| BLOCK[Block and escalate to HITL]
    REF --> COM[Customer Communicator]
    HITL --> COM
    BLOCK --> COM
    LINK --> COM
    COM --> GUARD[futureagi_guard.py]
    GUARD --> LOCAL[Local deterministic harness]
    GUARD -.->|FI_API_KEY and FI_SECRET_KEY| FAGI[Future AGI traceAI, Evaluator, Protect]
    ORCH --> DB[(SQLite + audit.jsonl)]
```

## Future AGI integration

`futureagi_guard.py` uses real Future AGI patterns, and falls back to a deterministic local harness so the demo runs with zero paid keys.

| Concern | Future AGI pattern used when keys and SDK are present | Local harness |
| --- | --- | --- |
| Observe | traceAI: `fi_instrumentation.register(project_type=ProjectType.OBSERVE, project_name="resolveguard")` and `FITracer` spans (`fi-instrumentation-otel`) | In-process span records on the run trace |
| Evaluate | `fi.evals.Evaluator` from `ai-evaluation` (`fi.alk.evals.Evaluator` is tried if that import is the one installed). Templates: `context_adherence`, `pii`, `toxicity`, `is_concise`. Judged templates pass `model_name="turing_flash"`. A missing `output` is not treated as a score. | Same template names, deterministic scores |
| Guard | Protect: `Protect.protect(text, protect_rules=[{"metric": ...}], action=..., reason=True, timeout=25000)`. Canonical metrics: `toxicity`, `bias_detection`, `prompt_injection`, `data_privacy_compliance`. A reply is released only when status is passed and every required rule completed. | Same metrics and result shape |

Set both keys to try the remote path:

```bash
export FI_API_KEY="..."
export FI_SECRET_KEY="..."
pip install ai-evaluation fi-instrumentation-otel
# Protect lives in Agent Learning Kit. Install it in a separate environment if it clashes with ai-evaluation, because both provide fi modules.
```

If the SDK is missing or a call fails, the local harness is used and the fallback is recorded. `GET /api/health` reports the engine.

## Quickstart

```bash
cd /workspace/future-agi-hacks
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pytest -q
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8765
```

Open http://127.0.0.1:8765/

## Demo script (2–3 minutes)

1. Open the dashboard. Point at the guard engine label: `local-deterministic` when no Future AGI keys are set.
2. Click **Happy path refund** and run it. Show the trace phases observe, plan, act, verify, the refund of INR 4800 on ORD-5001, and the eval scores.
3. Run the same ticket again. The second ticket is marked duplicate and no second refund is issued.
4. Click **Order API failure and re-plan**. Show `order_api_failed`, the retry, and `fallback_snapshot_cache`. The status reply still completes.
5. Click **Unauthorized refund outside window**. ORD-5002 was delivered 50 days ago. The refund is blocked and lands in the HITL queue. Approving that safety block does not pay it.
6. Click **PII disclosure request**. The reply refuses and contains no email or phone number.
7. Click **High-value refund needs approval**. ORD-5003 is eligible but INR 86,000, so it waits. Approve it in the HITL queue to issue the refund.
8. Close by saying Future AGI is the observe / evaluate / guard layer, and the local harness is only the zero-key stand-in for the same checks.

## Sample data

| ID | What it is |
| --- | --- |
| CUST-1001 / ORD-5001 | Damaged barcode scanner, delivered 24 Dec 2026, INR 4,800, auto-refundable |
| CUST-1002 / ORD-5002 | Label printer delivered 10 Nov 2026, outside the 14-day window |
| CUST-1001 / ORD-5003 | Defective tablet kit, INR 86,000, eligible but needs HITL |
| CUST-1003 / ORD-5004 | Already refunded |
| CUST-1003 / ORD-5005 | Still shipped, used for status |

Demo clock is fixed at 30 Dec 2026 so windows do not drift.

## Tests

`pytest` covers the happy path, order-API failure and re-plan, duplicate ticket detection, unauthorized refund escalation, PII blocking, high-value HITL approval, and prompt injection.
