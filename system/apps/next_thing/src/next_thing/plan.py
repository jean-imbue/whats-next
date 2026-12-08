"""Turn fetched records into an ordered task list, and break a task into small steps.

Both are one-shot Claude completions (see the use-ai-integration skill). The model
only ever names records by a short reference (``R12``); links, previews' targets
and sources are resolved from the records themselves, so a link can never point
anywhere the data did not.
"""

import json
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from next_thing.claude_p import claude_p_completion

PLAN_MODEL = "sonnet"
BREAKDOWN_MODEL = "haiku"
MAX_UP_NEXT = 5
MAX_REST = 12
NOTION_TEXT_LIMIT = 1500

PLAN_SYSTEM = """You help one overwhelmed person decide what to do next. You read their recent \
Slack messages, meeting action items (Fellow), Notion pages, Google Docs and calendar, and return a short, \
ordered to-do list. Reply with JSON only."""

PLAN_INSTRUCTIONS = """Today is {now}. The person is {name}.

Build their to-do list from the records below.

Rules:
- A task is something {name} has to do. Write it as a short, concrete action in plain words \
(under 15 words), e.g. "Reply to Lauren with what you need for the graphics".
- Never include meetings, calls, standups, social events or classes as tasks. Use the calendar \
only to judge timing (what fits before the next meeting, what is due today).
- Rank by: someone waiting on {name}; things {name} said are their priorities or promised to do \
("i'll get back to you tomorrow"); deadlines; then everything else.
- Leave out anything already handled (a later message shows it done or answered), small talk, \
FYIs that need no action, and things that are someone else's job.
- Google Docs are often meeting notes or plans: their "action items" or "next steps" that name \
{name}, or that sit unassigned in a doc that is just {name} and one other person, are tasks. Comments \
in the doc (lettered notes at the end, "Assigned to ...") show who owns what.
- Fellow action items older than about three weeks: include only if something recent shows \
they still matter.
- Merge duplicates (the same thing mentioned in Slack and in a meeting is one task, citing both). \
Also merge tasks that are really parts of one goal into the single next action for that goal.
- If one task has to happen before another (a reply that waits on a sync), the one that \
unblocks comes first.
- Read relative dates against the message's own date: "tomorrow" in yesterday's message means \
today; a slot "on Mon" offered last week is already over if Monday has passed. Leave out \
anything whose date has already passed.
- Tasks the person already finished (never bring these back): {done}
- Tasks the person explicitly trashed/rejected (never bring these back, even under a new id or wording; \
also use these to learn what {name} does NOT want picked as a task from Slack or notes — skip similar \
non-tasks, housekeeping prompts, or noise): {removed}
- Tasks already on their list (reuse the same id when it is the same task, even if reworded). \
"notes" are context {name} added; follow them: {existing}
- Tasks {name} parked until something happens: {waiting}
  Do not list these as tasks. If the records show the thing they were waiting for has happened \
(after "since"), put the task's id in "resumed".

Return JSON. First write "reasoning": 2-4 sentences on what is time-sensitive today and which \
tasks block which, then the list:
{{"reasoning": "...", "resumed": ["id", ...], "tasks": [{{"id": "short-kebab-id", "title": "...", "refs": [{{"ref": "R12", "label": "4-8 word \
description of the source", "preview": "one line: what it says, quoting it if short"}}]}}]}}

Order tasks most important first. The first task is what they should do right now. \
Return at most {max_total} tasks. Give every task 1-5 refs, most relevant first.

Records:
{records}"""

BREAKDOWN_SYSTEM = """You break one to-do item into tiny, concrete first steps for an overwhelmed \
person. Reply with JSON only."""

BREAKDOWN_INSTRUCTIONS = """Today is {now}. Break this task into 3-5 small steps. Each step is one physical action \
that takes under 10 minutes, written in under 12 words, starting with a verb. Use names, links \
and details from the context so each step is specific.

Task: {title}

Context:
{context}

Return JSON: {{"steps": ["...", "..."]}}"""


class PlanError(RuntimeError):
    pass


def _extract_json(text: str) -> Any:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise PlanError(f"no JSON in reply: {text[:200]}")
    return json.loads(m.group(0))


def _record_line(ref: str, r: dict[str, Any]) -> str:
    text = r.get("text") or ""
    if r["source"] == "gdocs":
        text = f"{r.get('title') or ''}: {text}"
    elif r["source"] == "notion":
        text = f"{r.get('title') or ''}: {text[:NOTION_TEXT_LIMIT]}"
    text = re.sub(r"\s+", " ", text)
    parts = [ref, r["source"], r.get("kind") or "", (r.get("when") or "")[:16], r.get("where") or ""]
    if r.get("who"):
        parts.append(f"from {r['who']}")
    if r.get("due"):
        parts.append(f"due {r['due']}")
    return " | ".join(parts) + f"\n  {text}"


def _removed_summary(entry: dict[str, Any] | str) -> dict[str, Any] | str:
    if isinstance(entry, str):
        return entry
    sources = [
        " - ".join(part for part in (s.get("kind"), s.get("label"), s.get("preview")) if part)
        for s in entry.get("sources") or []
    ]
    sources = [s for s in sources if s]
    title = str(entry.get("title") or "")
    return {"title": title, "sources": sources} if sources else title


def build_plan(
    records: list[dict[str, Any]],
    *,
    name: str,
    done_titles: list[str],
    removed: Sequence[dict[str, Any] | str] = (),
    existing: list[dict[str, Any]],
    waiting: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str], float]:
    """Return (tasks, resumed waiting ids, cost in USD).

    Each task: id, title, links[{kind,label,preview,url,record_id}].
    """
    refs = {f"R{i}": r for i, r in enumerate(records, 1)}
    prompt = PLAN_INSTRUCTIONS.format(
        now=datetime.now().astimezone().strftime("%A %B %-d %Y, %-I:%M %p %Z"),
        name=name,
        done=json.dumps(done_titles[-60:]) if done_titles else "none",
        removed=json.dumps([_removed_summary(r) for r in list(removed)[-80:]]) if removed else "none",
        existing=json.dumps(existing) if existing else "none",
        waiting=json.dumps(waiting) if waiting else "none",
        max_total=1 + MAX_UP_NEXT + MAX_REST,
        records="\n".join(_record_line(k, r) for k, r in refs.items()),
    )
    result = claude_p_completion(prompt, system=PLAN_SYSTEM, model=PLAN_MODEL)
    data = _extract_json(result.text)
    tasks = []
    seen: set[str] = set()
    for t in data.get("tasks", []):
        tid = re.sub(r"[^a-z0-9-]", "", str(t.get("id", "")).lower())[:60] or f"task-{len(tasks)}"
        if tid in seen or not t.get("title"):
            continue
        seen.add(tid)
        links = []
        for ref in t.get("refs", [])[:5]:
            r = refs.get(str(ref.get("ref")))
            if not r or not r.get("url"):
                continue
            links.append(
                {
                    "kind": {"slack": "Slack", "fellow": "Fellow", "notion": "Notion", "gdocs": "Doc", "calendar": "Calendar"}[r["source"]],
                    "label": str(ref.get("label") or r.get("where") or "")[:120],
                    "preview": str(ref.get("preview") or "")[:240],
                    "url": r["url"],
                    "record_id": r["id"],
                }
            )
        tasks.append({"id": tid, "title": str(t["title"])[:200], "links": links})
    waiting_ids = {w["id"] for w in waiting}
    resumed = [str(r) for r in data.get("resumed", []) if str(r) in waiting_ids]
    return tasks, resumed, result.cost_usd or 0.0


CONTEXT_SYSTEM = """You read a short note someone attached to one of their to-do items and say \
whether it asks to put the task aside until something happens. Reply with JSON only."""

CONTEXT_INSTRUCTIONS = """Task: {title}
Note: {note}

If the note asks to hold the task until an event ("remind me when Maja replies", "after the \
newsletter is out", "wait for Lauren's graphics"), return {{"wait_for": "<the event, under 10 words>"}}. \
If it is only extra information, return {{"wait_for": null}}."""


def interpret_context(title: str, note: str) -> tuple[str | None, float]:
    """Return (the event to wait for, or None, cost in USD)."""
    result = claude_p_completion(
        CONTEXT_INSTRUCTIONS.format(title=title, note=note), system=CONTEXT_SYSTEM, model=BREAKDOWN_MODEL
    )
    wait_for = _extract_json(result.text).get("wait_for")
    return (str(wait_for).strip()[:200] or None) if wait_for else None, result.cost_usd or 0.0


def break_down(title: str, context_records: list[dict[str, Any]]) -> tuple[list[str], float]:
    context = "\n".join(_record_line(f"S{i}", r) for i, r in enumerate(context_records, 1)) or "none"
    result = claude_p_completion(
        BREAKDOWN_INSTRUCTIONS.format(
            now=datetime.now().astimezone().strftime("%A %B %-d %Y, %-I:%M %p %Z"), title=title, context=context
        ),
        system=BREAKDOWN_SYSTEM,
        model=BREAKDOWN_MODEL,
    )
    steps = [str(s).strip()[:160] for s in _extract_json(result.text).get("steps", []) if str(s).strip()]
    if not steps:
        raise PlanError("no steps returned")
    return steps[:6], result.cost_usd or 0.0


REMINDER_SYSTEM = """You turn a request like "remind me to call Sam Friday at 3pm" into the thing \
to do and when. Reply with JSON only."""

REMINDER_INSTRUCTIONS = """It is now {now} ({tz}).
Request: {text}

Return {{"task": "<what to do, as a short to-do starting with a verb>", "at": "<YYYY-MM-DDTHH:MM local time>", \
"event": null}}. A day with no time means 9:00. A time with no day means the next time it comes round. \
If it is tied to something happening instead of a time ("when Maja replies"), use "at": null and \
"event": "<that event, under 10 words>". If it has neither, use null for both."""


def parse_reminder(text: str, now_local: datetime, tz: str) -> tuple[str, datetime | None, str | None, float]:
    """Return (the to-do, when to bring it back as a naive local time, the event to wait for, cost in USD)."""
    result = claude_p_completion(
        REMINDER_INSTRUCTIONS.format(now=now_local.strftime("%A %Y-%m-%d %H:%M"), tz=tz, text=text),
        system=REMINDER_SYSTEM,
        model=BREAKDOWN_MODEL,
    )
    data = _extract_json(result.text)
    task = str(data.get("task") or text).strip()[:300]
    at = datetime.fromisoformat(str(data["at"])) if data.get("at") else None
    event = str(data.get("event") or "").strip()[:200] or None
    return task, at, event, result.cost_usd or 0.0
