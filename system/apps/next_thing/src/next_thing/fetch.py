"""Pull the raw records the task list is built from: Slack, Fellow, Notion, Google Docs, calendar.

Every call goes through ``latchkey curl``, which attaches the user's connected
credentials. Each source's raw responses are written unchanged under
``<data dir>/raw/<run stamp>/`` so a later change in processing never needs a
refetch, and each normalized record keeps a reference back to its origin.

"""

import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

SLACK_LOOKBACK_DAYS = 14
FELLOW_NOTE_LOOKBACK_DAYS = 14
FELLOW_NOTE_TEXT_LIMIT = 4000
FELLOW_MAX_PAGES = 10
SLACK_WORKSPACE_URL = "https://imbue-ai.slack.com"
FELLOW_BASE = "https://imbue.fellow.app"
NOTION_MCP_URL = "https://mcp.notion.com/mcp"
NOTION_URL_RE = re.compile(r"https://(?:app\.notion\.com|www\.notion\.so|notion\.so)/[^\s|>]+")
GDOC_URL_RE = re.compile(r"https://docs\.google\.com/document/d/([A-Za-z0-9_-]{20,})")
GDOC_LOOKBACK_DAYS = 14
GDOC_MAX_DOCS = 25
GDOC_TEXT_LIMIT = 5000
DRIVE_FILES = "https://www.googleapis.com/drive/v3/files"


class FetchError(RuntimeError):
    pass


# What one source can fail with; any of these skips that source for this check.
SOURCE_ERRORS = (FetchError, subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError)


def _curl(args: list[str], timeout: int = 60) -> tuple[str, str]:
    """Run ``latchkey curl`` and return (body, headers)."""
    proc = subprocess.run(
        ["latchkey", "curl", "-s", "-S", "-D", "/dev/stderr", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise FetchError(f"request failed ({proc.returncode}): {proc.stderr.strip()[-300:]}")
    return proc.stdout, proc.stderr


def _json(args: list[str]) -> Any:
    body, _ = _curl(args)
    try:
        data = json.loads(body)
    except json.JSONDecodeError as e:
        raise FetchError(f"not JSON: {body[:200]}") from e
    if isinstance(data, dict) and data.get("latchkeyError"):
        raise FetchError(str(data.get("error")))
    return data


class FetchResult(BaseModel):
    model_config = ConfigDict(frozen=False)

    stamp: str
    raw_dir: Path
    records: list[dict[str, Any]] = Field(default_factory=list)
    errors: dict[str, str] = Field(default_factory=dict)


# ---------- Slack ----------


def _slack_search(query: str, page: int) -> dict[str, Any]:
    return _json(
        [
            "-G",
            "https://slack.com/api/search.messages",
            "--data-urlencode", f"query={query}",
            "--data-urlencode", "count=100",
            "--data-urlencode", f"page={page}",
            "--data-urlencode", "sort=timestamp",
        ]
    )


def fetch_slack(raw_dir: Path) -> list[dict[str, Any]]:
    after = (datetime.now() - timedelta(days=SLACK_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    raw: dict[str, Any] = {}
    first = _slack_search(f"from:me after:{after}", 1)
    if not first.get("ok"):
        raise FetchError(f"Slack: {first.get('error')}")
    raw["from_me_p1"] = first
    matches = first["messages"]["matches"]
    my_id = matches[0]["user"] if matches else None
    queries = {"from_me_p2": (f"from:me after:{after}", 2), "to_me": (f"to:me after:{after}", 1)}
    if my_id:
        queries["mentions"] = (f"<@{my_id}> after:{after}", 1)
    with ThreadPoolExecutor(4) as pool:
        futures = {k: pool.submit(_slack_search, q, p) for k, (q, p) in queries.items()}
        for k, f in futures.items():
            raw[k] = f.result()
    (raw_dir / "slack.json").write_text(json.dumps({"my_user_id": my_id, "responses": raw}))

    records: dict[str, dict[str, Any]] = {}
    for key, resp in raw.items():
        for m in resp.get("messages", {}).get("matches", []):
            text = (m.get("text") or "").strip()
            if not text:
                continue
            ch = m.get("channel") or {}
            rid = f"slack:{ch.get('id')}:{m.get('ts')}"
            where = "DM" if ch.get("is_im") else ("group DM" if ch.get("is_mpim") else f"#{ch.get('name')}")
            records[rid] = {
                "id": rid,
                "source": "slack",
                "kind": "mine" if key.startswith("from_me") else "to_me",
                "when": datetime.fromtimestamp(float(m["ts"]), timezone.utc).isoformat(),
                "where": where,
                "who": m.get("username") or m.get("user"),
                "text": text,
                "url": m.get("permalink"),
            }
    return sorted(records.values(), key=lambda r: r["when"])


# ---------- Fellow ----------


def fetch_fellow(raw_dir: Path) -> list[dict[str, Any]]:
    pages: list[Any] = []
    items: list[dict[str, Any]] = []
    cursor = None
    for _ in range(FELLOW_MAX_PAGES):
        body: dict[str, Any] = {
            "filters": {"scope": "assigned_to_me", "completed": False, "archived": False},
            "order_by": "created_at_desc",
            "pagination": {"page_size": 50, **({"cursor": cursor} if cursor else {})},
        }
        resp = _json(
            ["-X", "POST", f"{FELLOW_BASE}/api/v1/action_items", "-H", "Content-Type: application/json", "-d", json.dumps(body)]
        )
        pages.append(resp)
        block = resp.get("action_items") or {}
        data = block.get("data") or []
        items.extend(data)
        cursor = (block.get("page_info") or {}).get("cursor")
        if not cursor or len(data) < 50:
            break

    note_ids = sorted({i["note_id"] for i in items if i.get("note_id")})

    def note(nid: str) -> tuple[str, Any]:
        # Fellow answers 502 when asked for many notes at once; back off and retry.
        for attempt in range(4):
            try:
                return nid, _json([f"{FELLOW_BASE}/api/v1/note/{nid}"])
            except FetchError as e:
                if attempt == 3:
                    return nid, {"error": str(e)}
                time.sleep(1.5 * (attempt + 1))
        return nid, {"error": "unreachable"}

    with ThreadPoolExecutor(4) as pool:
        notes = dict(pool.map(note, note_ids))
    (raw_dir / "fellow.json").write_text(json.dumps({"action_item_pages": pages, "notes": notes}))

    records = []
    for i in items:
        n = (notes.get(i.get("note_id")) or {}).get("note") or {}
        guid = n.get("event_guid")
        records.append(
            {
                "id": f"fellow:{i['id']}",
                "source": "fellow",
                "kind": "action_item",
                "when": i.get("created_at"),
                "where": f"Fellow: {n.get('title') or 'meeting'}"
                + (f", {n['event_start'][:10]}" if n.get("event_start") else ""),
                "who": None,
                "text": i.get("text"),
                "due": i.get("due_date"),
                "url": f"{FELLOW_BASE}/meetings/{guid}/" if guid else f"{FELLOW_BASE}/action-items",
            }
        )
    # Recent meeting notes themselves: what was discussed, not only the action items.
    cutoff = (datetime.now(timezone.utc) - timedelta(days=FELLOW_NOTE_LOOKBACK_DAYS)).isoformat()
    for nid, payload in notes.items():
        n = (payload or {}).get("note") or {}
        if not n.get("event_guid") or (n.get("event_start") or "") < cutoff:
            continue
        records.append(
            {
                "id": f"fellow-note:{nid}",
                "source": "fellow",
                "kind": "meeting_note",
                "when": n.get("event_start"),
                "where": f"Fellow: {n.get('title') or 'meeting'}, {n['event_start'][:10]}",
                "who": None,
                "text": (n.get("content_markdown") or "")[:FELLOW_NOTE_TEXT_LIMIT],
                "url": f"{FELLOW_BASE}/meetings/{n['event_guid']}/",
            }
        )
    return records


# ---------- Notion ----------


class NotionSession:
    def __init__(self) -> None:
        _, headers = _curl(
            [
                "-X", "POST", NOTION_MCP_URL,
                "-H", "Content-Type: application/json",
                "-H", "Accept: application/json, text/event-stream",
                "-d", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "next-thing", "version": "1"}}}),
            ]
        )
        m = re.search(r"(?im)^mcp-session-id:\s*(\S+)", headers)
        if not m:
            raise FetchError("Notion: no session")
        self.session_id = m.group(1)
        self._id = 1
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _post(self, payload: dict[str, Any]) -> str:
        body, _ = _curl(
            [
                "-X", "POST", NOTION_MCP_URL,
                "-H", "Content-Type: application/json",
                "-H", "Accept: application/json, text/event-stream",
                "-H", f"Mcp-Session-Id: {self.session_id}",
                "-H", "MCP-Protocol-Version: 2025-06-18",
                "-d", json.dumps(payload),
            ]
        )
        return body

    def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        self._id += 1
        body = self._post({"jsonrpc": "2.0", "id": self._id, "method": "tools/call", "params": {"name": tool, "arguments": arguments}})
        for line in body.splitlines():
            if line.startswith("data: "):
                msg = json.loads(line[6:])
                if "error" in msg:
                    raise FetchError(f"Notion {tool}: {msg['error']}")
                content = msg.get("result", {}).get("content") or []
                text = "".join(c.get("text", "") for c in content if c.get("type") == "text")
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return text
        raise FetchError(f"Notion {tool}: empty response")


def fetch_notion(raw_dir: Path, linked_urls: list[str]) -> list[dict[str, Any]]:
    """Notion meeting notes from the last two weeks, plus every page linked from Slack or Fellow."""
    session = NotionSession()
    raw: dict[str, Any] = {}
    raw["meeting_notes"] = session.call(
        "notion-query-meeting-notes",
        {"filter": {"operator": "and", "filters": [{"property": "created_time", "filter": {
            "operator": "date_is_within", "value": {"type": "relative", "value": "custom", "direction": "past", "unit": "day", "count": 14}}}]}},
    )
    pages: dict[str, Any] = {}
    for url in linked_urls[:25]:
        try:
            pages[url] = session.call("notion-fetch", {"id": url})
        except FetchError as e:
            pages[url] = {"error": str(e)}
    raw["pages"] = pages
    (raw_dir / "notion.json").write_text(json.dumps(raw))

    records = []
    for url, page in pages.items():
        if not isinstance(page, dict) or "error" in page:
            continue
        text = page.get("text") or page.get("content") or json.dumps(page)
        records.append(
            {
                "id": f"notion:{url}",
                "source": "notion",
                "kind": "page",
                "when": None,
                "where": "Notion",
                "who": None,
                "title": page.get("title"),
                "text": text[:3000],
                "url": page.get("url") or url,
            }
        )
    meeting_rows = raw["meeting_notes"].get("results", []) if isinstance(raw["meeting_notes"], dict) else []
    for row in meeting_rows:
        records.append(
            {
                "id": f"notion-meeting:{row.get('id') or row.get('url')}",
                "source": "notion",
                "kind": "meeting_note",
                "when": row.get("created_time"),
                "where": "Notion meeting notes",
                "who": None,
                "title": row.get("title"),
                "text": json.dumps(row)[:3000],
                "url": row.get("url"),
            }
        )
    return records


# ---------- Google Docs ----------


def fetch_gdocs(raw_dir: Path, linked_ids: list[str]) -> list[dict[str, Any]]:
    """Docs you opened or edited in the last two weeks, plus any doc linked from Slack or Fellow."""
    since = (datetime.now(timezone.utc) - timedelta(days=GDOC_LOOKBACK_DAYS)).strftime("%Y-%m-%dT%H:%M:%S")
    listing = _json(
        [
            "-G", DRIVE_FILES,
            "--data-urlencode", f"q=mimeType='application/vnd.google-apps.document' and trashed=false and modifiedTime > '{since}'",
            "--data-urlencode", "orderBy=modifiedTime desc",
            "--data-urlencode", "pageSize=100",
            "--data-urlencode", "fields=files(id,name,modifiedTime,viewedByMeTime,modifiedByMeTime,webViewLink,owners(displayName))",
        ]
    )
    if "error" in listing:
        raise FetchError(f"Google Docs: {listing['error']}")
    # Only docs you have touched yourself in the window: a doc someone else edits that you never opened is not yours to act on.
    mine = [
        f for f in listing.get("files", [])
        if max(f.get("viewedByMeTime") or "", f.get("modifiedByMeTime") or "") > since
    ]
    files = {f["id"]: f for f in mine[:GDOC_MAX_DOCS]}
    for doc_id in linked_ids[:10]:
        if doc_id not in files:
            try:
                files[doc_id] = _json([f"{DRIVE_FILES}/{doc_id}", "-G", "--data-urlencode",
                                       "fields=id,name,modifiedTime,viewedByMeTime,modifiedByMeTime,webViewLink,owners(displayName)"])
            except FetchError:
                continue

    def export(doc_id: str) -> tuple[str, str]:
        body, _ = _curl(["-G", f"{DRIVE_FILES}/{doc_id}/export", "--data-urlencode", "mimeType=text/plain"])
        if body.lstrip().startswith("{") and '"error"' in body[:200]:
            return doc_id, ""
        return doc_id, body.lstrip("\ufeff")

    with ThreadPoolExecutor(4) as pool:
        texts = dict(pool.map(export, [i for i in files if "error" not in files[i]]))
    (raw_dir / "gdocs.json").write_text(json.dumps({"listing": listing, "files": files, "texts": texts}))

    return [
        {
            "id": f"gdoc:{doc_id}",
            "source": "gdocs",
            "kind": "doc",
            "when": f.get("modifiedTime"),
            "where": f"Google Doc: {f.get('name')}",
            "who": ", ".join(o.get("displayName", "") for o in f.get("owners", [])),
            "title": f.get("name"),
            "text": texts[doc_id][:GDOC_TEXT_LIMIT],
            "url": f.get("webViewLink") or f"https://docs.google.com/document/d/{doc_id}/edit",
        }
        for doc_id, f in files.items()
        if texts.get(doc_id)
    ]


# ---------- A link pasted into a new to-do ----------

LINK_PATTERN = re.compile(r"https?://[^\s<>\"']+")
# A Google file's id in its address, and what kind of file each path holds.
GOOGLE_FILE = re.compile(r"https://(?:docs|drive)\.google\.com/(document|spreadsheets|presentation|forms|file)/d/([\w-]+)")
GOOGLE_KINDS = {"document": "doc", "spreadsheets": "sheet", "presentation": "slides", "forms": "form", "file": "file"}
SITE_KINDS = {"slack.com": "slack", "notion.so": "notion", "notion.site": "notion", "github.com": "github",
              "figma.com": "figma", "linear.app": "linear", "zoom.us": "zoom", "fellow.app": "fellow"}


def split_links(text: str) -> tuple[str, list[str]]:
    """The text with its links taken out (and the punctuation they leave behind), and the links in order."""
    urls = [url.rstrip(".,;:!?)]") for url in LINK_PATTERN.findall(text)]
    rest = LINK_PATTERN.sub(" ", text)
    rest = re.sub(r"\s+", " ", rest).strip(" -:,;|")
    return rest, urls


def describe_link(url: str) -> dict[str, str]:
    """What a pasted link is, as a to-do's source: its kind and a label. A Google file is labelled with its own name,
    asked of Drive with the user's connected account; when that cannot be read, or for any other site, the label says
    what and where it is."""
    google = GOOGLE_FILE.match(url)
    if google:
        kind = GOOGLE_KINDS[google.group(1)]
        try:
            info = _json([f"{DRIVE_FILES}/{google.group(2)}", "-G", "--data-urlencode", "fields=name"])
            name = str(info.get("name") or "") if isinstance(info, dict) and "error" not in info else ""
        except SOURCE_ERRORS:
            name = ""
        return {"kind": kind, "label": name or f"Google {kind}", "url": url}
    host = re.sub(r"^www\.", "", url.split("/")[2].lower()) if url.count("/") >= 2 else url
    site = next((k for domain, k in SITE_KINDS.items() if host == domain or host.endswith("." + domain)), None)
    path = "/".join(part for part in url.split("/")[3:] if part)[:80]
    return {"kind": site or "link", "label": f"{host}/{path}" if path else host, "url": url}


# ---------- Calendar ----------


def fetch_calendar(raw_dir: Path) -> list[dict[str, Any]]:
    start = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    resp = _json(
        [
            "-G", "https://www.googleapis.com/calendar/v3/calendars/primary/events",
            "--data-urlencode", f"timeMin={start.isoformat()}",
            "--data-urlencode", f"timeMax={(start + timedelta(days=3)).isoformat()}",
            "--data-urlencode", "singleEvents=true",
            "--data-urlencode", "orderBy=startTime",
        ]
    )
    if "error" in resp:
        raise FetchError(f"Calendar: {resp['error']}")
    (raw_dir / "calendar.json").write_text(json.dumps(resp))
    return [
        {
            "id": f"calendar:{e.get('id')}",
            "source": "calendar",
            "kind": "event",
            "when": e["start"].get("dateTime") or e["start"].get("date"),
            "where": "Calendar",
            "who": ", ".join(a.get("email", "") for a in e.get("attendees", [])[:6]),
            "text": e.get("summary") or "",
            "url": e.get("htmlLink"),
        }
        for e in resp.get("items", [])
    ]


# ---------- all together ----------


def fetch_all(data_dir: Path) -> FetchResult:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    raw_dir = data_dir / "raw" / stamp
    raw_dir.mkdir(parents=True, exist_ok=True)
    result = FetchResult(stamp=stamp, raw_dir=raw_dir)

    with ThreadPoolExecutor(3) as pool:
        jobs = {
            "slack": pool.submit(fetch_slack, raw_dir),
            "fellow": pool.submit(fetch_fellow, raw_dir),
            "calendar": pool.submit(fetch_calendar, raw_dir),
        }
        for name, job in jobs.items():
            try:
                result.records.extend(job.result())
            except SOURCE_ERRORS as e:  # one source down must not block the rest
                result.errors[name] = str(e)

    linked_docs: list[str] = []
    for r in result.records:
        for doc_id in GDOC_URL_RE.findall(r.get("text") or ""):
            if doc_id not in linked_docs:
                linked_docs.append(doc_id)
    try:
        result.records.extend(fetch_gdocs(raw_dir, linked_docs))
    except SOURCE_ERRORS as e:
        result.errors["Google Docs"] = str(e)

    linked = []
    for r in result.records:
        for u in NOTION_URL_RE.findall(r.get("text") or ""):
            u = u.split("?")[0]
            if u not in linked:
                linked.append(u)
    try:
        result.records.extend(fetch_notion(raw_dir, linked))
    except SOURCE_ERRORS as e:
        result.errors["notion"] = str(e)

    (raw_dir / "records.json").write_text(json.dumps({"records": result.records, "errors": result.errors}, indent=1))
    return result

