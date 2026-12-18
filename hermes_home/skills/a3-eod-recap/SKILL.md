---
name: a3-eod-recap
description: "End-of-day recap: what the assistant did today, items needing a decision, and a preview of tomorrow."
version: 1.0.0
author: CSCI 599 student
license: MIT
metadata:
  hermes:
    tags: [recap, summary, calendar, email, productivity]
---
# End-of-day recap

Produce ONE concise Telegram message (max ~220 words).

1. `activity_today` → summarize what the assistant actually did today: number of
   conversations (turns by platform), tools used, drafts created, emails sent, sends
   blocked by policy, proactive alert checks and alerts delivered, any
   prompt-injection flags. Report numbers from the tool; do not invent tasks.
2. `email_list_messages` (`is:unread in:inbox`) → items still waiting for Alex's
   review or decision (especially time-sensitive ones). Mention drafts waiting in Gmail.
3. `calendar_list_events` for tomorrow (start_date = tomorrow, days=1) → preview:
   first meeting time, early starts before 9:30am, conflicts, deadlines.
4. End with one suggestion for tomorrow morning.

Scheduled run → never send email. Use America/Los_Angeles dates.
Format: 🌙 Day recap — <date> / 🤖 What I did / 🧾 Needs your decision / 📅 Tomorrow / 💡 Suggestion
