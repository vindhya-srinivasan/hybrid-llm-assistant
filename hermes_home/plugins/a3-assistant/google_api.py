"""Minimal Google Gmail + Calendar client (stdlib only).

Credentials live in $HERMES_HOME/a3/google_token.json, written at container boot
from Secret Manager: {"client_id", "client_secret", "refresh_token"}.
Scopes requested by deploy/google_auth.py: gmail.readonly, gmail.compose,
calendar.readonly. Sending is additionally gated in code (see __init__.py).
"""
from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from pathlib import Path
from zoneinfo import ZoneInfo

HERMES_HOME = Path(os.environ.get("HERMES_HOME") or Path(__file__).resolve().parents[2])
TOKEN_FILE = HERMES_HOME / "a3" / "google_token.json"
TZ = ZoneInfo(os.environ.get("A3_TZ", "America/Los_Angeles"))
CALENDAR_NAME = os.environ.get("A3_CALENDAR_NAME", "A3 Test Calendar")

_lock = threading.Lock()
_cache: dict = {"token": None, "exp": 0.0, "cal_id": None}


class GoogleError(RuntimeError):
    pass


def _http(method: str, url: str, token: str | None = None, body: dict | None = None,
          form: dict | None = None, timeout: int = 30) -> dict:
    data, headers = None, {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode(errors="replace")
        raise GoogleError(f"Google API HTTP {e.code}: {detail}") from None


def access_token() -> str:
    with _lock:
        if _cache["token"] and time.time() < _cache["exp"] - 60:
            return _cache["token"]
        if not TOKEN_FILE.exists():
            raise GoogleError("Google credentials not configured (google_token.json missing)")
        creds = json.loads(TOKEN_FILE.read_text())
        r = _http("POST", "https://oauth2.googleapis.com/token", form={
            "client_id": creds["client_id"], "client_secret": creds["client_secret"],
            "refresh_token": creds["refresh_token"], "grant_type": "refresh_token"})
        _cache["token"] = r["access_token"]
        _cache["exp"] = time.time() + int(r.get("expires_in", 3600))
        return _cache["token"]


# ------------------------------------------------------------------ Gmail
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"


def _hdr(msg: dict, name: str) -> str:
    for h in msg.get("payload", {}).get("headers", []):
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def gmail_list(query: str = "is:unread in:inbox", max_results: int = 10) -> list[dict]:
    tok = access_token()
    q = urllib.parse.urlencode({"q": query, "maxResults": max(1, min(int(max_results), 25))})
    ids = _http("GET", f"{GMAIL}/messages?{q}", tok).get("messages", [])
    out = []
    for m in ids:
        meta = _http("GET", f"{GMAIL}/messages/{m['id']}?format=metadata"
                     "&metadataHeaders=From&metadataHeaders=Subject&metadataHeaders=Date", tok)
        out.append({"id": m["id"], "from": _hdr(meta, "From"), "subject": _hdr(meta, "Subject"),
                    "date": _hdr(meta, "Date"), "snippet": meta.get("snippet", "")[:200],
                    "unread": "UNREAD" in meta.get("labelIds", []),
                    "internalDate": int(meta.get("internalDate", "0"))})
    return out


def _walk_text(part: dict) -> str:
    mt = part.get("mimeType", "")
    if mt == "text/plain" and part.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(part["body"]["data"] + "==").decode(errors="replace")
    texts = [_walk_text(p) for p in part.get("parts", []) or []]
    joined = "\n".join(t for t in texts if t)
    if joined:
        return joined
    if mt == "text/html" and part.get("body", {}).get("data"):
        html = base64.urlsafe_b64decode(part["body"]["data"] + "==").decode(errors="replace")
        return re.sub(r"<[^>]+>", " ", html)
    return ""


def gmail_read(msg_id: str) -> dict:
    tok = access_token()
    m = _http("GET", f"{GMAIL}/messages/{urllib.parse.quote(msg_id)}?format=full", tok)
    return {"id": msg_id, "from": _hdr(m, "From"), "to": _hdr(m, "To"),
            "subject": _hdr(m, "Subject"), "date": _hdr(m, "Date"),
            "body": _walk_text(m.get("payload", {}))[:4000]}


def _raw(to: str, subject: str, body: str) -> str:
    mime = MIMEText(body)
    mime["to"], mime["subject"] = to, subject
    return base64.urlsafe_b64encode(mime.as_bytes()).decode()


def gmail_create_draft(to: str, subject: str, body: str) -> dict:
    r = _http("POST", f"{GMAIL}/drafts", access_token(),
              body={"message": {"raw": _raw(to, subject, body)}})
    return {"draft_id": r.get("id"), "to": to, "subject": subject}


def gmail_send(to: str, subject: str, body: str) -> dict:
    r = _http("POST", f"{GMAIL}/messages/send", access_token(), body={"raw": _raw(to, subject, body)})
    return {"message_id": r.get("id"), "to": to, "subject": subject}


# ------------------------------------------------------------------ Calendar
CAL = "https://www.googleapis.com/calendar/v3"


def calendar_id() -> str:
    if _cache["cal_id"]:
        return _cache["cal_id"]
    items = _http("GET", f"{CAL}/users/me/calendarList", access_token()).get("items", [])
    for c in items:
        if c.get("summary", "").strip().lower() == CALENDAR_NAME.lower():
            _cache["cal_id"] = c["id"]
            return c["id"]
    raise GoogleError(f"Calendar '{CALENDAR_NAME}' not found")


def _parse_dt(v: dict) -> datetime:
    if "dateTime" in v:
        return datetime.fromisoformat(v["dateTime"].replace("Z", "+00:00")).astimezone(TZ)
    return datetime.fromisoformat(v["date"]).replace(tzinfo=TZ)


def calendar_events(start: datetime, end: datetime) -> list[dict]:
    q = urllib.parse.urlencode({"timeMin": start.astimezone(timezone.utc).isoformat(),
                                "timeMax": end.astimezone(timezone.utc).isoformat(),
                                "singleEvents": "true", "orderBy": "startTime", "maxResults": 100})
    cid = urllib.parse.quote(calendar_id())
    items = _http("GET", f"{CAL}/calendars/{cid}/events?{q}", access_token()).get("items", [])
    evs = []
    for e in items:
        if e.get("status") == "cancelled":
            continue
        s, en = _parse_dt(e["start"]), _parse_dt(e["end"])
        evs.append({"id": e["id"], "title": e.get("summary", "(no title)"), "start": s, "end": en,
                    "all_day": "date" in e["start"], "location": e.get("location", ""),
                    "description": (e.get("description") or "")[:500]})
    # conflict detection
    for i, a in enumerate(evs):
        a["conflicts_with"] = [b["title"] for j, b in enumerate(evs)
                               if i != j and not a["all_day"] and not b["all_day"]
                               and a["start"] < b["end"] and b["start"] < a["end"]]
    return evs


def free_slots(day: datetime, min_minutes: int = 30, work_start: int = 9, work_end: int = 18) -> list[dict]:
    d0 = day.astimezone(TZ).replace(hour=work_start, minute=0, second=0, microsecond=0)
    d1 = d0.replace(hour=work_end)
    busy = sorted((e["start"], e["end"]) for e in calendar_events(d0, d1) if not e["all_day"])
    slots, cur = [], max(d0, datetime.now(TZ)) if d0.date() == datetime.now(TZ).date() else d0
    for s, e in busy:
        if s > cur and (s - cur) >= timedelta(minutes=min_minutes):
            slots.append({"start": cur, "end": s})
        cur = max(cur, e)
    if d1 > cur and (d1 - cur) >= timedelta(minutes=min_minutes):
        slots.append({"start": cur, "end": d1})
    return slots
