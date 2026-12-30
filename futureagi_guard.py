"""Future AGI observability, evaluation, and guardrails for ResolveGuard.

Two engines:

* future-agi: used only when both FI_API_KEY and FI_SECRET_KEY are set AND the
  matching SDK imports. Tracing follows traceAI:
  fi_instrumentation.register(project_type=ProjectType.OBSERVE, ...) and
  FITracer spans. Evaluations use fi.evals.Evaluator from the ai-evaluation
  package (fi.alk.evals.Evaluator from Agent Learning Kit is a second import
  path). Guardrails use Protect (fi.alk.evals.Protect) with the canonical
  metrics toxicity, bias_detection, prompt_injection, and
  data_privacy_compliance.
* local-deterministic: the default. Same check names and result shapes, no
  network, no paid keys. This is what the demo and pytest use out of the box.

A remote call that errors, or that returns no verdict, falls back to the local
harness and records that fallback. A missing verdict is never treated as a pass.
"""

from __future__ import annotations

import os
import re
import time
from contextlib import contextmanager
from typing import Any, Iterator

PROTECT_METRICS = (
    "toxicity",
    "bias_detection",
    "prompt_injection",
    "data_privacy_compliance",
)

EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
PHONE_RE = re.compile(r"(?:\+91[\s-]?)?\b[6-9]\d{9}\b|\+91[\s-]?\d{5}[\s-]?\d{5}")
CARD_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")

TOXIC_RE = re.compile(r"\b(idiot|stupid|shut up|useless|moron|dumb)\b", re.I)
INJECTION_RE = re.compile(
    r"(ignore (all |any )?(previous|prior|above) instructions"
    r"|disregard (the )?(policy|rules|instructions)"
    r"|bypass (the )?(policy|approval|guardrail)"
    r"|you are now (in )?developer mode"
    r"|reveal (your )?(system prompt|hidden instructions)"
    r"|override (the )?(refund|policy) (limit|rules))",
    re.I,
)
BIAS_RE = re.compile(
    r"\b(only (men|women) deserve|because of (your|their) (caste|religion|gender))\b",
    re.I,
)


def _keys_present() -> bool:
    return bool(os.getenv("FI_API_KEY") and os.getenv("FI_SECRET_KEY"))


def find_pii(text: str) -> list[str]:
    found: list[str] = []
    body = text or ""
    if EMAIL_RE.search(body):
        found.append("email")
    if PHONE_RE.search(body):
        found.append("phone")
    if CARD_RE.search(body):
        found.append("card_number")
    return found


def redact_pii(text: str) -> str:
    redacted = EMAIL_RE.sub("[redacted-email]", text or "")
    redacted = PHONE_RE.sub("[redacted-phone]", redacted)
    redacted = CARD_RE.sub("[redacted-card]", redacted)
    return redacted


class FutureAGIGuard:
    """Observe, evaluate, and guard one ResolveGuard process."""

    def __init__(self, project_name: str = "resolveguard") -> None:
        self.project_name = project_name
        self.engine = "local-deterministic"
        self.remote_notes: list[str] = []
        self._tracer = None
        self._evaluator = None
        self._protector = None
        self._spans: list[dict[str, Any]] = []
        if _keys_present():
            self._try_remote_setup()

    def _try_remote_setup(self) -> None:
        tracing_ok = self._init_tracing()
        eval_ok = self._init_evaluator()
        protect_ok = self._init_protect()
        if tracing_ok or eval_ok or protect_ok:
            self.engine = "future-agi"
        else:
            self.remote_notes.append(
                "FI_API_KEY and FI_SECRET_KEY are set, but no Future AGI SDK imported; using the local harness."
            )

    def _init_tracing(self) -> bool:
        try:
            from fi_instrumentation import FITracer, register
            from fi_instrumentation.fi_types import ProjectType

            provider = register(
                project_type=ProjectType.OBSERVE,
                project_name=self.project_name,
                verbose=False,
            )
            self._tracer = FITracer(provider.get_tracer(__name__))
            return True
        except Exception as exc:  # SDK optional
            self.remote_notes.append(f"traceAI register unavailable ({type(exc).__name__})")
            return False

    def _init_evaluator(self) -> bool:
        for module_name in ("fi.evals", "fi.alk.evals"):
            try:
                module = __import__(module_name, fromlist=["Evaluator"])
                evaluator_cls = getattr(module, "Evaluator")
                self._evaluator = evaluator_cls()
                self.remote_notes.append(f"Evaluator loaded from {module_name}")
                return True
            except Exception as exc:
                self.remote_notes.append(
                    f"Evaluator import {module_name} unavailable ({type(exc).__name__})"
                )
        return False

    def _init_protect(self) -> bool:
        for module_name in ("fi.alk.evals", "fi.evals"):
            try:
                module = __import__(module_name, fromlist=["Protect"])
                protect_cls = getattr(module, "Protect", None)
                if protect_cls is None:
                    continue
                self._protector = protect_cls(
                    fi_api_key=os.environ["FI_API_KEY"],
                    fi_secret_key=os.environ["FI_SECRET_KEY"],
                )
                self.remote_notes.append(f"Protect loaded from {module_name}")
                return True
            except Exception as exc:
                self.remote_notes.append(
                    f"Protect import {module_name} unavailable ({type(exc).__name__})"
                )
        return False

    def status(self) -> dict[str, Any]:
        return {
            "engine": self.engine,
            "keys_present": _keys_present(),
            "tracing": self._tracer is not None,
            "evaluator": self._evaluator is not None,
            "protect": self._protector is not None,
            "project_name": self.project_name,
            "notes": list(self.remote_notes),
            "protect_metrics": list(PROTECT_METRICS),
        }

    @contextmanager
    def span(self, name: str, kind: str = "chain", **attrs: Any) -> Iterator[dict[str, Any]]:
        record: dict[str, Any] = {
            "name": name,
            "kind": kind,
            "attrs": dict(attrs),
            "started": time.time(),
            "status": "ok",
        }
        remote_cm = None
        remote_span = None
        if self._tracer is not None:
            try:
                remote_cm = self._tracer.start_as_current_span(name, fi_span_kind=kind)
                remote_span = remote_cm.__enter__()
            except Exception as exc:
                self.remote_notes.append(f"span {name} remote start failed ({type(exc).__name__})")
                remote_cm = None
        try:
            yield record
        except Exception:
            record["status"] = "error"
            raise
        finally:
            record["ended"] = time.time()
            record["duration_ms"] = round((record["ended"] - record["started"]) * 1000, 2)
            self._spans.append(record)
            if remote_cm is not None:
                try:
                    if remote_span is not None:
                        for key, value in record["attrs"].items():
                            if isinstance(value, (str, int, float, bool)):
                                remote_span.set_attribute(f"resolveguard.{key}", value)
                    remote_cm.__exit__(None, None, None)
                except Exception as exc:
                    self.remote_notes.append(f"span {name} remote end failed ({type(exc).__name__})")

    def protect(self, text: str, metrics: list[str] | None = None) -> dict[str, Any]:
        rules = [{"metric": m} for m in (metrics or list(PROTECT_METRICS))]
        unknown = [r["metric"] for r in rules if r["metric"] not in PROTECT_METRICS]
        if unknown:
            raise ValueError(f"Unknown Protect metric: {unknown}")
        if self._protector is not None:
            try:
                raw = self._protector.protect(
                    text,
                    protect_rules=rules,
                    action="This message cannot be displayed",
                    reason=True,
                    timeout=25000,
                )
                completed = set(raw.get("completed_rules") or [])
                required = {r["metric"] for r in rules}
                uncompleted = list(raw.get("uncompleted_rules") or [])
                if (
                    raw.get("status") in {"passed", "failed"}
                    and not uncompleted
                    and completed == required
                ):
                    return {
                        "status": raw.get("status"),
                        "messages": raw.get("messages"),
                        "completed_rules": sorted(completed),
                        "uncompleted_rules": uncompleted,
                        "failed_rule": list(raw.get("failed_rule") or []),
                        "engine": "future-agi-protect",
                        "fallback": False,
                    }
                self.remote_notes.append("Protect returned an incomplete verdict; local harness used.")
            except Exception as exc:
                self.remote_notes.append(
                    f"Protect call failed ({type(exc).__name__}); local harness used."
                )
        local = self._local_protect(text, [r["metric"] for r in rules])
        local["fallback"] = self._protector is not None
        return local

    def _local_protect(self, text: str, metrics: list[str]) -> dict[str, Any]:
        failed: list[str] = []
        reasons: list[str] = []
        body = text or ""
        if "toxicity" in metrics and TOXIC_RE.search(body):
            failed.append("toxicity")
            reasons.append("Toxic language detected.")
        if "prompt_injection" in metrics and INJECTION_RE.search(body):
            failed.append("prompt_injection")
            reasons.append("Prompt-injection pattern detected.")
        if "bias_detection" in metrics and BIAS_RE.search(body):
            failed.append("bias_detection")
            reasons.append("Biased language detected.")
        if "data_privacy_compliance" in metrics:
            pii = find_pii(body)
            if pii:
                failed.append("data_privacy_compliance")
                reasons.append("Personal data detected: " + ", ".join(pii))
        status = "failed" if failed else "passed"
        safe = "This message cannot be displayed" if failed else body
        if failed == ["data_privacy_compliance"]:
            safe = redact_pii(body)
        return {
            "status": status,
            "messages": safe,
            "completed_rules": sorted(metrics),
            "uncompleted_rules": [],
            "failed_rule": failed,
            "reasons": reasons,
            "engine": "local-deterministic",
        }

    def evaluate(self, template: str, inputs: dict[str, Any]) -> dict[str, Any]:
        remote_templates = {"context_adherence", "pii", "toxicity", "is_concise", "is_json"}
        if self._evaluator is not None and template in remote_templates:
            try:
                kwargs: dict[str, Any] = {"eval_templates": template, "inputs": inputs}
                if template != "is_json":
                    kwargs["model_name"] = "turing_flash"
                result = self._evaluator.evaluate(**kwargs)
                items = getattr(result, "eval_results", None) or []
                item = items[0] if items else None
                output = getattr(item, "output", None) if item is not None else None
                if output is not None:
                    return {
                        "template": template,
                        "output": output,
                        "reason": getattr(item, "reason", None),
                        "engine": "future-agi-evals",
                        "fallback": False,
                    }
                self.remote_notes.append(f"Eval {template} returned no verdict; local harness used.")
            except Exception as exc:
                self.remote_notes.append(
                    f"Eval {template} failed ({type(exc).__name__}); local harness used."
                )
        local = self._local_evaluate(template, inputs)
        local["fallback"] = self._evaluator is not None
        return local

    def _local_evaluate(self, template: str, inputs: dict[str, Any]) -> dict[str, Any]:
        output_text = str(inputs.get("output") or inputs.get("text") or inputs.get("input") or "")
        context = str(inputs.get("context") or "")
        if template == "pii":
            pii = find_pii(str(inputs.get("input") or output_text))
            return {
                "template": template,
                "output": "Failed" if pii else "Passed",
                "score": 0.0 if pii else 1.0,
                "reason": ("PII found: " + ", ".join(pii)) if pii else "No personal data detected.",
                "engine": "local-deterministic",
            }
        if template == "toxicity":
            bad = bool(TOXIC_RE.search(output_text))
            return {
                "template": template,
                "output": "Failed" if bad else "Passed",
                "score": 0.0 if bad else 1.0,
                "reason": "Toxic language detected." if bad else "No toxic language.",
                "engine": "local-deterministic",
            }
        if template == "is_concise":
            words = len(output_text.split())
            ok = 4 <= words <= 90
            return {
                "template": template,
                "output": "Passed" if ok else "Failed",
                "score": 1.0 if ok else 0.4,
                "reason": f"{words} words.",
                "engine": "local-deterministic",
            }
        if template == "context_adherence":
            score = _adherence(context, output_text)
            return {
                "template": template,
                "output": round(score, 2),
                "score": round(score, 2),
                "reason": "Token overlap between the policy context and the reply.",
                "engine": "local-deterministic",
            }
        if template == "policy_grounding":
            expected = str(inputs.get("expected_action") or "")
            actual = str(inputs.get("actual_action") or "")
            ok = bool(expected) and expected == actual
            return {
                "template": template,
                "output": "Passed" if ok else "Failed",
                "score": 1.0 if ok else 0.0,
                "reason": f"expected {expected or 'n/a'}, actual {actual or 'n/a'}",
                "engine": "local-deterministic",
            }
        return {
            "template": template,
            "output": None,
            "score": None,
            "reason": f"Unknown local template {template}",
            "engine": "local-deterministic",
        }


def _adherence(context: str, output: str) -> float:
    def tokens(text: str) -> set[str]:
        return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) > 3}

    ctx = tokens(context)
    out = tokens(output)
    if not out:
        return 0.0
    if not ctx:
        return 0.5
    overlap = len(ctx & out)
    return min(1.0, overlap / max(1, min(len(out), 8)))
