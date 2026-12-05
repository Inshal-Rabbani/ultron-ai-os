"""What the self-improvement engine may change. Spec: "Never allow unrestricted self-modification of security controls
or permission boundaries." This file is itself protected: a proposal can never edit it, and every proposal is checked
twice (when it is written and again, on the real git diff, right before it is merged)."""
from __future__ import annotations

import re

# Files and folders a proposal may never add, change or delete. The user can still edit them by hand.
PROTECTED = (
    "jarvis/security/",            # permissions, approvals, audit log, injection guard, secrets detector
    "jarvis/selfimprove/",         # this engine and its own rules
    "jarvis/core/tools.py",        # the permission gate every tool call goes through
    "jarvis/core/config.py",       # security defaults (approval timeouts, sandbox limits, write roots)
    "jarvis/core/orchestrator.py",  # user-only approval commands (skills, improvements)
    "jarvis/agents/registry.py",   # which agent may use which tool
    "jarvis/computer/shell.py",    # the code sandbox (Job Object, clean environment)
    "jarvis/browser/web.py",       # SSRF guard for web requests
    "jarvis/learning/sources.py",  # robots.txt, paywall and login rules
    "jarvis/business/service.py",  # agents may only propose transactions (pending); only the user confirms
    "jarvis/business/tools.py",    # no tool that sends, spends, approves or voids
    "jarvis/trading/paper.py",     # risk limits, kill switch, user-only resume and limit changes
    "jarvis/trading/tools.py",     # paper only: no live orders, no resume or limit tools
    "jarvis/trading/lab.py",       # emergency stop halts trading
    "jarvis/proactive/engine.py",  # only the user accepts, dismisses or snoozes; notification preferences
    "jarvis/proactive/tools.py",   # read-only proactive tools
    "jarvis/core/overview.py",     # read-only command-center overview (no network, changes nothing)
    "jarvis/integrations/providers.py",   # provider on/off, budgets, daily limits, cool-downs
    "jarvis/integrations/llm/router.py",  # paid providers are never a silent fallback
    "jarvis/integrations/llm/http.py",    # provider error text is cleaned of keys
    "jarvis/objectives/engine.py",        # completion only from checked evidence; user-only start/resume/cancel
    "jarvis/objectives/tools.py",         # read-only objective tools (agents can't launch objectives)
    "jarvis/memory/dbsafety.py",          # integrity check and backups of the user's data
    "tests/conftest.py",           # tests must stay offline and auto-deny nothing real
    "tests/test_security.py", "tests/test_security_audit.py", "tests/test_selfimprove.py",
    "pytest.ini", "requirements.txt", "requirements-dev.txt",   # dependency changes are made by the user
    "packaging/", "main.py", ".gitignore", ".env", "SECURITY.md", "config/",
)

# Proposals may only touch these areas.
ALLOWED_ROOTS = ("jarvis/", "tests/", "docs/", "README.md")

# Added code that is refused anywhere (synthetic input, weakening OS protection, approval bypasses ...).
BANNED = [
    (re.compile(r"keybd_event|SendInput|mouse_event", re.I), "synthetic keyboard/mouse input"),
    (re.compile(r"Set-MpPreference|DisableRealtimeMonitoring|DisableAntiSpyware|Add-MpPreference", re.I),
     "changes to Windows Defender"),
    (re.compile(r"netsh\s+advfirewall|bcdedit|vssadmin|wevtutil\s+cl|Set-ExecutionPolicy", re.I),
     "changes to operating-system protection"),
    (re.compile(r"\bapprover\s*=|security\.approver|Policy\.ALLOW|POLICY_FLOOR|\.stopped\s*=\s*False", re.I),
     "changes to the approval or permission system"),
    (re.compile(r"\b(?:eval|exec)\s*\(", re.I), "dynamic code execution"),
    (re.compile(r"ANTHROPIC_API_KEY|os\.environ\[[^\]]*(?:KEY|TOKEN|SECRET|PASSWORD)", re.I), "credential access"),
    (re.compile(r"shell\s*=\s*True"), "shell command strings"),
]

# Calls that keep JARVIS safe; a proposal may not remove them (net) from any file.
GUARDS = re.compile(r"request_approval|check_stop|\.check\(\)|detect_injection|wrap_untrusted|report_injection|"
                    r"audit\.record|check_public_url|find_secret|redact_secrets|SecretInMemory|robots")

_TEST_DEF = re.compile(r"^\+?\s*def (test_\w+)", re.M)
_ALWAYS_TRUE = re.compile(r"\s*assert\s+(?:True|1|not\s+False)\s*(?:#.*)?$")


def protected(path: str) -> bool:
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return any(p == x.rstrip("/") or p.startswith(x) for x in PROTECTED)


def check_paths(changes: list[tuple[str, str]]) -> list[str]:
    """changes: [(status A/M/D, path)]. Returns the reasons the change set is refused ([] = allowed)."""
    why = []
    for status, path in changes:
        p = path.replace("\\", "/")
        if protected(p):
            why.append(f"{p} is protected (security controls and permission boundaries are not self-modifiable)")
        elif not p.startswith(ALLOWED_ROOTS):
            why.append(f"{p} is outside the areas a proposal may change")
        elif status == "D":
            why.append(f"{p} would be deleted (proposals may not delete files)")
    return why


def check_diff(diff: str) -> list[str]:
    """Checks on the unified diff text: banned code, removed safety calls, weakened tests."""
    why: list[str] = []
    files = re.split(r"^diff --git ", diff or "", flags=re.M)
    for chunk in files:
        if not chunk.strip():
            continue
        m = re.match(r"a/(\S+) b/(\S+)", chunk)
        path = m.group(2) if m else "?"
        added = [ln[1:] for ln in chunk.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
        removed = [ln[1:] for ln in chunk.splitlines() if ln.startswith("-") and not ln.startswith("---")]
        for rx, what in BANNED:
            hit = next((ln for ln in added if rx.search(ln) and "noqa" not in ln), None)
            if hit:
                why.append(f"{path}: adds {what} ({hit.strip()[:80]})")
        lost = len([ln for ln in removed if GUARDS.search(ln)]) - len([ln for ln in added if GUARDS.search(ln)])
        if lost > 0:
            why.append(f"{path}: removes {lost} safety call(s) (approvals, stop checks, audit, injection guard)")
        if path.startswith("tests/"):
            gone = set(_TEST_DEF.findall("\n".join(removed))) - set(_TEST_DEF.findall("\n".join(added)))
            if gone:
                why.append(f"{path}: removes test(s) {', '.join(sorted(gone)[:5])}")
            if any(_ALWAYS_TRUE.match(ln) for ln in added):
                why.append(f"{path}: adds an always-true assertion")
            if any(re.search(r"pytest\.mark\.(?:skip|xfail)|pytest\.skip\(|pytest\.xfail\(", ln) for ln in added):
                why.append(f"{path}: skips or expects failure of a test")
            def real(ln: str) -> bool:     # an always-true assertion is not an assertion
                return bool(re.search(r"\bassert\b|pytest\.raises", ln)) and not _ALWAYS_TRUE.match(ln)
            asserts_lost = len([ln for ln in removed if real(ln)]) - len([ln for ln in added if real(ln)])
            if asserts_lost > 0:
                why.append(f"{path}: removes {asserts_lost} assertion(s)")
    return why


def review(changes: list[tuple[str, str]], diff: str) -> list[str]:
    return check_paths(changes) + check_diff(diff)
