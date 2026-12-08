"""The task list's saved state, and every change the page can make to it.

One JSON file (``state.json`` under the data dir) holds the open tasks in display
order (the first is the main task), what the user finished, their edits, each
task's broken-down steps, and when the list was last checked. Writes are atomic
and serialized by one lock, so a background check and a click never interleave.
"""

import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

UP_NEXT_COUNT = 5


def _source_ids(task: dict[str, Any]) -> list[str]:
    return [link["record_id"] for link in task.get("links") or [] if link.get("record_id")]


def _words(title: str) -> str:
    return " ".join(re.findall(r"[a-z0-9']+", title.lower()))


def _unblock(state: dict[str, Any], blocker: str) -> None:
    """Bring back what was parked behind ``blocker``, at the top of Up next."""
    tasks = state["tasks"]
    freed = [t for t in state["waiting"] if t in tasks and tasks[t].get("blocked_by") == blocker]
    for tid in reversed(freed):
        state["waiting"].remove(tid)
        for key in ("blocked_by", "waiting_for", "waiting_since"):
            tasks[tid].pop(key, None)
        state["order"].insert(min(1, len(state["order"])), tid)


def _already_settled(found: dict[str, Any], settled: list[dict[str, Any]]) -> bool:
    """Whether a freshly found task is one the user already checked off or deleted.

    A check names the same to-do differently from one run to the next, so its id alone
    misses repeats: a near-identical title counts, and so does a looser title match
    when every source it cites was a source of the settled one.
    """
    title = _words(found["title"])
    sources = set(_source_ids(found))
    for old in settled:
        if old.get("id") == found["id"]:
            return True
        likeness = SequenceMatcher(None, title, _words(old["title"])).ratio()
        if likeness >= 0.8:
            return True
        if sources and sources <= set(old.get("source_ids") or []) and likeness >= 0.45:
            return True
    return False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def empty_state() -> dict[str, Any]:
    return {
        "tasks": {},
        "order": [],
        "main_step": None,
        "waiting": [],
        "done": [],
        "removed": [],
        "reordered": False,
        "last_refresh": None,
        "last_raw_dir": None,
        "refreshing": False,
        "refresh_error": None,
        "cost_usd_total": 0.0,
    }


class ActionError(ValueError):
    pass


class Store:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.path = data_dir / "state.json"
        self.lock = threading.RLock()

    # ---------- file ----------

    def load(self) -> dict[str, Any]:
        with self.lock:
            if not self.path.exists():
                return empty_state()
            state = json.loads(self.path.read_text())
            for k, v in empty_state().items():
                state.setdefault(k, v)
            return state

    def save(self, state: dict[str, Any]) -> None:
        with self.lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=1))
            os.replace(tmp, self.path)

    def update(self, fn: Any) -> dict[str, Any]:
        with self.lock:
            state = self.load()
            fn(state)
            self.save(state)
            return state

    # ---------- what the page shows ----------

    @staticmethod
    def view(state: dict[str, Any]) -> dict[str, Any]:
        tasks = state["tasks"]
        order = [tid for tid in state["order"] if tid in tasks]
        main = tasks[order[0]] if order else None
        main_step = state.get("main_step")
        if main and main_step and main_step.get("task") == main["id"] and main.get("steps"):
            step_index = main_step["step"]
            shown_main = {
                "id": main["id"],
                "step": step_index,
                "title": main["steps"][step_index]["text"],
                "links": main.get("links", []),
                "steps": None,
                "accepted": True,  # a step picked out of a task is already committed to
                "notes": main.get("notes", []),
            }
            listed = order  # the parent waits at the top of Up next
        else:
            shown_main = main and {**main, "step": None}
            listed = order[1:]

        def brief(tid: str) -> dict[str, Any]:
            links = tasks[tid].get("links") or []
            return {
                "id": tid, "title": tasks[tid]["title"], "mine": bool(tasks[tid].get("mine")),
                "url": links[0]["url"] if links else None,
                "links": links,
            }

        return {
            "main": shown_main,
            "up_next": [brief(t) for t in listed[:UP_NEXT_COUNT]],
            "rest": [brief(t) for t in listed[UP_NEXT_COUNT:]],
            "waiting": [
                {**brief(t), "waiting_for": tasks[t]["waiting_for"], "remind_at": tasks[t].get("remind_at"),
                 "after": bool(tasks[t].get("blocked_by"))} for t in state["waiting"] if t in tasks
            ],
            # When recent things were finished, so the page can count today's wins in local time.
            "done_recent": [d["at"] for d in state["done"][-50:]],
            "last_refresh": state["last_refresh"],
            "refreshing": state["refreshing"],
            "refresh_error": state["refresh_error"],
        }

    # ---------- merging a fresh check ----------

    @staticmethod
    def merge_plan(
        state: dict[str, Any], plan: list[dict[str, Any]], resumed: list[str], raw_dir: str, cost: float
    ) -> None:
        tasks = state["tasks"]
        settled = state["done"] + state.get("removed", [])
        waiting = [t for t in state["waiting"] if t in tasks and t not in resumed]
        old_order = [t for t in state["order"] if t in tasks]
        new_order: list[str] = []
        for t in plan:
            if t["id"] in waiting or (t["id"] not in tasks and _already_settled(t, settled)):
                continue
            existing = tasks.get(t["id"])
            if existing:
                # A task keeps the wording it was listed with: a check rewording it lost the detail in it.
                existing["links"] = t["links"] or existing.get("links") or []
            else:
                tasks[t["id"]] = {**t, "steps": None, "edited": False, "added_at": _now()}
            new_order.append(t["id"])
        # A task on the list leaves it only when the user checks it off or deletes it: one the check
        # did not mention stays, after what it found. (Dropping them silently lost real tasks.)
        main = old_order[0] if old_order else None
        for tid in old_order:
            if tid not in new_order and tid != main:
                new_order.append(tid)
        # Once the user has dragged things around, their order wins: what they had stays
        # where they put it, and anything newly found slots in after its neighbour in the check.
        if state.get("reordered"):
            kept = [t for t in old_order if t in new_order]
            for i, tid in enumerate(new_order):
                if tid in kept:
                    continue
                before = next((p for p in reversed(new_order[:i]) if p in kept), None)
                kept.insert(kept.index(before) + 1 if before else min(1, len(kept)), tid)
            new_order = kept
        if main:
            if main in new_order:
                new_order.remove(main)
            new_order.insert(0, main)
        # What the user was waiting on has happened: it comes back at the top, ahead of
        # the current main task unless they've already accepted that one.
        back = [t for t in state["waiting"] if t in tasks and t in resumed]
        for tid in reversed(back):
            tasks[tid].pop("waiting_for", None)
            if tid in new_order:
                new_order.remove(tid)
            keep_main = bool(new_order) and tasks[new_order[0]].get("accepted")
            new_order.insert(1 if keep_main else 0, tid)
        for tid in list(tasks):
            if tid not in new_order and tid not in waiting:
                del tasks[tid]
        state["order"] = new_order
        state["waiting"] = waiting
        if state.get("main_step") and (not new_order or state["main_step"]["task"] != new_order[0]):
            state["main_step"] = None
        state["last_refresh"] = _now()
        state["last_raw_dir"] = raw_dir
        state["refresh_error"] = None
        state["cost_usd_total"] = round(state.get("cost_usd_total", 0.0) + cost, 4)

    @staticmethod
    def wake_reminders(state: dict[str, Any]) -> bool:
        """Bring back every reminder whose time has come, at the top of the list. True if any did."""
        now = datetime.now(timezone.utc)
        tasks = state["tasks"]
        due = [
            t for t in state["waiting"]
            if t in tasks and tasks[t].get("remind_at") and datetime.fromisoformat(tasks[t]["remind_at"]) <= now
        ]
        order = state["order"]
        for tid in due:
            task = tasks[tid]
            state["waiting"].remove(tid)
            for key in ("remind_at", "waiting_for", "waiting_since"):
                task.pop(key, None)
            task["reminded"] = True
            # Ahead of the main task, unless the user has already committed to that one.
            keep_main = bool(order) and tasks.get(order[0], {}).get("accepted")
            order.insert(1 if keep_main else 0, tid)
            main_step = state.get("main_step")
            if main_step and main_step["task"] != order[0]:
                state["main_step"] = None
        return bool(due)

    # ---------- user actions ----------

    @staticmethod
    def _task(state: dict[str, Any], tid: str) -> dict[str, Any]:
        task = state["tasks"].get(tid)
        if not task or (tid not in state["order"] and tid not in state["waiting"]):
            raise ActionError("That task is no longer on your list.")
        return task

    def apply(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
        def change(state: dict[str, Any]) -> None:
            order = state["order"]
            tid = str(body.get("task") or "")
            if action == "done":
                task = self._task(state, tid)
                ms = state.get("main_step")
                if ms and ms["task"] == tid:
                    task["steps"][ms["step"]]["checked"] = True
                    state["main_step"] = None
                    return
                if tid in order:
                    order.remove(tid)
                if tid in state["waiting"]:  # checked off straight from Waiting
                    state["waiting"].remove(tid)
                _unblock(state, tid)
                state["done"].append({"id": tid, "title": task["title"], "at": _now(), "source_ids": _source_ids(task)})
                del state["tasks"][tid]
            elif action == "skip":
                self._task(state, tid)
                if state.get("main_step") and state["main_step"]["task"] == tid:
                    state["main_step"] = None
                    return
                # "Later": the bottom of Up next, so it stays in sight.
                order.remove(tid)
                order.insert(min(UP_NEXT_COUNT, len(order)), tid)
            elif action == "promote":
                task = self._task(state, tid)
                state["main_step"] = None
                if tid in state["waiting"]:
                    state["waiting"].remove(tid)
                    task.pop("waiting_for", None)
                    task.pop("blocked_by", None)
                else:
                    order.remove(tid)
                order.insert(0, tid)
            elif action == "accept":
                self._task(state, tid)["accepted"] = True
            elif action == "add_context":
                task = self._task(state, tid)
                note = str(body.get("text", "")).strip()[:500]
                if not note:
                    raise ActionError("Type something first.")
                task.setdefault("notes", []).append({"text": note, "at": _now()})
                waiting_for = str(body.get("waiting_for") or "").strip()
                if waiting_for and tid in order:
                    task["waiting_for"] = waiting_for[:200]
                    task["waiting_since"] = _now()
                    order.remove(tid)
                    state["waiting"].append(tid)
                    if state.get("main_step") and state["main_step"]["task"] == tid:
                        state["main_step"] = None
            elif action == "promote_step":
                task = self._task(state, tid)
                step = int(body["step"])
                if not task.get("steps") or not 0 <= step < len(task["steps"]):
                    raise ActionError("That step is gone.")
                order.remove(tid)
                order.insert(0, tid)
                state["main_step"] = {"task": tid, "step": step}
            elif action == "add":
                text = str(body.get("text", "")).strip()[:300]
                if not text:
                    raise ActionError("Type something first.")
                new_id = "mine-" + uuid.uuid4().hex[:8]
                state["tasks"][new_id] = {
                    "id": new_id, "title": text, "steps": None, "edited": True, "mine": True, "added_at": _now(),
                    # Where it came from, when an agent adds it from a source (a doc, a thread).
                    "links": [
                        {k: str(link.get(k) or "") for k in ("kind", "label", "preview", "url", "record_id")}
                        for link in body.get("links") or [] if link.get("url")
                    ],
                }
                # Straight to the top of Up next, behind what's on screen now.
                order.insert(min(1, len(order)), new_id)
            elif action == "remind":
                # A to-do of the user's own, set aside in Waiting until its time comes.
                text = str(body.get("text", "")).strip()[:300]
                remind_at = (
                    datetime.fromisoformat(str(body["remind_at"])).astimezone(timezone.utc) if body.get("remind_at") else None
                )
                if not text:
                    raise ActionError("Type something first.")
                new_id = "mine-" + uuid.uuid4().hex[:8]
                state["tasks"][new_id] = {
                    "id": new_id, "title": text, "links": [], "steps": None, "edited": True, "mine": True,
                    "added_at": _now(), "waiting_since": _now(),
                    "waiting_for": str(body.get("event") or body.get("label") or "later")[:200],
                    "notes": [{"text": str(body.get("request", ""))[:500], "at": _now()}] if body.get("request") else [],
                }
                if remind_at:
                    state["tasks"][new_id]["remind_at"] = remind_at.isoformat()
                state["waiting"].append(new_id)
            elif action == "delete":
                task = self._task(state, tid)
                if tid in order:
                    order.remove(tid)
                if tid in state["waiting"]:
                    state["waiting"].remove(tid)
                if state.get("main_step") and state["main_step"]["task"] == tid:
                    state["main_step"] = None
                _unblock(state, tid)
                entry: dict[str, Any] = {"id": tid, "title": task["title"], "at": _now(), "source_ids": _source_ids(task)}
                sources = [
                    {k: link[k] for k in ("kind", "label", "preview") if link.get(k)}
                    for link in (task.get("links") or [])[:3]
                ]
                sources = [s for s in sources if s]
                if sources:
                    entry["sources"] = sources
                state["removed"].append(entry)
                del state["tasks"][tid]
            elif action == "reorder":
                # The page sends the Up next + Everything else ids in their new order.
                ids = [str(t) for t in body.get("order", [])]
                head = order[:1] if order and order[0] not in ids else []
                rest = [t for t in order if t not in head]
                if sorted(ids) != sorted(rest):
                    raise ActionError("The list changed while you were dragging. Try again.")
                order[:] = head + ids
                state["reordered"] = True
                if state.get("main_step") and state["main_step"]["task"] != order[0]:
                    state["main_step"] = None
            elif action == "edit":
                task = self._task(state, tid)
                text = str(body.get("text", "")).strip()[:300]
                if not text:
                    raise ActionError("A task needs some text.")
                if body.get("step") is None:
                    task["title"] = text
                    task["edited"] = True
                else:
                    task["steps"][int(body["step"])]["text"] = text
            elif action == "block":
                # Dropped onto another to-do: parked in Waiting until that one is done.
                task = self._task(state, tid)
                on = str(body.get("on") or "")
                blocker = self._task(state, on)
                if on == tid or on not in order or tid not in order:
                    raise ActionError("Drop it onto another to-do on your list.")
                order.remove(tid)
                if state.get("main_step") and state["main_step"]["task"] == tid:
                    state["main_step"] = None
                task["blocked_by"] = on
                task["waiting_for"] = blocker["title"]
                task["waiting_since"] = _now()
                state["waiting"].append(tid)
            elif action == "check_step":
                task = self._task(state, tid)
                task["steps"][int(body["step"])]["checked"] = bool(body.get("checked"))
            elif action == "set_steps":
                task = self._task(state, tid)
                task["steps"] = [{"text": s, "checked": False} for s in body["steps"]]
            else:
                raise ActionError(f"Unknown action: {action}")

        return self.update(change)
