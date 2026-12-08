---
title: "What's Next"
description: "Reads your Slack, meeting notes, Notion, Google Docs and calendar and tells you the one thing to do next, with a short to-do list you check off."
thumbnail: "template.svg"
version: v1
format: v2
---

# What's Next

This file is the manifest for the **What's Next** template (slug:
`whats-next`). It is the one document a future agent reads to understand,
present, and adapt this template. If you are an agent in a workspace that was
created from this template, this file is your script: read all of it, then
follow "How to adapt it" below.

## What it is

Reads your Slack, meeting notes, Notion, Google Docs and calendar and tells you the one thing to do next, with a short to-do list you check off.

What's Next is a focus tool: one window that shows the single thing you should do next, with a short list of to-dos behind it. It reads the last two weeks of your work -- Slack messages from and to you, Fellow action items and meeting notes, the Notion pages and Google Docs those link to, Notion meeting notes, and your Google Calendar -- and asks Claude to turn that into a to-do list. Claude only ever adds to the list: it never drops or rewords a to-do that is already there. Only you check things off or delete them. You can add your own to-dos (paste a link and it becomes the to-do's source), set reminders in plain words ("remind me to call Sam Friday at 3pm"), ask for a to-do to be broken into steps, drag one onto another to park it in Waiting until the first is done, and open a help chat in Imbue Studio that starts with a briefing about that to-do.

## How it works

The snapshot includes these paths (each is a repo-root-relative path copied
from the original agent onto a clean default-workspace-template base):

- `system/apps/next_thing/`
- `system/supervisord.conf.d/next-thing.conf`

- `system/apps/next_thing/` -- the app itself, a Python package (`next-thing`): a Flask backend (`runner.py`) serving a single-page frontend (`assets/index.html`, with its bundled Figtree font). `fetch.py` pulls each source through `latchkey curl` (Slack search, Fellow's API, the Notion MCP server, Google Drive and Google Calendar) and saves every raw response under `data/.apps/next-thing/` before anything is derived from it; `plan.py` asks Claude for the task list, step breakdowns, reminder parsing and Waiting notes through `claude_p.py` (headless `claude -p`); `store.py` keeps the to-do list and applies the user's actions. `app.toml` registers it as the "What's Next" window, with `icon.svg` as its icon.
- `system/supervisord.conf.d/next-thing.conf` -- the supervisord program `next-thing`. It syncs the app's own venv (`uv sync --locked --project system/apps/next_thing`), registers the app with `forward_port.py` at `http://localhost:8080`, and runs it. The app listens on 127.0.0.1:8080 (`NEXT_THING_PORT` overrides it), and the shell stops it a minute after its last window closes and starts it again on the next request.

At runtime: opening the window loads `/api/state`; if the last check is more than an hour old it starts a refresh in a background thread. Each refresh fetches every source (one failing source is skipped and noted, the rest still count), saves the raw responses, then has Claude merge new to-dos into the existing list. "Ask for help" creates a chat through the workspace's chat app at `http://127.0.0.1:8010` and brings its window forward through the shell's layout API.

## Recipe

This template is version `v1`. It is not a fork of the
workspace it came from -- it is DERIVED from it by a recipe: include these
paths, leave these out, apply these published-version rules. An update re-runs
the recipe against the current workspace and publishes the result as the next
version, so anything excluded stays excluded even though it still exists in the
source workspace.

The recipe is machine-read, so it lives in the sibling
[`template.toml`](template.toml) -- its `[recipe]` table -- along with
the structured requirements and the environment this template needs
installed. That file is authoritative for all of it; this one holds the prose.

## Requirements

Everything the adopting agent must deal with before this template is really
theirs. Two kinds of entry, handled at different times:

- **Activation** -- what must be SET UP before anything runs, in the
  machine-readable `requires_` forms below. The adopting agent acts on these
  ITSELF, first, before asking anything.
- **Adaptation** -- what must be DECIDED or REWIRED, in prose. Worked through
  interactively with the user, after activation.


- requires_permission: slack-api / slack-read-all (searches the user's own Slack messages and messages to or mentioning them, last 14 days; user-approved, the adopting agent initiates it during setup)
- requires_permission: google-calendar-api / google-calendar-read-events (reads the primary calendar's upcoming events)
- requires_permission: google-drive-api / google-drive-read-all (finds recently touched Google Docs and exports linked Docs as text)
- requires_permission: notion-mcp-api / notion-mcp-read-all (optional source: fetches linked Notion pages and Notion meeting notes over Notion's MCP server)
- requires_permission: custom_https_imbue_fellow_app / any (optional source: Fellow action items and meeting notes, through a custom latchkey connection to the org's Fellow API with a Fellow API key)
- requires_llm: calls Claude keyless through headless `claude -p` on the workspace's Claude subscription (Sonnet plans the list, Haiku does breakdowns and reminders); an adopter that only has an ANTHROPIC_API_KEY must switch `claude_p.py` to the keyed path per use-ai-integration

Every source is skipped (with a note in the app) when its connection is missing, so the app runs with any subset; Slack and Calendar carry most of the value.

- **Fellow workspace is hardcoded.** `fetch.py` (`FELLOW_BASE`) and `runner.py` (`_user_first_name`) call `https://imbue.fellow.app`. Adopters at Imbue keep it. Anyone else changes both to their own `<org>.fellow.app` and connects that host in latchkey, or drops Fellow (it is then skipped).
- **Slack workspace URL is hardcoded.** `fetch.py` sets `SLACK_WORKSPACE_URL` to Imbue's Slack. Adopters outside Imbue point it at their own workspace URL; search itself uses whichever Slack account latchkey has connected.
- **The help chat assumes Imbue Studio's chat app.** "Ask for help" posts to the chat app at `http://127.0.0.1:8010` (`NEXT_THING_CHAT_URL` overrides it). On a stock workspace this works as is; elsewhere point it at the chat service or hide the button.

## Environment

What this template needs INSTALLED, beyond what the template already has.
Declared in `template.toml`'s `[environment]` table; an adopting agent
converges it at ITS OWN pinned apt snapshot timestamp, so package versions come
out consistent with the rest of that agent's environment rather than frozen to
whatever this publisher happened to have.

Nothing extra -- runs on the stock workspace environment. (`latchkey` and the `claude` CLI, which the app shells out to, are both part of the stock workspace; its Python dependencies install into its own venv from its lock file when the program starts.)

## How to adapt it

Instructions for the NEXT agent -- the one adapting this template into a
new agent. This is the `use-template` skill's template path; in short:

1. Read this entire file first, especially "Requirements" below. It holds two
   kinds of entry and they are handled at different times: the machine-readable
   `requires_` lines are ACTIVATION (set them up before anything runs), and
   the prose bullets are ADAPTATION (decide or rewire them afterwards).
2. Present the template to the user in plain, non-technical language: what
   it is, what it does, and what it needs from them (name the activation
   requirements).
3. Ask whether they want to use the same connectors (e.g. their own Slack).
   If YES: ACTIVATE FIRST -- initiate every `requires_permission` line NOW
   via a latchkey permission request (see the `connect-external-service` skill; the request
   opens the approval/login flow in the Imbue Studio app), wire up any
   `requires_secret` values, start the services, and get the app showing
   THE USER'S OWN DATA. Done for a data-backed app means the user can open it
   and see their own data -- NOT that a service starts or an endpoint returns
   200. Then tell them it is live and to take a look.
4. Only AFTER that (or immediately, if they chose different connectors -- the
   swap is then the first adaptation) ask: "How do you want to adapt it?"
5. Work through each requirement interactively, one at a time. Translate each
   into plain language, ask for a decision only when you genuinely need one,
   and resolve the obvious ones yourself.
6. When done, append a dated entry to "Adaptation history" below (never
   rewrite earlier entries) and commit.

## Publication history

This template's changelog: what each published version changed. The PUBLISHER
appends one entry per version (newest last); earlier entries are never rewritten.
This is distinct from "Adaptation history" below, which is the ADOPTERS' log.

### v1 (2026-12-08) -- first version: the What's Next window with Slack, Fellow, Notion, Google Docs and Calendar sources, Claude planning, Waiting, reminders and help chats

## Adaptation history

Each agent that adapts this template appends one dated entry below. Earlier
entries are never rewritten.
