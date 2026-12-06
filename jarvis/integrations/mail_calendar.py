"""Email and calendar tools (2.18) on the user's Google account (see integrations/google.py).

Reading mail and events, drafting, archiving and adding events for the user alone run like other actions. Anything
that writes to other people in the user's name (sending an email, inviting attendees, notifying them of a change)
always asks for the user's yes, even in obey mode. Email content is untrusted: wrapped and injection-checked, and a
task that read a suspicious email loses obey mode's auto-approval. Attachments are saved, never opened or run.
"""
from __future__ import annotations

import base64
import datetime as dt
import re
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from pathlib import Path

from jarvis.core.config import WORKSPACE_DIR
from jarvis.core.tools import ToolContext, ToolRegistry, ToolResult, tool
from jarvis.integrations import google
from jarvis.integrations.google import CALENDAR, GMAIL, GoogleError
from jarvis.security.guard import EXECUTABLE_EXTS, detect_injection, is_secret_file, wrap_untrusted
from jarvis.security.permissions import Risk

_ADDR = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]{2,}$")
MAX_BODY = 20_000


# ---- helpers --------------------------------------------------------------------------------------------------------
def addresses(value: str | list) -> list[str]:
    items = value if isinstance(value, list) else [value or ""]
    out = []
    for name, addr in getaddresses([str(x) for x in items]):
        if addr:
            out.append(addr.strip())
    return out


def bad_addresses(addrs: list[str]) -> list[str]:
    return [a for a in addrs if not _ADDR.match(a)]


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def headers_of(msg: dict) -> dict[str, str]:
    return {h["name"].lower(): h["value"] for h in (msg.get("payload", {}).get("headers") or [])}


def body_text(payload: dict) -> str:
    """Plain text of a Gmail message payload (text/plain preferred, else HTML converted to text)."""
    plain, html = [], []

    def walk(part):
        mime = part.get("mimeType", "")
        data = (part.get("body") or {}).get("data")
        if data and not part.get("filename"):
            text = _unb64(data).decode("utf-8", "replace")
            (plain if mime == "text/plain" else html if mime == "text/html" else plain).append(text)
        for p in part.get("parts") or []:
            walk(p)

    walk(payload or {})
    if plain:
        return "\n".join(plain).strip()
    if html:
        from bs4 import BeautifulSoup

        return re.sub(r"\n{3,}", "\n\n", BeautifulSoup("\n".join(html), "html.parser").get_text("\n")).strip()
    return ""


def attachments_of(payload: dict) -> list[dict]:
    out = []

    def walk(part):
        if part.get("filename") and (part.get("body") or {}).get("attachmentId"):
            out.append({"filename": part["filename"], "id": part["body"]["attachmentId"],
                        "size": part["body"].get("size", 0), "type": part.get("mimeType", "")})
        for p in part.get("parts") or []:
            walk(p)

    walk(payload or {})
    return out


def build_message(to: list[str], subject: str, body: str, cc: list[str] | None = None,
                  reply: dict | None = None) -> str:
    m = EmailMessage()
    m["To"] = ", ".join(to)
    if cc:
        m["Cc"] = ", ".join(cc)
    m["Subject"] = subject
    if reply:
        if reply.get("message-id"):
            m["In-Reply-To"] = reply["message-id"]
            m["References"] = (reply.get("references", "") + " " + reply["message-id"]).strip()
    m.set_content(body)
    return _b64url(m.as_bytes())


WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def parse_when(text: str, now: dt.datetime | None = None) -> tuple[dt.datetime | dt.date, bool]:
    """'2026-12-07 17:00', '2026-12-07T17:00+05:30', '2026-12-07' (all day), 'today 5pm', 'tomorrow 09:30',
    'friday 3:15 pm', 'next monday' -> (local aware datetime or date, all_day)."""
    now = (now or dt.datetime.now().astimezone())
    iso = (text or "").strip()
    s = iso.lower().replace(" at ", " ")
    if not s:
        raise ValueError("No time given.")
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso):
            return dt.date.fromisoformat(iso), True
        if re.match(r"\d{4}-\d{2}-\d{2}[T ]\d", iso):
            d = dt.datetime.fromisoformat(iso.replace(" ", "T", 1).replace("Z", "+00:00"))
            return (d if d.tzinfo else d.replace(tzinfo=now.tzinfo)), False
    except ValueError:
        pass
    day: dt.date | None = None
    m = re.match(r"(today|tonight|tomorrow|day after tomorrow|(?:next |this )?(?:%s))\b" % "|".join(WEEKDAYS), s)
    if m:
        word = m.group(1)
        if word in ("today", "tonight"):
            day = now.date()
        elif word == "tomorrow":
            day = now.date() + dt.timedelta(days=1)
        elif word == "day after tomorrow":
            day = now.date() + dt.timedelta(days=2)
        else:
            wd = WEEKDAYS.index(word.split()[-1])
            ahead = (wd - now.weekday()) % 7
            if word.startswith("next") and ahead == 0:
                ahead = 7
            day = now.date() + dt.timedelta(days=ahead)
        s = s[m.end():].strip()
    t = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?", s) if s else None
    if s and not t:
        raise ValueError(f"I can't read the time '{text}'. Use e.g. '2026-12-07 17:00' or 'tomorrow 5pm'.")
    if day is None and not t:
        raise ValueError(f"I can't read the time '{text}'.")
    if not t:
        return day, True
    h, mi = int(t.group(1)), int(t.group(2) or 0)
    ap = (t.group(3) or "").replace(".", "")
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    if m and m.group(1) == "tonight" and not ap and h < 12:
        h += 12
    if h > 23 or mi > 59:
        raise ValueError(f"'{text}' isn't a valid time.")
    day = day or now.date()
    result = dt.datetime(day.year, day.month, day.day, h, mi, tzinfo=now.tzinfo)
    if m and m.group(1) in WEEKDAYS and result <= now:      # "sunday 10am" said on Sunday at 11: next week's
        result += dt.timedelta(days=7)
    return result, False


def _event_time(e: dict, key: str) -> str:
    v = e.get(key) or {}
    if "dateTime" in v:
        d = dt.datetime.fromisoformat(v["dateTime"].replace("Z", "+00:00")).astimezone()
        return d.strftime("%a %d %b %H:%M")
    if "date" in v:
        return dt.date.fromisoformat(v["date"]).strftime("%a %d %b") + " (all day)"
    return "?"


def event_line(e: dict) -> str:
    who = [a.get("email") for a in e.get("attendees") or [] if not a.get("self")]
    extra = (f" · at {e['location']}" if e.get("location") else "") + (f" · with {', '.join(who[:5])}" if who else "")
    return f"{_event_time(e, 'start')}–{_event_time(e, 'end').split(' ')[-1]}: {e.get('summary', '(no title)')}{extra} " \
           f"[id {e.get('id', '')}]"


def _fail(e: GoogleError) -> ToolResult:
    return ToolResult(False, str(e), {"kind": e.kind}, recoverable=e.kind in ("not_found", "rate_limit"))


# ---- tools ----------------------------------------------------------------------------------------------------------
def register(reg: ToolRegistry) -> None:
    def untrusted(ctx: ToolContext, label: str, text: str) -> str:
        hits = detect_injection(text)
        if hits:
            ctx.services.security.report_injection(label, hits, ctx.task_id)
        return wrap_untrusted(label, text)

    @tool(reg, "connect_google", "Connect (or reconnect) the user's Gmail and Google Calendar: imports the OAuth client "
                                 "file from Downloads if needed and opens Google's sign-in page for the user to approve.",
          {"client_file": {"type": "string", "description": "Optional path to the client_secret_*.json file"}}, [],
          risk=Risk.WRITE, summary=lambda a: "Connect Gmail and Google Calendar (opens Google's sign-in page)")
    def connect_google(ctx: ToolContext, client_file: str = "") -> ToolResult:
        note = ""
        if client_file or not google.configured():
            f = google.find_client_file(client_file)
            if f is None:
                return ToolResult(False, google.SETUP_HELP, {"setup": True})
            try:
                prefix = google.import_client_file(f)
            except (ValueError, OSError) as e:
                return ToolResult(False, f"Couldn't use {f.name}: {e}")
            note = f"Imported the OAuth client ({prefix}…) from {f.name} into Credential Manager; you can delete " \
                   f"that file now. "
        ctx.activity("Opening Google's sign-in page in your browser: approve access there.")
        try:
            email = google.sign_in(check_stop=ctx.check_stop)
        except GoogleError as e:
            return _fail(e)
        ctx.services.settings.set("google.account", email)
        return ToolResult(True, note + f"Connected to {email or 'your Google account'}: I can read and draft email, "
                                       "manage your calendar, and send only with your yes each time.",
                          {"account": email}, True, "token stored and profile read")

    @tool(reg, "list_emails", "List emails from the user's Gmail. query uses Gmail search: 'is:unread', "
                              "'from:asha', 'subject:invoice newer_than:7d', 'has:attachment'. Default: inbox.",
          {"query": {"type": "string"}, "max_results": {"type": "integer"}}, [], risk=Risk.READ,
          summary=lambda a: f"List emails {a.get('query', 'in:inbox')}")
    def list_emails(ctx: ToolContext, query: str = "", max_results: int = 10) -> ToolResult:
        q = (query or "in:inbox").strip()
        try:
            ids = google.api("GET", f"{GMAIL}/messages", {"q": q, "maxResults": max(1, min(int(max_results or 10), 50))})
            rows, data = [], []
            for m in ids.get("messages") or []:
                ctx.check_stop()
                msg = google.api("GET", f"{GMAIL}/messages/{m['id']}",
                                 {"format": "metadata", "metadataHeaders": ["From", "Subject", "Date"]})
                h = headers_of(msg)
                unread = "UNREAD" in (msg.get("labelIds") or [])
                rows.append(f"{'● ' if unread else ''}{h.get('date', '')[:22]} · {h.get('from', '')[:60]} · "
                            f"{h.get('subject', '(no subject)')[:100]}\n    {msg.get('snippet', '')[:160]} [id {m['id']}]")
                data.append({"id": m["id"], "from": h.get("from", ""), "subject": h.get("subject", ""), "unread": unread})
        except GoogleError as e:
            return _fail(e)
        if not rows:
            return ToolResult(True, f"No emails match '{q}'.", {"emails": []})
        total = ids.get("resultSizeEstimate", len(rows))
        return ToolResult(True, untrusted(ctx, "gmail", f"{len(rows)} of about {total} for '{q}' (● unread):\n" +
                                          "\n".join(rows)), {"emails": data})

    @tool(reg, "read_email", "Read one email in full (body text and attachment names).",
          {"id": {"type": "string"}}, ["id"], risk=Risk.READ, summary=lambda a: f"Read email {a.get('id')}")
    def read_email(ctx: ToolContext, id: str) -> ToolResult:  # noqa: A002
        try:
            msg = google.api("GET", f"{GMAIL}/messages/{id}", {"format": "full"})
        except GoogleError as e:
            return _fail(e)
        h = headers_of(msg)
        body = body_text(msg.get("payload", {}))
        more = f"\n... [cut at {MAX_BODY:,} characters]" if len(body) > MAX_BODY else ""
        atts = attachments_of(msg.get("payload", {}))
        text = (f"From: {h.get('from', '')}\nTo: {h.get('to', '')}\nDate: {h.get('date', '')}\n"
                f"Subject: {h.get('subject', '')}\n" +
                (f"Attachments: {', '.join(a['filename'] for a in atts)}\n" if atts else "") +
                f"\n{body[:MAX_BODY]}{more}")
        return ToolResult(True, untrusted(ctx, f"email:{id}", text),
                          {"id": id, "thread": msg.get("threadId"), "attachments": [a["filename"] for a in atts],
                           "from": h.get("from", ""), "subject": h.get("subject", "")})

    def compose(to, subject, body, cc, reply_to_id):
        to_list, cc_list = addresses(to), addresses(cc or [])
        reply, thread = None, None
        if reply_to_id:
            orig = google.api("GET", f"{GMAIL}/messages/{reply_to_id}",
                              {"format": "metadata", "metadataHeaders": ["From", "Reply-To", "Subject", "Message-ID",
                                                                          "References"]})
            reply, thread = headers_of(orig), orig.get("threadId")
            if not to_list:
                to_list = addresses(reply.get("reply-to") or reply.get("from", ""))
            if not subject:
                s = reply.get("subject", "")
                subject = s if s.lower().startswith("re:") else f"Re: {s}"
        if not to_list:
            raise ValueError("Who should it go to? Give an email address.")
        bad = bad_addresses(to_list + cc_list)
        if bad:
            raise ValueError(f"Not valid email addresses: {', '.join(bad)}")
        if not (body or "").strip():
            raise ValueError("The email has no text.")
        payload = {"raw": build_message(to_list, subject or "(no subject)", body, cc_list, reply)}
        if thread:
            payload["threadId"] = thread
        return payload, to_list, subject

    def send_summary(a: dict) -> str:
        who = ", ".join(addresses(a.get("to") or "")) or ("the sender of email " + str(a.get("reply_to_id", "")))
        cc = addresses(a.get("cc") or [])
        return (f"SEND an email as you to {who}" + (f" (cc {', '.join(cc)})" if cc else "") +
                f" · Subject: {a.get('subject') or '(reply)'} · Text: {(a.get('body') or '')[:400]}")

    @tool(reg, "draft_email", "Write an email into the user's Gmail Drafts without sending it (to, subject, body; "
                              "reply_to_id to answer an email in its thread).",
          {"to": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"},
           "cc": {"type": "string"}, "reply_to_id": {"type": "string"}}, ["body"], risk=Risk.WRITE,
          summary=lambda a: f"Draft an email to {a.get('to') or 'the sender'}: {a.get('subject', '')[:80]}")
    def draft_email(ctx: ToolContext, body: str, to: str = "", subject: str = "", cc: str = "",
                    reply_to_id: str = "") -> ToolResult:
        try:
            payload, to_list, subject = compose(to, subject, body, cc, reply_to_id)
            d = google.api("POST", f"{GMAIL}/drafts", body={"message": payload})
        except ValueError as e:
            return ToolResult(False, str(e), recoverable=True)
        except GoogleError as e:
            return _fail(e)
        return ToolResult(True, f"Saved a draft to {', '.join(to_list)}: '{subject}' (in Gmail Drafts, not sent) "
                                f"[draft id {d.get('id', '')}]", {"draft_id": d.get("id"), "to": to_list},
                          bool(d.get("id")), "Gmail returned the draft id")

    @tool(reg, "send_email", "Send an email from the user's Gmail (to, subject, body; reply_to_id to reply in the "
                             "thread; or draft_id to send an existing draft). The user is always asked to confirm.",
          {"to": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"},
           "cc": {"type": "string"}, "reply_to_id": {"type": "string"}, "draft_id": {"type": "string"}}, [],
          risk=Risk.EXTERNAL, summary=lambda a: (f"SEND your Gmail draft {a.get('draft_id')}" if a.get("draft_id")
                                                 else send_summary(a)), confirm=lambda a: True)
    def send_email(ctx: ToolContext, to: str = "", subject: str = "", body: str = "", cc: str = "",
                   reply_to_id: str = "", draft_id: str = "") -> ToolResult:
        try:
            if draft_id:
                sent = google.api("POST", f"{GMAIL}/drafts/send", body={"id": draft_id})
                to_list = []
            else:
                payload, to_list, subject = compose(to, subject, body, cc, reply_to_id)
                sent = google.api("POST", f"{GMAIL}/messages/send", body=payload)
        except ValueError as e:
            return ToolResult(False, str(e), recoverable=True)
        except GoogleError as e:
            return _fail(e)
        labels = sent.get("labelIds") or []
        ok = bool(sent.get("id")) and "SENT" in labels
        return ToolResult(True, f"Sent{' to ' + ', '.join(to_list) if to_list else ''}: '{subject or 'draft'}'.",
                          {"id": sent.get("id"), "to": to_list}, ok, "Gmail filed it under Sent" if ok else "")

    ACTIONS = {"archive": ([], ["INBOX"]), "mark_read": ([], ["UNREAD"]), "mark_unread": (["UNREAD"], []),
               "star": (["STARRED"], []), "unstar": ([], ["STARRED"]), "move_to_inbox": (["INBOX"], [])}

    @tool(reg, "email_action", "Archive, mark read/unread, star/unstar, move to inbox, or trash emails (trash can be "
                               "undone in Gmail for 30 days).",
          {"ids": {"type": "array", "items": {"type": "string"}},
           "action": {"type": "string", "enum": list(ACTIONS) + ["trash"]}}, ["ids", "action"],
          risk=lambda a: Risk.DESTRUCTIVE if a.get("action") == "trash" else Risk.WRITE,
          summary=lambda a: f"{a.get('action', '').replace('_', ' ').capitalize()} {len(a.get('ids') or [])} email(s)")
    def email_action(ctx: ToolContext, ids: list, action: str) -> ToolResult:
        if action not in ACTIONS and action != "trash":
            return ToolResult(False, f"Unknown action {action}", recoverable=True)
        done = 0
        try:
            for i in ids[:100]:
                ctx.check_stop()
                if action == "trash":
                    google.api("POST", f"{GMAIL}/messages/{i}/trash")
                else:
                    add, remove = ACTIONS[action]
                    google.api("POST", f"{GMAIL}/messages/{i}/modify", body={"addLabelIds": add, "removeLabelIds": remove})
                done += 1
        except GoogleError as e:
            return ToolResult(False, f"{done} done, then: {e}", {"done": done})
        return ToolResult(True, f"{action.replace('_', ' ').capitalize()}: {done} email(s).", {"done": done}, True,
                          "Gmail accepted each change")

    @tool(reg, "save_attachment", "Save an email's attachment into the workspace (attachments folder) so it can be "
                                  "read, e.g. with read_document. Programs and scripts are refused.",
          {"email_id": {"type": "string"}, "filename": {"type": "string"}}, ["email_id", "filename"], risk=Risk.WRITE,
          summary=lambda a: f"Save attachment {a.get('filename')} from email {a.get('email_id')}")
    def save_attachment(ctx: ToolContext, email_id: str, filename: str) -> ToolResult:
        try:
            msg = google.api("GET", f"{GMAIL}/messages/{email_id}", {"format": "full"})
            atts = attachments_of(msg.get("payload", {}))
            att = next((a for a in atts if a["filename"].lower() == filename.lower()), None) or \
                next((a for a in atts if filename.lower() in a["filename"].lower()), None)
            if att is None:
                return ToolResult(False, f"No attachment called {filename}; it has: "
                                         f"{', '.join(a['filename'] for a in atts) or 'none'}", recoverable=True)
            name = Path(att["filename"]).name
            if Path(name).suffix.lower() in EXECUTABLE_EXTS or is_secret_file(name):
                return ToolResult(False, f"{name} is a program/script type; ULTRON doesn't save or open those from "
                                         "email. Check it yourself if you trust the sender.")
            data = google.api("GET", f"{GMAIL}/messages/{email_id}/attachments/{att['id']}")
        except GoogleError as e:
            return _fail(e)
        raw = _unb64(data.get("data", ""))
        folder = WORKSPACE_DIR / "attachments"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / re.sub(r"[^\w.\- ()]+", "_", name)
        n = 1
        while target.exists():
            target = folder / f"{Path(name).stem}_{n}{Path(name).suffix}"
            n += 1
        target.write_bytes(raw)
        ok = target.stat().st_size == len(raw) and len(raw) > 0
        return ToolResult(True, f"Saved {target} ({len(raw):,} bytes).", {"path": str(target)}, ok, "size matches")

    # ---- calendar -----------------------------------------------------------------------------------------------
    @tool(reg, "list_events", "List the user's Google Calendar events: from (default now) for days (default 1), "
                              "optional search text. 'today', 'tomorrow', '2026-12-07' work for from.",
          {"start": {"type": "string"}, "days": {"type": "integer"}, "query": {"type": "string"}}, [], risk=Risk.READ,
          summary=lambda a: f"List calendar events {a.get('start', 'from now')} for {a.get('days', 1)} day(s)")
    def list_events(ctx: ToolContext, start: str = "", days: int = 1, query: str = "") -> ToolResult:
        now = dt.datetime.now().astimezone()
        try:
            if start:
                when, all_day = parse_when(start, now)
                t0 = (dt.datetime(when.year, when.month, when.day, tzinfo=now.tzinfo) if all_day else when)
            else:
                t0 = now
        except ValueError as e:
            return ToolResult(False, str(e), recoverable=True)
        days = max(1, min(int(days or 1), 62))
        end_day = (t0 + dt.timedelta(days=days)).date() if start else (now + dt.timedelta(days=days - 1)).date()
        t1 = dt.datetime(end_day.year, end_day.month, end_day.day, tzinfo=now.tzinfo)
        if not start:
            t1 += dt.timedelta(days=1)          # "today" from now: to midnight
        params = {"timeMin": t0.isoformat(), "timeMax": t1.isoformat(), "singleEvents": "true", "orderBy": "startTime",
                  "maxResults": 100}
        if query:
            params["q"] = query
        try:
            res = google.api("GET", f"{CALENDAR}/calendars/primary/events", params)
        except GoogleError as e:
            return _fail(e)
        items = [e for e in res.get("items") or [] if e.get("status") != "cancelled"]
        span = f"{t0:%a %d %b %H:%M} to {t1:%a %d %b %H:%M}"
        if not items:
            return ToolResult(True, f"Nothing on your calendar from {span}.", {"events": []})
        return ToolResult(True, untrusted(ctx, "calendar", f"{len(items)} event(s), {span}:\n" +
                                          "\n".join(event_line(e) for e in items)),
                          {"events": [{"id": e.get("id"), "summary": e.get("summary", ""),
                                       "start": e.get("start"), "end": e.get("end")} for e in items]})

    def times(start: str, end: str, minutes: int):
        s, all_day = parse_when(start)
        if end:
            e, e_all = parse_when(end)
            if e_all != all_day:
                raise ValueError("Start and end must both have times, or both be dates.")
        else:
            e = s + dt.timedelta(days=1) if all_day else s + dt.timedelta(minutes=max(5, int(minutes or 60)))
        if e <= s:
            raise ValueError("The end is before the start.")
        key = "date" if all_day else "dateTime"
        return {key: s.isoformat()}, {key: e.isoformat()}

    def event_summary(a: dict) -> str:
        who = addresses(a.get("attendees") or [])
        return (f"{'INVITE ' + ', '.join(who) + ' to' if who else 'Add to your calendar:'} '{a.get('title')}' "
                f"{a.get('start')}" + (f" – {a.get('end')}" if a.get("end") else ""))

    @tool(reg, "create_event", "Add an event to the user's Google Calendar (title, start like '2026-12-07 17:00' or "
                               "'tomorrow 5pm', end or minutes; a date alone = all day). attendees get an email "
                               "invitation, so the user is asked to confirm that.",
          {"title": {"type": "string"}, "start": {"type": "string"}, "end": {"type": "string"},
           "minutes": {"type": "integer"}, "location": {"type": "string"}, "description": {"type": "string"},
           "attendees": {"type": "array", "items": {"type": "string"}}}, ["title", "start"],
          risk=lambda a: Risk.EXTERNAL if a.get("attendees") else Risk.WRITE, summary=event_summary,
          confirm=lambda a: bool(a.get("attendees")))
    def create_event(ctx: ToolContext, title: str, start: str, end: str = "", minutes: int = 60, location: str = "",
                     description: str = "", attendees: list | None = None) -> ToolResult:
        try:
            s, e = times(start, end, minutes)
        except ValueError as err:
            return ToolResult(False, str(err), recoverable=True)
        who = addresses(attendees or [])
        bad = bad_addresses(who)
        if bad:
            return ToolResult(False, f"Not valid email addresses: {', '.join(bad)}", recoverable=True)
        body = {"summary": title, "start": s, "end": e}
        if location:
            body["location"] = location
        if description:
            body["description"] = description
        if who:
            body["attendees"] = [{"email": w} for w in who]
        try:
            ev = google.api("POST", f"{CALENDAR}/calendars/primary/events", {"sendUpdates": "all" if who else "none"},
                            body=body)
        except GoogleError as err:
            return _fail(err)
        ok = bool(ev.get("id")) and ev.get("summary") == title
        return ToolResult(True, f"Added: {event_line(ev)}" + (f" Invitations sent to {', '.join(who)}." if who else ""),
                          {"id": ev.get("id"), "link": ev.get("htmlLink", "")}, ok, "Google returned the event")

    @tool(reg, "move_event", "Change an event's time (new start, and end or minutes). notify=true emails the attendees "
                             "about the change (asks the user first).",
          {"id": {"type": "string"}, "start": {"type": "string"}, "end": {"type": "string"},
           "minutes": {"type": "integer"}, "notify": {"type": "boolean"}}, ["id", "start"],
          risk=lambda a: Risk.EXTERNAL if a.get("notify") else Risk.WRITE,
          summary=lambda a: f"Move event {a.get('id')} to {a.get('start')}" + (" and email the attendees" if a.get("notify")
                                                                                 else ""),
          confirm=lambda a: bool(a.get("notify")))
    def move_event(ctx: ToolContext, id: str, start: str, end: str = "", minutes: int = 0,  # noqa: A002
                   notify: bool = False) -> ToolResult:
        try:
            if not end and not minutes:
                cur = google.api("GET", f"{CALENDAR}/calendars/primary/events/{id}")
                a, b = cur.get("start", {}), cur.get("end", {})
                if "dateTime" in a:
                    span = dt.datetime.fromisoformat(b["dateTime"].replace("Z", "+00:00")) - \
                        dt.datetime.fromisoformat(a["dateTime"].replace("Z", "+00:00"))
                    minutes = int(span.total_seconds() // 60)
            s, e = times(start, end, minutes or 60)
            ev = google.api("PATCH", f"{CALENDAR}/calendars/primary/events/{id}",
                            {"sendUpdates": "all" if notify else "none"}, body={"start": s, "end": e})
        except ValueError as err:
            return ToolResult(False, str(err), recoverable=True)
        except GoogleError as err:
            return _fail(err)
        return ToolResult(True, f"Moved: {event_line(ev)}", {"id": id}, ev.get("start") == s, "Google shows the new time")

    @tool(reg, "delete_event", "Delete an event from the user's calendar. notify=true emails the attendees a "
                               "cancellation (asks the user first).",
          {"id": {"type": "string"}, "notify": {"type": "boolean"}}, ["id"], risk=Risk.DESTRUCTIVE,
          summary=lambda a: f"Delete calendar event {a.get('id')}" + (" and email a cancellation" if a.get("notify") else ""),
          confirm=lambda a: bool(a.get("notify")))
    def delete_event(ctx: ToolContext, id: str, notify: bool = False) -> ToolResult:  # noqa: A002
        try:
            ev = google.api("GET", f"{CALENDAR}/calendars/primary/events/{id}")
            google.api("DELETE", f"{CALENDAR}/calendars/primary/events/{id}", {"sendUpdates": "all" if notify else "none"})
        except GoogleError as err:
            return _fail(err)
        return ToolResult(True, f"Deleted '{ev.get('summary', id)}' ({_event_time(ev, 'start')}).", {"id": id}, True,
                          "Google accepted the deletion")


EMAIL = ["list_emails", "read_email", "draft_email", "send_email", "email_action", "save_attachment"]
CALENDAR_TOOLS = ["list_events", "create_event", "move_event", "delete_event"]
GOOGLE_TOOLS = ["connect_google"] + EMAIL + CALENDAR_TOOLS
