"""Proactive alerts — Hermes no-agent cron script (runs every 5 minutes).

Scheduled with:  hermes cron create "every 5m" --no-agent --script a3_alerts.py --deliver telegram
Polling invoked by a cron job counts as event-driven for A3 (assignment §2.4).

Prints one Telegram message when something needs attention, otherwise nothing
(empty stdout = silent tick). No LLM is involved. Detects:
  * a meeting on the A3 Test Calendar starting within the next 40 minutes
  * a new time-sensitive email (urgent / ASAP / deadline / today ...) in the inbox
  * a time-sensitive email still unread after 20 hours ("you haven't responded")
Each item alerts once (dedupe state in $HERMES_HOME/a3/alerts_state.json).
Every run appends a metadata-only line to the activity journal.
"""
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path(__file__).resolve().parents[1]           # $HERMES_HOME
sys.path.insert(0, str(HOME / "plugins" / "a3-assistant"))
import google_api as g  # noqa: E402

STATE = HOME / "a3" / "alerts_state.json"
ACTIVITY = HOME / "a3" / "activity.jsonl"
URGENT = re.compile(r"\b(urgent|asap|time[- ]sensitive|deadline|by (today|tonight|tomorrow|eod|\w+day)|"
                    r"due (today|tomorrow)|immediately)\b", re.I)
MEETING_LEAD_MIN = 40


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {"meetings": {}, "emails": {}, "stale": {}}


def save_state(st: dict) -> None:
    cutoff = time.time() - 7 * 86400
    for k in ("meetings", "emails", "stale"):
        st[k] = {i: t for i, t in st.get(k, {}).items() if t > cutoff}
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st))
    tmp.replace(STATE)


def journal(**fields) -> None:
    rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": "alert_check", **fields}
    with open(ACTIVITY, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def main() -> None:
    st = load_state()
    now = datetime.now(g.TZ)
    lines = []

    # 1) upcoming meetings
    for e in g.calendar_events(now, now + timedelta(minutes=MEETING_LEAD_MIN)):
        if e["all_day"] or e["start"] <= now or e["id"] in st["meetings"]:
            continue
        mins = int((e["start"] - now).total_seconds() // 60)
        extra = f" ⚠️ Overlaps with: {', '.join(e['conflicts_with'])}." if e["conflicts_with"] else ""
        lines.append(f"⏰ Meeting in {mins} min: *{e['title']}* at {e['start']:%I:%M %p}.{extra}\n"
                     f"   Reply \"prep {e['title']}\" and I'll pull related emails for context.")
        st["meetings"][e["id"]] = time.time()

    # 2) new time-sensitive mail, 3) unanswered time-sensitive mail
    for m in g.gmail_list("in:inbox newer_than:3d", 20):
        text = f"{m['subject']} {m['snippet']}"
        if not URGENT.search(text):
            continue
        age_h = (time.time() * 1000 - m["internalDate"]) / 3.6e6
        sender = re.sub(r"\s*<[^>]+>", "", m["from"]) or m["from"]
        if m["id"] not in st["emails"]:
            lines.append(f"📧 Time-sensitive email from {sender}: \"{m['subject']}\". "
                         f"Want me to summarize it or draft a reply?")
            st["emails"][m["id"]] = time.time()
        elif m["unread"] and age_h >= 20 and m["id"] not in st["stale"]:
            lines.append(f"🔔 You haven't responded to \"{m['subject']}\" from {sender} "
                         f"({int(age_h)}h ago). Should I draft a reply?")
            st["stale"][m["id"]] = time.time()

    save_state(st)
    journal(alerts=len(lines))
    if lines:
        print("🛎️ Proactive alert\n" + "\n".join(lines))


if __name__ == "__main__":
    main()
