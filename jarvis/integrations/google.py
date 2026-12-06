"""Google account (2.18): Gmail and Google Calendar through Google's own REST APIs.

Setup (once, by the user): a Google Cloud project with the Gmail API and Google Calendar API enabled and an OAuth
client of type "Desktop app". Its downloaded client_secret_*.json is imported ("connect google"): the client id and
secret go to Windows Credential Manager (GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET). Signing in opens Google's own page
in the browser; the user grants access there. The refresh token is kept in Credential Manager (GOOGLE_REFRESH_TOKEN);
access tokens live only in memory. Nothing here logs or returns a token.

Scopes: gmail.modify (read, draft, send, label, trash; no permanent deletion) and calendar.events.
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import logging
import os
import secrets
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import httpx

from jarvis.security import credentials

log = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
CALENDAR = "https://www.googleapis.com/calendar/v3"
SCOPES = ["https://www.googleapis.com/auth/gmail.modify", "https://www.googleapis.com/auth/calendar.events"]
CLIENT_ID, CLIENT_SECRET, REFRESH = "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN"
SETUP_HELP = ("To connect Gmail and Calendar (one-time, free): 1) open console.cloud.google.com, create a project; "
              "2) enable 'Gmail API' and 'Google Calendar API'; 3) OAuth consent screen: External, add your own "
              "address as a test user; 4) Credentials > Create credentials > OAuth client ID > Desktop app > "
              "Download JSON; 5) say 'connect google' (I pick up the client_secret file from Downloads) and approve "
              "access on Google's page.")

TRANSPORT: httpx.BaseTransport | None = None      # tests put a MockTransport here; never real Google in tests


class GoogleError(Exception):
    def __init__(self, message: str, kind: str = "error"):
        super().__init__(message)
        self.kind = kind          # not_connected | auth | scope | api_disabled | not_found | rate_limit | error


def _client(timeout: float = 30) -> httpx.Client:
    return httpx.Client(timeout=timeout, transport=TRANSPORT) if TRANSPORT else httpx.Client(timeout=timeout)


# ---- client secret import -------------------------------------------------------------------------------------------
def find_client_file(hint: str = "") -> Path | None:
    if hint:
        p = Path(os.path.expandvars(os.path.expanduser(hint.strip().strip('"'))))
        return p if p.is_file() else None
    downloads = Path.home() / "Downloads"
    files = sorted(downloads.glob("client_secret*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
    return files[0] if files else None


def import_client_file(path: Path) -> str:
    """Read a downloaded OAuth client JSON and store id + secret in Credential Manager. Returns the client id's
    public prefix for confirmation."""
    data = json.loads(path.read_text(encoding="utf-8"))
    block = data.get("installed") or data.get("web") or {}
    cid, secret = block.get("client_id", ""), block.get("client_secret", "")
    if not cid.endswith(".apps.googleusercontent.com") or not secret:
        raise ValueError("That file isn't a Google OAuth client (expected client_id and client_secret).")
    if "installed" not in data:
        raise ValueError("That OAuth client is a 'Web application'; create one of type 'Desktop app' instead.")
    credentials.set(CLIENT_ID, cid)
    credentials.set(CLIENT_SECRET, secret)
    return cid.split("-")[0]


def configured() -> bool:
    return credentials.has(CLIENT_ID) and credentials.has(CLIENT_SECRET)


def connected() -> bool:
    return configured() and credentials.has(REFRESH)


# ---- sign-in (installed-app loopback flow with PKCE) ------------------------------------------------------------------
def _pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def auth_url(redirect: str, state: str, challenge: str) -> str:
    q = {"client_id": credentials.get(CLIENT_ID), "redirect_uri": redirect, "response_type": "code",
         "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent", "state": state,
         "code_challenge": challenge, "code_challenge_method": "S256"}
    return AUTH_URL + "?" + urllib.parse.urlencode(q)


def sign_in(open_browser=None, timeout: float = 300, check_stop=None) -> str:
    """Run Google's consent page in the browser and keep the refresh token. Returns the account's address."""
    if not configured():
        raise GoogleError("Google isn't set up yet. " + SETUP_HELP, "not_connected")
    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(16)
    got: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
            if q.get("state") == state and ("code" in q or "error" in q):
                got.update(q)
                body = ("<html><body style='font-family:Segoe UI;background:#0b0b0b;color:#ff4040;text-align:center;"
                        "padding-top:80px'><h2>ULTRON is connected to your Google account.</h2><p>You can close this "
                        "tab.</p></body></html>") if "code" in q else "<html><body>Access was not granted.</body></html>"
            else:
                body = "<html><body>Unexpected request.</body></html>"
            data = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):   # the URL holds the one-time code: keep it out of logs
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 0.5
    redirect = f"http://127.0.0.1:{server.server_address[1]}"
    url = auth_url(redirect, state, challenge)
    try:
        (open_browser or _open)(url)
        deadline = time.time() + timeout
        while not got and time.time() < deadline:
            if check_stop:
                check_stop()
            server.handle_request()
    finally:
        server.server_close()
    if not got:
        raise GoogleError("Google sign-in timed out (no answer from the browser within 5 minutes).", "auth")
    if "error" in got:
        raise GoogleError(f"Google sign-in was not completed ({got['error']}).", "auth")
    with _client() as c:
        r = c.post(TOKEN_URL, data={"code": got["code"], "client_id": credentials.get(CLIENT_ID),
                                     "client_secret": credentials.get(CLIENT_SECRET), "redirect_uri": redirect,
                                     "grant_type": "authorization_code", "code_verifier": verifier})
    if r.status_code != 200:
        raise GoogleError(f"Google refused the sign-in code ({r.status_code}: {_err(r)}).", "auth")
    tok = r.json()
    if not tok.get("refresh_token"):
        raise GoogleError("Google didn't return a long-term token; remove ULTRON's access at "
                          "myaccount.google.com/permissions and connect again.", "auth")
    credentials.set(REFRESH, tok["refresh_token"])
    _cache.update(token=tok.get("access_token", ""), expires=time.time() + int(tok.get("expires_in", 3000)) - 60)
    granted = set((tok.get("scope") or "").split())
    missing = [s.rsplit("/", 1)[-1] for s in SCOPES if granted and s not in granted]
    profile = api("GET", f"{GMAIL}/profile") if not missing or "gmail.modify" not in missing else {}
    email = profile.get("emailAddress", "") if isinstance(profile, dict) else ""
    if missing:
        raise GoogleError(f"Connected, but these permissions weren't granted: {', '.join(missing)}. Connect again and "
                          "tick every box on Google's page.", "scope")
    return email


def _open(url: str) -> None:
    import webbrowser

    webbrowser.open(url)


def disconnect() -> bool:
    tok = credentials.get(REFRESH)
    if tok:
        try:
            with _client(15) as c:
                c.post(REVOKE_URL, data={"token": tok})
        except httpx.HTTPError:
            pass
    _cache.update(token="", expires=0)
    return credentials.delete(REFRESH)


# ---- calls ----------------------------------------------------------------------------------------------------------
_cache: dict[str, Any] = {"token": "", "expires": 0.0}
_lock = threading.Lock()


def _err(r: httpx.Response) -> str:
    try:
        j = r.json()
        e = j.get("error")
        if isinstance(e, dict):
            return str(e.get("message") or e.get("status") or e)[:300]
        return str(j.get("error_description") or e or r.text)[:300]
    except ValueError:
        return r.text[:300]


def access_token() -> str:
    with _lock:
        if _cache["token"] and time.time() < _cache["expires"]:
            return _cache["token"]
        if not connected():
            raise GoogleError("Gmail and Calendar aren't connected. " + SETUP_HELP, "not_connected")
        with _client() as c:
            r = c.post(TOKEN_URL, data={"client_id": credentials.get(CLIENT_ID),
                                         "client_secret": credentials.get(CLIENT_SECRET),
                                         "refresh_token": credentials.get(REFRESH), "grant_type": "refresh_token"})
        if r.status_code != 200:
            msg = _err(r)
            if "invalid_grant" in r.text:
                raise GoogleError("Google sign-in has expired or was revoked (testing-mode apps expire after 7 days). "
                                  "Say 'connect google' to sign in again.", "auth")
            raise GoogleError(f"Couldn't refresh the Google sign-in ({r.status_code}: {msg}).", "auth")
        tok = r.json()
        _cache.update(token=tok["access_token"], expires=time.time() + int(tok.get("expires_in", 3000)) - 60)
        return _cache["token"]


def api(method: str, url: str, params: dict | None = None, body: Any = None, raw: bool = False) -> Any:
    for attempt in (1, 2):
        headers = {"Authorization": f"Bearer {access_token()}"}
        with _client() as c:
            r = c.request(method, url, params=params, json=body, headers=headers)
        if r.status_code == 401 and attempt == 1:
            _cache.update(token="", expires=0)
            continue
        break
    if r.status_code in (200, 201):
        return r.content if raw else (r.json() if r.content else {})
    if r.status_code == 204:
        return {}
    msg = _err(r)
    if r.status_code == 403 and ("has not been used" in msg or "is disabled" in msg or "SERVICE_DISABLED" in r.text):
        api_name = "Gmail API" if "gmail" in url else "Google Calendar API"
        raise GoogleError(f"The {api_name} is turned off in your Google Cloud project; enable it at "
                          "console.cloud.google.com/apis/library and try again.", "api_disabled")
    if r.status_code == 403 and "insufficient" in msg.lower():
        raise GoogleError("ULTRON wasn't given that permission; say 'connect google' and tick every box.", "scope")
    if r.status_code == 404:
        raise GoogleError("Not found (it may have been deleted).", "not_found")
    if r.status_code == 429:
        raise GoogleError("Google says too many requests; try again in a minute.", "rate_limit")
    raise GoogleError(f"Google error {r.status_code}: {msg}")
