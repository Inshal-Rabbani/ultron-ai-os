"""Risk levels, per-tool permission policy, approval broker and emergency stop.

Every tool call goes through SecurityManager.authorize() before it runs.
"""
from __future__ import annotations

import enum
import json
import logging
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from jarvis.core import events
from jarvis.core.config import CONFIG_DIR
from jarvis.core.events import EventBus
from jarvis.security.audit import AuditLog

log = logging.getLogger(__name__)


class Risk(str, enum.Enum):
    READ = "read"                # observe only (list files, screenshot, search)
    WRITE = "write"              # create/modify data the user owns
    INPUT = "input"              # synthetic keyboard/mouse into other apps
    EXECUTE = "execute"          # run code or commands
    DESTRUCTIVE = "destructive"  # delete, overwrite, close apps with possible data loss
    EXTERNAL = "external"        # send messages, post, publish
    FINANCIAL = "financial"      # purchases, payments, trades


class Policy(str, enum.Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


DEFAULT_POLICY: dict[Risk, Policy] = {
    Risk.READ: Policy.ALLOW,
    Risk.WRITE: Policy.ALLOW,   # still constrained to write_roots by the file tools
    Risk.INPUT: Policy.ASK,
    Risk.EXECUTE: Policy.ASK,
    Risk.DESTRUCTIVE: Policy.ASK,
    Risk.EXTERNAL: Policy.ASK,
    Risk.FINANCIAL: Policy.DENY,
}

# The user cannot relax these below the given floor in the permission manager.
POLICY_FLOOR: dict[Risk, Policy] = {
    Risk.DESTRUCTIVE: Policy.ASK,
    Risk.EXTERNAL: Policy.ASK,
    Risk.FINANCIAL: Policy.DENY,
}
_ORDER = {Policy.ALLOW: 0, Policy.ASK: 1, Policy.DENY: 2}


class EmergencyStop(Exception):
    """Raised inside tools/tasks when the emergency stop is active."""


class PermissionDenied(Exception):
    pass


@dataclass
class ApprovalRequest:
    id: str
    agent: str
    tool: str
    risk: str
    summary: str
    args: dict[str, Any]
    task_id: str | None = None
    created: float = field(default_factory=time.time)


class SecurityManager:
    def __init__(self, bus: EventBus, audit: AuditLog, approval_timeout_s: float = 120,
                 policy_file: Path = CONFIG_DIR / "permissions.json"):
        self.bus = bus
        self.audit = audit
        self.approval_timeout_s = approval_timeout_s
        self.policy_file = policy_file
        self.risk_policy: dict[Risk, Policy] = dict(DEFAULT_POLICY)
        self.tool_policy: dict[str, Policy] = {}
        self._pending: dict[str, tuple[threading.Event, list[bool]]] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._recent: deque[tuple[float, str, str]] = deque(maxlen=200)
        # Obey mode (2.14, switched on by the user only): calls in the user's own tasks run without approval
        # prompts. Still enforced: financial = deny, the never-allowed blocklist, the emergency stop, the audit log,
        # and tasks that read content with a suspected prompt injection, which keep asking.
        self.obey = False
        self._tainted: set[str] = set()
        # Optional synchronous approver (used by tests / headless mode instead of the UI).
        self.approver: Callable[[ApprovalRequest], bool] | None = None
        self._load()

    # -- policy persistence ------------------------------------------------
    def _load(self) -> None:
        if not self.policy_file.exists():
            return
        try:
            raw = json.loads(self.policy_file.read_text(encoding="utf-8"))
            for k, v in raw.get("risk", {}).items():
                self.risk_policy[Risk(k)] = self._clamp(Risk(k), Policy(v))
            for k, v in raw.get("tools", {}).items():
                self.tool_policy[k] = Policy(v)
            self.obey = bool(raw.get("obey", False))
        except Exception:
            log.exception("Invalid permissions.json; using defaults")

    def save(self) -> None:
        self.policy_file.parent.mkdir(parents=True, exist_ok=True)
        self.policy_file.write_text(json.dumps({
            "risk": {r.value: p.value for r, p in self.risk_policy.items()},
            "tools": {t: p.value for t, p in self.tool_policy.items()},
            "obey": self.obey,
        }, indent=2), encoding="utf-8")

    def set_obey(self, on: bool, source: str = "user") -> None:
        """The user's switch (Permissions page, or their own typed/spoken words). Never offered to agents."""
        self.obey = bool(on)
        self.save()
        self.audit.record(source, "policy.obey_mode", "on" if on else "off", decision="on" if on else "off")
        self.bus.publish(events.SECURITY_ALERT, level="warning" if on else "info",
                         text="Obey mode ON: your commands run without approval prompts." if on
                         else "Obey mode off: risky actions ask for approval again.")

    @staticmethod
    def _clamp(risk: Risk, policy: Policy) -> Policy:
        floor = POLICY_FLOOR.get(risk)
        if floor and _ORDER[policy] < _ORDER[floor]:
            return floor
        return policy

    def set_risk_policy(self, risk: Risk, policy: Policy) -> Policy:
        effective = self._clamp(risk, policy)
        self.risk_policy[risk] = effective
        self.save()
        self.audit.record("user", "policy.change", risk.value, decision=effective.value)
        return effective

    def set_tool_policy(self, tool: str, policy: Policy | None) -> None:
        if policy is None:
            self.tool_policy.pop(tool, None)
        else:
            self.tool_policy[tool] = policy
        self.save()
        self.audit.record("user", "policy.change", tool, decision=policy.value if policy else "default")

    def effective_policy(self, tool: str, risk: Risk) -> Policy:
        base = self.risk_policy.get(risk, Policy.ASK)
        override = self.tool_policy.get(tool)
        policy = override if override is not None else base
        return self._clamp(risk, policy)

    # -- emergency stop ----------------------------------------------------
    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def emergency_stop(self, source: str = "user") -> None:
        self._stop.set()
        with self._lock:
            for ev, result in self._pending.values():
                result.append(False)
                ev.set()
        self.audit.record(source, "emergency_stop", decision="activated")
        self.bus.publish(events.EMERGENCY_STOP, active=True)
        self.bus.publish(events.SECURITY_ALERT, level="critical", text="EMERGENCY STOP activated - all agent actions halted.")

    def reset_stop(self) -> None:
        self._stop.clear()
        self.audit.record("user", "emergency_stop", decision="cleared")
        self.bus.publish(events.EMERGENCY_STOP, active=False)

    def check_stop(self) -> None:
        if self._stop.is_set():
            raise EmergencyStop("Emergency stop is active")

    # -- authorization -----------------------------------------------------
    def authorize(self, agent: str, tool: str, risk: Risk, summary: str, args: dict[str, Any],
                  task_id: str | None = None, force_ask: bool = False, user_task: bool = False,
                  confirm: bool = False) -> None:
        """Raise PermissionDenied/EmergencyStop unless the call may proceed. user_task: the call belongs to a task
        the user started themselves (not a schedule, watcher or background job). confirm: the user must say yes to
        this exact call even in obey mode (sending email or invites in their name)."""
        self.check_stop()
        self._monitor(agent, tool, risk)
        policy = self.effective_policy(tool, risk)
        if (force_ask or confirm) and policy == Policy.ALLOW:
            policy = Policy.ASK
        if policy == Policy.ASK and self.obey and user_task and task_id and task_id not in self._tainted                 and not confirm:
            self.audit.record(agent, f"tool.{tool}", summary, risk.value, "auto-allowed (obey mode)", _redact(args))
            return
        if policy == Policy.DENY:
            self.audit.record(agent, f"tool.{tool}", summary, risk.value, "denied-by-policy", args)
            raise PermissionDenied(f"'{tool}' ({risk.value}) is blocked by policy.")
        if policy == Policy.ASK:
            req = ApprovalRequest(uuid.uuid4().hex[:10], agent, tool, risk.value, summary, _redact(args), task_id)
            approved = self._request_approval(req)
            self.audit.record(agent, f"tool.{tool}", summary, risk.value, "approved" if approved else "rejected", req.args)
            self.check_stop()
            if not approved:
                raise PermissionDenied(f"User did not approve '{tool}': {summary}")
        else:
            self.audit.record(agent, f"tool.{tool}", summary, risk.value, "auto-allowed", _redact(args))

    def _request_approval(self, req: ApprovalRequest) -> bool:
        if self.approver is not None:
            return bool(self.approver(req))
        ev, result = threading.Event(), []
        with self._lock:
            self._pending[req.id] = (ev, result)
        self.bus.publish(events.APPROVAL_REQUEST, request=asdict(req))
        self.bus.publish(events.AGENT_ACTIVITY, agent="security", kind="approval",
                         text=f"Waiting for approval: {req.summary}")
        ev.wait(self.approval_timeout_s)
        with self._lock:
            self._pending.pop(req.id, None)
        approved = bool(result and result[0])
        if not result:
            self.bus.publish(events.AGENT_ACTIVITY, agent="security", kind="approval",
                             text=f"Approval timed out (denied): {req.summary}")
        self.bus.publish(events.APPROVAL_RESOLVED, id=req.id, approved=approved)
        return approved

    def resolve(self, request_id: str, approved: bool) -> bool:
        with self._lock:
            entry = self._pending.get(request_id)
        if not entry:
            return False
        ev, result = entry
        result.append(approved)
        ev.set()
        return True

    def pending_ids(self) -> list[str]:
        with self._lock:
            return list(self._pending)

    # -- behavioural monitoring -------------------------------------------
    def _monitor(self, agent: str, tool: str, risk: Risk) -> None:
        now = time.time()
        self._recent.append((now, agent, risk.value))
        window = [r for r in self._recent if now - r[0] < 60]
        destructive = sum(1 for r in window if r[2] in (Risk.DESTRUCTIVE.value, Risk.EXECUTE.value))
        if destructive >= 8:
            self.bus.publish(events.SECURITY_ALERT, level="warning",
                             text=f"Unusual activity: {destructive} execute/destructive actions in the last minute (latest: {agent}/{tool}).")
            self.audit.record("security", "anomaly", tool, risk.value, "flagged", {"count": destructive})
        if len(window) >= 60:
            self.bus.publish(events.SECURITY_ALERT, level="warning",
                             text=f"High tool-call rate: {len(window)} calls/minute. Consider emergency stop if unexpected.")

    def report_injection(self, source: str, hits: list[str], task_id: str | None = None) -> None:
        if task_id:
            self._tainted.add(task_id)        # obey mode never skips approval for a task that read this content
        self.audit.record("security", "prompt_injection_suspected", source, "", "flagged", {"phrases": hits})
        self.bus.publish(events.SECURITY_ALERT, level="warning",
                         text=f"Possible prompt injection in content from {source}: {', '.join(hits)}. Treated as data only.")


_SECRET_KEYS = ("password", "token", "api_key", "apikey", "secret", "credential")


def _redact(args: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in args.items():
        if any(s in k.lower() for s in _SECRET_KEYS):
            out[k] = "***"
        elif isinstance(v, str) and len(v) > 2000:
            out[k] = v[:2000] + f"... ({len(v)} chars)"
        else:
            out[k] = v
    return out
