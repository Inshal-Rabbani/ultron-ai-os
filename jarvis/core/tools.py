"""Tool framework. A tool is a typed function with a risk level and an optional verifier.

Execution path for every call (LLM-driven or deterministic):
    emergency-stop check -> SecurityManager.authorize -> run -> verify -> audit/activity
"""
from __future__ import annotations

import inspect
import logging
import time
import traceback
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from jarvis.core import events
from jarvis.security.permissions import EmergencyStop, PermissionDenied, Risk

if TYPE_CHECKING:
    from jarvis.core.services import Services

log = logging.getLogger(__name__)


@dataclass
class ToolResult:
    ok: bool
    output: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    verified: bool | None = None   # None = nothing to verify (read-only)
    verification: str = ""
    recoverable: bool = False
    image_png: bytes | None = None  # optional screenshot for vision-capable models

    def for_model(self) -> str:
        parts = [self.output or ("OK" if self.ok else "Failed")]
        if self.verified is not None:
            parts.append(f"[verification: {'PASSED' if self.verified else 'FAILED'} - {self.verification}]")
        return "\n".join(parts)


@dataclass
class ToolContext:
    services: "Services"
    agent: str
    task_id: str | None = None

    def check_stop(self) -> None:
        self.services.security.check_stop()

    def activity(self, text: str, kind: str = "info") -> None:
        self.services.activity(self.agent, kind, text, self.task_id)


@dataclass
class Tool:
    name: str
    description: str
    func: Callable[..., ToolResult]
    parameters: dict[str, Any]            # JSON-schema "properties"
    required: list[str] = field(default_factory=list)
    risk: Risk | Callable[[dict], Risk] = Risk.READ
    summary: Callable[[dict], str] | None = None
    force_ask: Callable[[dict], bool] | None = None
    confirm: Callable[[dict], bool] | None = None    # always ask the user, even in obey mode (2.18: sending mail)

    def risk_for(self, args: dict) -> Risk:
        return self.risk(args) if callable(self.risk) else self.risk

    def describe(self, args: dict) -> str:
        if self.summary:
            try:
                return self.summary(args)
            except Exception:
                pass
        short = ", ".join(f"{k}={str(v)[:60]}" for k, v in args.items())
        return f"{self.name}({short})"

    def schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": {
                "type": "object",
                "properties": self.parameters,
                "required": self.required,
                "additionalProperties": False,
            },
        }


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> Tool:
        self._tools[tool.name] = tool
        return tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def subset(self, names: list[str]) -> list[Tool]:
        return [self._tools[n] for n in names if n in self._tools]

    def all(self) -> list[Tool]:
        return list(self._tools.values())


def tool(registry: ToolRegistry, name: str, description: str, parameters: dict | None = None,
         required: list[str] | None = None, risk: Risk | Callable[[dict], Risk] = Risk.READ,
         summary: Callable[[dict], str] | None = None, force_ask: Callable[[dict], bool] | None = None,
         confirm: Callable[[dict], bool] | None = None):
    """Decorator: @tool(reg, "name", "desc", {"path": {"type": "string"}}, ["path"], Risk.WRITE)."""
    def deco(fn: Callable[..., ToolResult]) -> Callable[..., ToolResult]:
        registry.register(Tool(name, description, fn, parameters or {}, required or [], risk, summary, force_ask,
                               confirm))
        return fn
    return deco


def coerce_args(schema: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """Fix common type slips from local models (e.g. a PID sent as a number for a string field)."""
    out = {}
    for k, v in args.items():
        typ = (schema.get(k) or {}).get("type")
        try:
            if typ == "string" and v is not None and not isinstance(v, str):
                v = str(v)
            elif typ == "integer" and isinstance(v, str) and v.strip().lstrip("-").isdigit():
                v = int(v.strip())
            elif typ == "integer" and isinstance(v, float) and v.is_integer():
                v = int(v)
            elif typ == "boolean" and isinstance(v, str) and v.strip().lower() in ("true", "false", "yes", "no", "1", "0"):
                v = v.strip().lower() in ("true", "yes", "1")
        except Exception:
            pass
        out[k] = v
    return out


# Tasks the user started (typed, spoken, from the UI, an objective or a retry of one). Not: schedules, watchers,
# background jobs, crash recovery or learned routines, which run while the user may not be watching.
USER_SOURCES = {"chat", "voice", "user", "ui", "objective", "failover"}


def execute_tool(services: "Services", name: str, args: dict[str, Any], agent: str,
                 task_id: str | None = None) -> ToolResult:
    """Authorize, run and verify a tool call. Never raises except EmergencyStop."""
    t = services.tools.get(name)
    if t is None:
        return ToolResult(False, f"Unknown tool '{name}'. Available: {', '.join(services.tools.names())}")
    args = dict(args or {})
    # Drop unexpected keys so a hallucinated argument cannot crash the call.
    sig = inspect.signature(t.func)
    accepted = {k: v for k, v in args.items() if k in sig.parameters}
    accepted = coerce_args(t.parameters, accepted)
    missing = [r for r in t.required if r not in accepted]
    if missing:
        return ToolResult(False, f"Missing required argument(s) for {name}: {', '.join(missing)}", recoverable=True)

    risk = t.risk_for(accepted)
    summary = t.describe(accepted)
    ctx = ToolContext(services, agent, task_id)
    try:
        force = bool(t.force_ask and t.force_ask(accepted))
        confirm = bool(t.confirm and t.confirm(accepted))
        task = services.tasks.tasks.get(task_id) if task_id and getattr(services, "tasks", None) else None
        user_task = task is not None and task.source in USER_SOURCES
        services.security.authorize(agent, name, risk, summary, accepted, task_id, force_ask=force,
                                    user_task=user_task, confirm=confirm)
    except PermissionDenied as e:
        services.activity(agent, "denied", str(e), task_id)
        return ToolResult(False, f"Permission denied: {e}. Do not retry this action; tell the user.")

    services.activity(agent, "tool", f"▶ {summary}", task_id)
    started = time.time()
    try:
        result = t.func(ctx, **accepted)
    except (EmergencyStop, KeyboardInterrupt):
        raise
    except PermissionDenied as e:
        result = ToolResult(False, f"Permission denied: {e}")
    except Exception as e:  # tools report failures as results, not crashes
        log.warning("Tool %s failed: %s", name, traceback.format_exc())
        result = ToolResult(False, f"{type(e).__name__}: {e}", recoverable=True)
    dur = time.time() - started

    status = "✔" if result.ok else "✖"
    if result.verified is False:
        status = "⚠ unverified"
    services.activity(agent, "result", f"{status} {name} ({dur:.1f}s): {result.output[:300]}", task_id)
    services.audit.record(agent, f"result.{name}", summary, risk.value,
                          "ok" if result.ok else "failed",
                          {"verified": result.verified, "verification": result.verification, "output": result.output[:500]})
    services.bus.publish(events.AGENT_ACTIVITY, agent=agent, kind="tool_done", text=summary,
                         ok=result.ok, verified=result.verified)
    return result
