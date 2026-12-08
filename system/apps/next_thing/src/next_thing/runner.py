"""Reads your Slack, meeting notes and calendar and tells you the one thing to do next.

Services run from /home/user/workspace (the repo root). Conventions:

- Persistent state (anything written and read across runs -- cursors,
  caches, snapshots, user records): read and write it under ``DATA_DIR``
  (defined below), never a hardcoded ``data/.apps/next-thing/`` at the
  call site. ``DATA_DIR`` defaults to ``data/.apps/next-thing/`` but
  honors the ``NEXT_THING_DATA_DIR`` env var, so an editing agent can point a
  throwaway instance at a *copy* of the data instead of the live store
  (see the update-app skill). Do NOT use ``Path(__file__)``-based
  paths for state -- the bug to avoid is one process writing to
  ``/home/user/workspace/data/.apps/...`` while another reads from
  ``/home/user/workspace/system/apps/<pkg>/data/...``.
- Static assets shipped alongside this file (templates, default
  configs, bundled JSON): ``Path(__file__).parent / "assets/..."`` is
  fine and is the right pattern.
- Listen port: bind ``PORT`` (defined below), which defaults to this
  app's assigned port but honors the ``NEXT_THING_PORT`` env var, so
  an editing agent can boot a throwaway instance on a *spare* port
  alongside the live one (see the update-app skill). Never hardcode
  the port at the ``run_simple`` call.

This is a synchronous Flask app served by the threaded Werkzeug server.
The app owns its own browser origin (the forwarder routes
``http://next-thing.<workspace-host>/`` straight to this port), so it serves
at ``/`` and root-absolute URLs, cookies, and service workers all work
unmodified -- nothing rewrites anything. Use ``flask_sock`` if you need
WebSockets.
"""

import json
import os
import subprocess
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app_manifest.primitives import AppName
from flask import Flask, Response, abort, jsonify, request, send_file
from werkzeug.serving import run_simple
from workspace_layout.client import ShellLayoutClient
from workspace_layout.errors import InvalidLayoutValueError, ShellOpError
from workspace_layout.ops import ShowArgs
from workspace_layout.primitives import ClientId, WindowPath
from workspace_layout.shell_url import shell_base_url

from next_thing.claude_p import ClaudeCLIError
from next_thing.fetch import SOURCE_ERRORS, describe_link, fetch_all, split_links
from next_thing.plan import (
    PlanError,
    break_down,
    build_plan,
    interpret_context,
    parse_reminder,
)
from next_thing.store import ActionError, Store

# Persistent state for this app lives under DATA_DIR. It defaults to
# ``data/.apps/next-thing/`` but is overridable via the ``NEXT_THING_DATA_DIR`` env var
# so a throwaway instance can run against a *copy* of the data while editing --
# see the update-app skill. Always read/write state through DATA_DIR;
# never hardcode ``data/.apps/next-thing/`` at a call site, or the override is
# bypassed. A writing call site should ``DATA_DIR.mkdir(parents=True,
# exist_ok=True)`` before writing.
DATA_DIR = Path(os.environ.get("NEXT_THING_DATA_DIR", "data/.apps/next-thing"))

# Listen port. Defaults to this app's assigned port but is overridable via
# the ``NEXT_THING_PORT`` env var so an editing agent can boot a throwaway
# instance on a spare port next to the live one (see the update-app skill).
# Never hardcode the port at the ``run_simple`` call, or the override is bypassed.
PORT = int(os.environ.get("NEXT_THING_PORT", "8080"))

# The browser-side modules the workspace shell builds and every app serves from
# its own origin: the app contract (how a page talks to the shell framing it) and
# the element context menu (the right-click menu whose last rows hand the
# clicked element to a chat). A module import is a fetch without cookies, which
# the forwarder refuses across origins, so they are served here rather than from
# the shell. Relative to the repo root the service runs from, like DATA_DIR.
SHELL_STATIC_MODULES_DIR = Path("system/apps/system_interface/imbue/system_interface/static/_static")
SHELL_STATIC_MODULE_NAMES = ('app_contract.js', 'context_menu.js')

# The script every page serves (keep it on every page): it connects the page to
# the shell, reports where the page is on the handshake so the shell can reopen
# this app's window at the same place, and installs the element context menu.
# A page visited outside the shell runs it harmlessly: nothing arrives, and the
# menu's Explain and Modify rows grey out.
SHELL_PAGE_SCRIPT = """<script type="module">
  import { connectToShell } from "/_static/app_contract.js";
  import { installElementContextMenu } from "/_static/context_menu.js";
  let handshake = null;
  const connection = connectToShell({
    onHandshake: (received) => {
      handshake = received;
      window.shellClientId = received.clientId;
      connection.location(location.pathname + location.search, document.title);
    },
  });
  installElementContextMenu({ connection, handshake: () => handshake });
</script>"""

# A fresh check runs when the page asks for the list and the last one is older than this,
# so opening the app (including the first time each morning) brings it up to date.
REFRESH_AFTER = timedelta(hours=1)

# The workspace's chat app, which "Ask for help" starts a new chat through.
CHAT_URL = os.environ.get("NEXT_THING_CHAT_URL", "http://127.0.0.1:8010")

app = Flask("next_thing", static_folder=None)
store = Store(DATA_DIR)
_refresh_lock = threading.Lock()


def _user_first_name() -> str:
    try:
        out = subprocess.run(
            ["latchkey", "curl", "-s", "https://imbue.fellow.app/api/v1/me"], capture_output=True, text=True, timeout=30
        ).stdout
        return json.loads(out)["user"]["full_name"].split()[0]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError):
        return "the user"


def _run_refresh() -> None:
    try:
        result = fetch_all(DATA_DIR)
        state = store.load()
        tasks = state["tasks"]
        existing = [
            {"id": tid, "title": tasks[tid]["title"], **({"notes": [n["text"] for n in tasks[tid]["notes"]]} if tasks[tid].get("notes") else {})}
            for tid in state["order"]
            if tid in tasks
        ]
        waiting = [
            {"id": tid, "title": tasks[tid]["title"], "waiting_for": tasks[tid].get("waiting_for"), "since": tasks[tid].get("waiting_since")}
            for tid in state["waiting"]
            # A timed reminder comes back on its own, and a parked to-do when the one it follows is done.
            if tid in tasks and not tasks[tid].get("remind_at") and not tasks[tid].get("blocked_by")
        ]
        done_titles = [d["title"] for d in state["done"]]
        removed = state.get("removed", [])
        plan, resumed, cost = build_plan(
            result.records,
            name=_user_first_name(),
            done_titles=done_titles,
            removed=removed,
            existing=existing,
            waiting=waiting,
        )
        (result.raw_dir / "plan.json").write_text(
            json.dumps({"tasks": plan, "resumed": resumed, "cost_usd": cost, "fetch_errors": result.errors}, indent=1)
        )

        def apply(s: dict[str, Any]) -> None:
            store.merge_plan(s, plan, resumed, str(result.raw_dir), cost)
            if result.errors:
                s["refresh_error"] = "Couldn't reach " + ", ".join(sorted(result.errors)) + " this time."

        store.update(apply)
    except (*SOURCE_ERRORS, PlanError, ClaudeCLIError) as e:
        traceback.print_exc()
        message = f"Couldn't check your messages: {e}"[:300]
        store.update(lambda s: s.__setitem__("refresh_error", message))
    finally:
        store.update(lambda s: s.__setitem__("refreshing", False))
        _refresh_lock.release()


def start_refresh() -> bool:
    if not _refresh_lock.acquire(blocking=False):
        return False
    store.update(lambda s: s.__setitem__("refreshing", True))
    threading.Thread(target=_run_refresh, daemon=True).start()
    return True


def _is_stale(state: dict[str, Any]) -> bool:
    last = state.get("last_refresh")
    return not last or datetime.now(timezone.utc) - datetime.fromisoformat(last) > REFRESH_AFTER


@app.route("/")
def index() -> Response:
    html = (Path(__file__).parent / "assets" / "index.html").read_text()
    return Response(html.replace("<!--SHELL_PAGE_SCRIPT-->", SHELL_PAGE_SCRIPT), mimetype="text/html")


@app.route("/figtree.woff2")
def font() -> Response:
    # Ship the font with the page so text looks the same on every device,
    # instead of depending on whichever system font the device maps "sans" to.
    return send_file((Path(__file__).parent / "assets" / "figtree.woff2").absolute(), mimetype="font/woff2", max_age=86400)


@app.get("/api/state")
def api_state() -> Response:
    state = store.load()
    if state.get("refreshing") and not _refresh_lock.locked():
        state = store.update(lambda s: s.__setitem__("refreshing", False))  # a restart cut a check short
    if Store.wake_reminders(store.load()):
        state = store.update(Store.wake_reminders)
    if _is_stale(state) and not state.get("refreshing"):
        start_refresh()
        state = store.load()
    return jsonify(Store.view(state))


@app.post("/api/refresh")
def api_refresh() -> Response:
    start_refresh()
    return jsonify(Store.view(store.load()))


def with_pasted_links(body: dict[str, Any]) -> dict[str, Any]:
    """A new to-do with links pasted in it: the links become its sources and leave its text; a to-do that was only a
    link takes the linked file's name (a Google Doc's title) as its text."""
    text, urls = split_links(str(body.get("text", "")))
    if not urls:
        return body
    links = [describe_link(url) for url in urls[:5]]
    return {**body, "text": text or links[0]["label"], "links": [*links, *(body.get("links") or [])]}


@app.post("/api/action/<action>")
def api_action(action: str) -> Response | tuple[Response, int]:
    body = request.get_json(force=True) or {}
    if action == "add":
        body = with_pasted_links(body)
    try:
        state = store.apply(action, body)
    except (ActionError, KeyError, IndexError, ValueError) as e:
        return jsonify({"error": str(e) or "That didn't work."}), 400
    return jsonify(Store.view(state))


@app.post("/api/breakdown/<task_id>")
def api_breakdown(task_id: str) -> Response | tuple[Response, int]:
    state = store.load()
    task = state["tasks"].get(task_id)
    if not task:
        return jsonify({"error": "That task is no longer on your list."}), 404
    if not task.get("steps"):
        record_ids = {link["record_id"] for link in task.get("links", [])}
        records: list[dict[str, Any]] = []
        if state.get("last_raw_dir"):
            records_file = Path(state["last_raw_dir"]) / "records.json"
            if records_file.exists():
                records = [r for r in json.loads(records_file.read_text())["records"] if r["id"] in record_ids]
        try:
            steps, cost = break_down(task["title"], records)
        except (PlanError, ClaudeCLIError, ValueError, OSError) as e:
            return jsonify({"error": f"Couldn't break this down: {e}"[:300]}), 502
        state = store.apply("set_steps", {"task": task_id, "steps": steps})
        store.update(lambda s: s.__setitem__("cost_usd_total", round(s.get("cost_usd_total", 0.0) + cost, 4)))
    return jsonify(Store.view(state))


@app.post("/api/context/<task_id>")
def api_context(task_id: str) -> Response | tuple[Response, int]:
    note = str((request.get_json(force=True) or {}).get("text", "")).strip()
    task = store.load()["tasks"].get(task_id)
    if not task:
        return jsonify({"error": "That task is no longer on your list."}), 404
    if not note:
        return jsonify({"error": "Type something first."}), 400
    try:
        waiting_for, cost = interpret_context(task["title"], note)
    except (PlanError, ClaudeCLIError, ValueError, OSError):
        waiting_for, cost = None, 0.0  # still keep the note; it just won't park the task
    try:
        state = store.apply("add_context", {"task": task_id, "text": note, "waiting_for": waiting_for})
    except ActionError as e:
        return jsonify({"error": str(e)}), 400
    store.update(lambda s: s.__setitem__("cost_usd_total", round(s.get("cost_usd_total", 0.0) + cost, 4)))
    return jsonify({**Store.view(state), "waiting_for": waiting_for})


@app.post("/api/remind")
def api_remind() -> Response | tuple[Response, int]:
    """Set a reminder from plain words ("remind me to call Sam Friday at 3pm"): it waits, then comes back on top."""
    body = request.get_json(force=True) or {}
    text = str(body.get("text", "")).strip()[:500]
    if not text:
        return jsonify({"error": "Type something first."}), 400
    try:
        tz = ZoneInfo(str(body.get("tz") or "UTC"))
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo("UTC")
    now_local = datetime.now(tz).replace(tzinfo=None)
    try:
        title, at, event, cost = parse_reminder(text, now_local, str(tz))
    except (PlanError, ClaudeCLIError, ValueError, OSError) as e:
        return jsonify({"error": f"Couldn't read that reminder: {e}"[:300]}), 502
    store.update(lambda s: s.__setitem__("cost_usd_total", round(s.get("cost_usd_total", 0.0) + cost, 4)))
    if at is None and event:
        # Waits like a context note does: the next check of your messages brings it back once it happens.
        state = store.apply("remind", {"text": title, "event": event, "request": text})
        return jsonify({**Store.view(state), "reminder": {"title": title, "label": f"when {event}"}})
    if at is None:
        return jsonify({"error": "When should I remind you? Add a time, like \"tomorrow at 10\"."}), 400
    if at <= now_local:
        return jsonify({"error": "That time has already passed."}), 400
    label = at.strftime("%a %b %-d, %-I:%M %p") if at.date() != now_local.date() else at.strftime("%-I:%M %p today")
    state = store.apply("remind", {"text": title, "remind_at": at.replace(tzinfo=tz).isoformat(), "label": label, "request": text})
    return jsonify({**Store.view(state), "reminder": {"title": title, "label": label}})


def help_message(task: dict[str, Any]) -> str:
    """The first message of a help chat: the task, with everything the app knows about it."""
    lines = [
        f'I need help with this to-do from my What\'s Next list: "{task["title"]}"',
        "",
        "Help me get it done: work out what it involves, do what you can yourself, and tell me what's left for me.",
    ]
    steps = task.get("steps") or []
    if steps:
        lines += ["", "Steps so far:"] + [f"- [{'x' if s.get('checked') else ' '}] {s['text']}" for s in steps]
    notes = task.get("notes") or []
    if notes:
        lines += ["", "My notes on it:"] + [f"- {n['text']}" for n in notes]
    links = task.get("links") or []
    if links:
        lines += ["", "Where it came from:"]
        for link in links:
            preview = str(link.get("preview") or "").strip().replace("\n", " ")[:300]
            lines.append(f"- {link.get('label') or link.get('kind') or 'Source'}: {link.get('url') or ''}" + (f'\n  "{preview}"' if preview else ""))
    return "\n".join(lines)


def _chat_json(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    req = urllib.request.Request(
        f"{CHAT_URL}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"} if body is not None else {},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read() or b"{}")


def help_chat_name(task: dict[str, Any]) -> str:
    return f"Help: {task['title']}"[:60]


def existing_help_chat(task: dict[str, Any], chats: list[dict[str, Any]]) -> str | None:
    """The help chat already started for this to-do, if it still exists: the one remembered on the task, else (for
    chats started before the app remembered them) the one with its "Help: ..." name."""
    ids = {c.get("chat_id") for c in chats}
    if task.get("help_chat_id") in ids:
        return task["help_chat_id"]
    name = help_chat_name(task)
    for chat in chats:
        if chat.get("title") == name or (chat.get("labels") or {}).get("display_name") == name:
            return chat.get("chat_id")
    return None


def show_chat(chat_id: str, client_id: str) -> bool:
    """Bring the chat to the front on the screen the click came from (raising its window, else opening one)."""
    try:
        args = ShowArgs(
            app=AppName("chat"),
            path=WindowPath(f"/?chat={chat_id}"),
            client=ClientId(client_id) if client_id else None,
        )
    except InvalidLayoutValueError:
        return False
    shell = ShellLayoutClient(shell_url=shell_base_url(), requester=None, timeout_seconds=30)
    try:
        shell.show(args)
    except ShellOpError:
        return False
    return True


def _remember_help_chat(task_id: str, chat_id: str) -> None:
    def put(state: dict[str, Any]) -> None:
        if task_id in state["tasks"]:
            state["tasks"][task_id]["help_chat_id"] = chat_id
    store.update(put)


@app.post("/api/help/<task_id>")
def api_help(task_id: str) -> Response | tuple[Response, int]:
    """Open this to-do's help chat: bring the existing one to the front, else start a new agent chat briefed with
    the to-do's sources, steps and notes (it opens on screen by itself)."""
    task = store.load()["tasks"].get(task_id)
    if task is None:
        return jsonify({"error": "That to-do is gone."}), 404
    client_id = str((request.get_json(silent=True) or {}).get("client") or "")
    try:
        chats = _chat_json("GET", "/api/chats").get("chats", [])
        existing = existing_help_chat(task, chats)
        if existing:
            if task.get("help_chat_id") != existing:
                _remember_help_chat(task_id, existing)
            if not show_chat(existing, client_id):
                return jsonify({"error": "Couldn't bring that chat up. It's in your chat list."}), 502
            return jsonify({"chat_id": existing, "existing": True})
        # The briefing goes as an ordinary message once the chat is up, not with the create: the chat list ranks a
        # chat by its last message, and a message riding the create is never counted, so the new chat would sit at
        # the bottom of the list instead of the top.
        created = _chat_json("POST", "/api/chats/create", {
            "name": help_chat_name(task), "labels": {"auto_open": "true"},
        })
    except urllib.error.HTTPError as e:
        return jsonify({"error": f"Couldn't start a chat: {e.read().decode(errors='replace')[:200]}"}), 502
    except (urllib.error.URLError, OSError, ValueError) as e:
        return jsonify({"error": f"Couldn't start a chat: {e}"[:300]}), 502
    chat_id = created.get("chat_id")
    if chat_id:
        _remember_help_chat(task_id, chat_id)
        threading.Thread(target=deliver_help_message, args=(chat_id, help_message(task)), daemon=True).start()
    return jsonify({"chat_id": chat_id, "existing": False})


# Answers that mean the new chat is not up yet (or not listed yet), so the briefing is tried again.
_NOT_READY_STATUSES = {404, 409, 503}
HELP_DELIVERY_TIMEOUT_SECONDS = 300.0
HELP_DELIVERY_RETRY_SECONDS = 2.0


def deliver_help_message(chat_id: str, message: str, sleep: Any = None, clock: Any = None) -> bool:
    """Send a new help chat its briefing as soon as the chat takes messages; True once it was accepted."""
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    deadline = clock() + HELP_DELIVERY_TIMEOUT_SECONDS
    while True:
        try:
            # A message sent while the chat is still starting is held and delivered later, uncounted, so wait for
            # the chat to be listed (its agent is up) before sending.
            listed = {c.get("chat_id") for c in _chat_json("GET", "/api/chats").get("chats", [])}
            if chat_id in listed:
                _chat_json("POST", f"/api/chats/{chat_id}/message", {"message": message})
                return True
        except urllib.error.HTTPError as e:
            if e.code not in _NOT_READY_STATUSES:
                print(f"help chat {chat_id}: briefing refused ({e.code})", flush=True)
                return False
        except (urllib.error.URLError, OSError) as e:
            print(f"help chat {chat_id}: briefing not sent yet ({e})", flush=True)
        if clock() >= deadline:
            print(f"help chat {chat_id}: gave up sending the briefing", flush=True)
            return False
        sleep(HELP_DELIVERY_RETRY_SECONDS)


@app.get("/record/<path:record_id>")
def raw_record(record_id: str) -> Response:
    """The saved original a link came from, as fetched."""
    state = store.load()
    if not state.get("last_raw_dir"):
        abort(404)
    for r in json.loads((Path(state["last_raw_dir"]) / "records.json").read_text())["records"]:
        if r["id"] == record_id:
            return Response(json.dumps(r, indent=2, ensure_ascii=False), mimetype="application/json")
    abort(404)


@app.route("/_static/<basename>")
def shell_module(basename: str) -> Response:
    # The two shell-built modules and nothing else: a name that is not one of
    # them is a 404, so this route can never read outside that directory.
    if basename not in SHELL_STATIC_MODULE_NAMES:
        abort(404)
    module_path = SHELL_STATIC_MODULES_DIR / basename
    if not module_path.is_file():
        abort(404)
    # Flask resolves a relative path against the app's own directory, not the cwd.
    return send_file(module_path.absolute(), mimetype="text/javascript")


@app.route("/health")
def health() -> Response:
    return Response('{"status": "ok"}', mimetype="application/json")


def main() -> None:
    run_simple(
        "127.0.0.1", PORT, app, threaded=True, use_reloader=False, use_debugger=False
    )


if __name__ == "__main__":
    main()
