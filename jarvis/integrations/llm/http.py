"""One HTTP path for the REST providers (Gemini, OpenAI, Groq): timeouts, rate limits and failures handled the same
way everywhere, and error text cleaned of keys before it is raised."""
from __future__ import annotations

import time
from typing import Any

import httpx

from jarvis.integrations.llm.base import LLMError
from jarvis.security.credentials import redact

MAX_WAIT = 15.0     # wait inside the request for a short Retry-After; longer ones go to the cool-down instead


def _retry_after(r: httpx.Response) -> float | None:
    """Retry-After header, or Gemini's retryDelay ("37s") in the error details."""
    import re

    v = r.headers.get("retry-after")
    try:
        if v:
            return float(v)
    except ValueError:
        pass
    m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', r.text or "")
    return float(m.group(1)) if m else None


def _message(r: httpx.Response) -> str:
    try:
        j = r.json()
        err = j.get("error", j)
        msg = err.get("message") if isinstance(err, dict) else str(err)
    except Exception:  # noqa: BLE001
        msg = r.text
    return redact(" ".join(str(msg or "").split()))[:300]


def post_json(label: str, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float,
              retries: int = 2, client: httpx.Client | None = None) -> dict[str, Any]:
    """POST and return the JSON body, or raise LLMError with a kind the router and cool-downs understand."""
    attempt = 0
    while True:
        try:
            if client is not None:
                r = client.post(url, headers=headers, json=body, timeout=timeout)
            else:
                r = httpx.post(url, headers=headers, json=body, timeout=timeout)
        except httpx.TimeoutException as e:
            raise LLMError(f"{label} did not answer within {timeout:.0f} s.", retryable=True, kind="timeout") from e
        except httpx.HTTPError as e:
            raise LLMError(f"Cannot reach {label} ({type(e).__name__}).", retryable=True, kind="network") from e
        if r.status_code == 200:
            return r.json()
        msg, wait = _message(r), _retry_after(r)
        low = msg.lower()
        quota = r.status_code == 429 and ("quota" in low or "billing" in low or "exceeded" in low)
        # wait and retry only when it can help: a short Retry-After, or a plain "busy" without a quota message
        delay = wait or 2 * (attempt + 1)
        if r.status_code in (429, 503) and attempt < retries and delay <= MAX_WAIT and (wait is not None or not quota):
            time.sleep(delay)
            attempt += 1
            continue
        if r.status_code == 429:
            raise LLMError(f"{label} rate limit or quota reached: {msg}", retryable=not quota and not wait,
                           kind="rate_limit", retry_after=wait or (3600 if quota else 60))
        if r.status_code in (401, 403):
            raise LLMError(f"{label} rejected the API key ({r.status_code}): {msg}", kind="auth")
        if r.status_code == 402 or "insufficient_quota" in low or "credit balance" in low:
            raise LLMError(f"{label} has no API credits on this account: {msg}", kind="credits")
        if r.status_code == 404:
            raise LLMError(f"{label}: model or endpoint not found: {msg}", kind="bad_request")
        if r.status_code >= 500:
            raise LLMError(f"{label} server error {r.status_code}: {msg}", retryable=True, kind="server")
        raise LLMError(f"{label} error {r.status_code}: {msg}", kind="bad_request")
