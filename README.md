<p align="center">
  <img alt="What's Next" src="template.svg" width="480">
</p>

# What's Next

<p align="center">
  <a href="https://studio.imbue.com/open?git_url=https://github.com/jean-imbue/whats-next"><img alt="Open in Imbue Studio" height="64" src="https://img.shields.io/badge/Open%20in%20Imbue%20Studio-D8D1C0?style=for-the-badge"></a>
</p>

Didn't work? Create a Studio workspace and paste this to your agent:
` /use-template https://github.com/jean-imbue/whats-next`

## Why you care

Your to-dos are scattered across Slack threads, meeting action items, docs people shared and your calendar, and working out what to do next eats the time you'd spend doing it. What's Next reads all of it and puts one thing in front of you, with a short list behind it that never shuffles or rewrites itself.

## How to use it

Open the **What's Next** window. The big card at the top is your one next thing; the short list under it is what follows.

- **Refresh.** It checks your sources by itself when the last check is over an hour old, or when you press refresh. It reads the last 14 days of Slack (your messages, DMs and mentions), Fellow action items and meeting notes, the Notion pages and Google Docs those link to, and your Google Calendar. New to-dos are added; nothing already on your list is dropped or reworded.
- **Check off or delete.** Only you remove things. Each to-do shows where it came from (the Slack message, doc or meeting) one click away.
- **Make something your focus.** Promote any to-do to the top card, or double-click one to edit its text.
- **Add your own.** Type in the box at the bottom. Paste a link and it becomes the to-do's source. Write a reminder in plain words (`remind me to call Sam Friday at 3pm`) and it waits, then comes back on top.
- **Park it.** Drag a to-do onto another to put it in **Waiting** until that one is done.
- **Break it down.** On the top card, Claude splits the to-do into a few concrete steps you tick through.
- **Ask for help.** Opens a new Imbue Studio chat already briefed on that to-do and its sources.

Every source is optional: one that is not connected is skipped and noted, and the rest still work. The raw responses from each refresh are kept under `data/.apps/next-thing/`, so you can always see exactly what a to-do came from.

## Ideas for making it yours

- Change the lookback from 14 days to a week or a month (`fetch.py`).
- Add a source: GitHub review requests, Linear issues assigned to you, or starred Gmail threads.
- Tune the planning prompt in `plan.py` to your own idea of priority, such as "today's meetings first" or "anything from my manager first".
- Run a morning refresh as a routine and get a notification with your one thing for the day.
- Nudge the Waiting list: bring a parked to-do back when it has waited more than three days.

## What this is

This repository is a published **Imbue Studio template**: a clean, bootable
snapshot of what an agent built, ready to adapt into your own. It is NOT the
generic workspace template -- it is this specific project.

[`template.md`](template.md) is the full manifest -- what it is, how it
works, what it needs to run, and what to adapt -- with the
machine-readable half (recipe, requirements, and the environment it needs
installed) in [`template.toml`](template.toml).
