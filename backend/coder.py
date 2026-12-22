"""Coding sessions: the model runs here on the server, and its tools run on a paired device through the encore agent.

A session belongs to one device and working folder. Each user prompt starts a turn that runs in the
background (closing the dashboard doesn't stop it); the dashboard follows along over Server-Sent Events.
"""
import asyncio
import copy
import hashlib
import json
import logging
import re
import secrets
import time

import httpx

from . import agent, audit, browser, clock, cutoff, db, devices, imagegen, limits, notifications, permissions, previews, providers, tasks, toolbox, usage
from .mcp_manager import manager as mcp

MODES = ("read_only", "ask", "edits", "auto")
WRITE_TOOLS = {"write_file", "edit_file"}
EXEC_TOOLS = {"run_command", "process"}
WEB_TOOL_NAMES = {"web_search", "open_url"}
MODEL_RESULT_CHARS = 30_000      # one tool result, as the model sees it
CHARS_PER_TOKEN = 3
MIN_HISTORY_CHARS = 8_000        # room a session needs besides its system prompt and tools
KEEP_RECENT_TOOL_RESULTS = 6     # never trim these when the context gets tight
TRIM_TO = 0.7                    # when the history outgrows the context, trim it to this share of it
REPEAT_WARN = 2                  # the same call with the same result this often in one request: warn the model
REPEAT_STOP = 4                  # ...this often: clear the repeated steps out and restart it from where it was
MAX_LOOP_RESTARTS = 2            # restarts per request; looping after that takes its tools away so it wraps up
REPEAT_TEMPERATURE = 0.8         # the round after a repeat: at the usual low temperature a stuck model repeats word for word
DEFAULT_CONTEXT_CHARS = 200_000
REPLY_RESERVE_TOKENS = 4096
HELPER_TOOLS = {"list_dir", "read_file", "search", "find_files"}
HELPER_TOOL_BUDGET = 30          # tool calls per helper
MAX_HELPERS = 8                  # helpers one reply can start at once
MAX_WAITING_MESSAGES = 10
VISION_ERROR = re.compile(r"image|vision|multi-?modal|mmproj", re.I)
_captures: set = set()
HELPER_STEPS_SHOWN = 60


def _fn(name, description, properties, required=()):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": list(required)}}}


CODE_TOOLS = [
    _fn("list_dir", "List a directory as a tree (dependency and build folders are skipped).",
        {"path": {"type": "string", "description": "Directory, relative to the working directory (default '.')"},
         "depth": {"type": "integer", "description": "Levels to show, 1-4 (default 2)"}}),
    _fn("read_file", "Read a text file with line numbers. Large files are paged: use offset/limit.",
        {"path": {"type": "string"}, "offset": {"type": "integer", "description": "First line, 1-based"},
         "limit": {"type": "integer", "description": "Number of lines (max 2000)"}}, ["path"]),
    _fn("search", "Search file contents (ripgrep when available). Returns path:line:text matches.",
        {"pattern": {"type": "string", "description": "Regular expression, or plain text with literal=true"},
         "path": {"type": "string", "description": "File or folder to search (default '.')"},
         "glob": {"type": "string", "description": "Only files matching this glob, e.g. '*.py'"},
         "literal": {"type": "boolean"}, "ignore_case": {"type": "boolean"}}, ["pattern"]),
    _fn("find_files", "Find files by name: a glob like '**/*.test.ts' or a plain substring of the file name.",
        {"pattern": {"type": "string"}, "path": {"type": "string", "description": "Folder to search (default '.')"}}, ["pattern"]),
    _fn("write_file", "Create a file or replace its whole content. Parent folders are created.",
        {"path": {"type": "string"}, "content": {"type": "string", "description": "The complete new file content"}}, ["path", "content"]),
    _fn("edit_file", "Replace exact text in an existing file. old_text must match exactly (including indentation) and be unique "
        "unless replace_all is true; include a few surrounding lines to make it unique. Read the file first.",
        {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"},
         "replace_all": {"type": "boolean"}}, ["path", "old_text", "new_text"]),
    _fn("run_command", "Run a shell command in the working directory and return its output and exit code. No stdin or TTY: "
        "use non-interactive flags. Set background=true for servers and watchers, then use the process tool.",
        {"command": {"type": "string"}, "timeout": {"type": "integer", "description": "Seconds before it's killed (default 120, max 3600)"},
         "cwd": {"type": "string", "description": "Run in this subfolder instead"},
         "background": {"type": "boolean", "description": "Start it and return right away with a handle"}}, ["command"]),
    _fn("process", "Manage background processes started with run_command background=true.",
        {"action": {"type": "string", "enum": ["list", "status", "stop"]}, "handle": {"type": "string"}}, ["action"]),
]

DELEGATE_TOOL = _fn(
    "delegate", "Hand a self-contained investigation to a helper agent and get its report back. The helper can list, read "
    "and search files (and use the web when you can), but can't edit files or run commands, and it can't see this "
    "conversation, so say everything it needs: what to find out, where to look, and what to put in the report. Several "
    "delegate calls in one reply run at the same time, on separate GPUs when there are several. Use it for broad searches "
    "and independent questions; make changes yourself.",
    {"task": {"type": "string", "description": "The complete task for the helper"},
     "title": {"type": "string", "description": "A short label for the user, e.g. 'Find the auth middleware'"}}, ["task"])

MODE_TEXT = {
    "read_only": "Mode: read-only. You can explore and read but not change files or run commands. Answer questions, "
                 "explain code, and when asked for changes describe them precisely (with code) instead of making them.",
    "ask": "Mode: the user approves each file change and command before it runs. If they deny one, adjust your plan or ask.",
    "edits": "Mode: file edits apply immediately; the user approves each command before it runs. If they deny one, adjust.",
    "auto": "Mode: autonomous. File edits and commands run without asking, so be careful with anything destructive.",
}

# Live state. Subscribers are SSE queues; runs are turns in progress.
subscribers: dict[str, set] = {}
runs: dict[str, "Run"] = {}
class Run:
    def __init__(self, session: dict):
        self.session = session
        self.task: asyncio.Task | None = None
        self.approvals: dict[str, asyncio.Future] = {}
        self.approval_apps: dict[str, tuple] = {}
        self.app_specs: list = []
        self.inbox: list[tuple[int, dict]] = []
        self.backup: dict | None = None
        self.saved_at = 0.0
        self.plan_calls = 0     # tool calls since the checklist was last updated
        self.last_ok = False    # whether the last tool call worked


# ------------------------------------------------------------------ helpers
def app_specs(mode: str, apps: tuple[list, dict]) -> list:
    specs, mapping = apps
    return [t for t in specs if mode != "read_only" or _app_read_only(mapping.get(t["function"]["name"]))]


def allowed_tools(tools: list, specs: list, mapping: dict) -> dict:
    names = {t["function"]["name"] for t in tools}
    if toolbox.CALL in names:
        names |= {t["function"]["name"] for t in specs}
    return {name: mapping.get(name) for name in names}


def tool_specs(mode: str, web: bool, apps: tuple[list, dict] = ([], {})) -> list:
    tools = [t for t in CODE_TOOLS if mode != "read_only" or t["function"]["name"] not in WRITE_TOOLS | EXEC_TOOLS]
    specs = toolbox.pack(app_specs(mode, apps))
    return (tools + (agent.WEB_TOOLS if web else []) + ([browser.TOOL] if web and browser.available() else []) + specs
            + [DELEGATE_TOOL, agent.PLAN_TOOL, agent.ASK_TOOL])


def app_tools(opts: dict) -> tuple[list, dict]:
    """The connected apps' (MCP servers') tools, when the session has apps on: specs plus a name → (conn, tool) map."""
    return mcp.tool_specs() if opts.get("mcp") else ([], {})


def _app_read_only(entry) -> bool:
    """Whether an app's tool says it only reads (MCP readOnlyHint); unmarked tools count as able to change things."""
    if not entry:
        return False
    conn, name = entry
    tool = next((t for t in conn.tools if t.name == name), None)
    return permissions.read_only(tool)


def helper_tool_specs(web: bool) -> list:
    return [t for t in CODE_TOOLS if t["function"]["name"] in HELPER_TOOLS] + (agent.WEB_TOOLS if web else [])


def needs_approval(mode: str, tool: str, app=None) -> bool:
    if app is not None and mode in ("ask", "edits"):
        return not _app_read_only(app)
    if mode == "ask":
        return tool in WRITE_TOOLS or tool == "run_command"
    if mode == "edits":
        return tool == "run_command"
    return False


def public(s: dict) -> dict:
    """A session for the dashboard (without the model-side history)."""
    device = db.one("SELECT * FROM devices WHERE id=?", s["device_id"]) if s.get("device_id") else None
    return {k: s[k] for k in ("id", "title", "cwd", "mode", "status", "messages", "created", "updated", "device_id")} | {
        "options": {k: v for k, v in s["options"].items() if k != "snapshot"}, "device": devices.public(device) if device else None}


def load(sid: str, user_id: int) -> dict | None:
    if sid in runs and runs[sid].session["user_id"] == user_id:
        return runs[sid].session
    return db.one("SELECT * FROM code_sessions WHERE id=? AND user_id=?", sid, user_id)


def list_for(user_id: int, device_id: int | None = None) -> list:
    sql = ("SELECT s.id,s.title,s.cwd,s.mode,s.status,s.created,s.updated,s.device_id,d.name device_name "
           "FROM code_sessions s LEFT JOIN devices d ON d.id=s.device_id WHERE s.user_id=?")
    args = [user_id]
    if device_id is not None:
        sql += " AND s.device_id=?"
        args.append(device_id)
    rows = db.all(sql + " ORDER BY s.updated DESC LIMIT 200", *args)
    for r in rows:
        if r["id"] in runs:
            r["status"] = runs[r["id"]].session["status"]
    return rows


def counts(user_id: int) -> dict:
    live = [r.session for r in runs.values() if r.session["user_id"] == user_id]
    return {"running": sum(s["status"] == "running" for s in live), "waiting": sum(s["status"] == "waiting" for s in live)}


def _save(s: dict):
    db.update("code_sessions", s["id"], title=s["title"], cwd=s["cwd"], mode=s["mode"], status=s["status"],
              options=s["options"], messages=s["messages"], history=s["history"], updated=time.time())


def _emit(sid: str, event: dict):
    """Queue an SSE line. Serialized now, since the dicts it refers to keep changing."""
    subs = subscribers.get(sid)
    if not subs:
        return
    line = f"data: {json.dumps(event)}\n\n"
    for q in list(subs):
        q.put_nowait(line)


def subscribe(sid: str, user_id: int):
    """Returns (queue, snapshot). Nothing awaits in between, so no event can fall between the two."""
    s = load(sid, user_id)
    if not s:
        return None, None
    q: asyncio.Queue = asyncio.Queue()
    subscribers.setdefault(sid, set()).add(q)
    return q, public(s)


def unsubscribe(sid: str, q):
    subs = subscribers.get(sid)
    if subs:
        subs.discard(q)
        if not subs:
            subscribers.pop(sid, None)


def init():
    """Turns can't survive a restart; mark them as interrupted."""
    for s in db.all("SELECT * FROM code_sessions WHERE status IN ('running','waiting')"):
        msgs, history = s["messages"], s["history"]
        if msgs and msgs[-1].get("role") == "assistant":
            _repair_history(history)
            _hold_messages(history, [p for p in msgs[-1].get("parts", []) if p.get("pending")])
            msgs[-1]["error"] = "Interrupted because the encore server restarted."
            for part in msgs[-1].get("parts", []):
                if part.get("status") in ("running", "approval", "waiting"):
                    part["status"] = "error"
        db.update("code_sessions", s["id"], status="idle", messages=msgs, history=history)


# ------------------------------------------------------------------ public actions
def create(user_id: int, device_id: int, cwd: str, mode: str, options: dict) -> dict:
    now = time.time()
    sid = secrets.token_urlsafe(9)
    db.run("INSERT INTO code_sessions(id,user_id,device_id,title,cwd,mode,status,options,messages,history,created,updated) "
           "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", sid, user_id, device_id, "New session", cwd, mode, "idle", options, [], [], now, now)
    return db.one("SELECT * FROM code_sessions WHERE id=?", sid)


def _user_message(text: str, images: list | None, sent: float, **extra) -> dict:
    return {"role": "user", "content": text, "_sent": sent, **({"_images": list(images)} if images else {}), **extra}


def _add_message(history: list, text: str, images: list | None, sent: float):
    last = history[-1] if history else None
    if last and last.get("role") == "user" and isinstance(last.get("content"), str):
        last["content"] += "\n\n" + text
        if images:
            last["_images"] = [*last.get("_images", []), *images]
        return
    history.append(_user_message(text, images, sent, _steer=True))


def _hold_messages(history: list, parts: list):
    for part in parts:
        part.pop("pending", None)
        part["held"] = True
        _add_message(history, part["text"], part.get("images"), part.get("sent") or time.time())


def _deliver(run: Run) -> bool:
    if not run.inbox:
        return False
    waiting, run.inbox = run.inbox, []
    for idx, part in waiting:
        part.pop("pending", None)
        _add_message(run.session["history"], part["text"], part.get("images"), part["sent"])
        _emit(run.session["id"], {"t": "part", "i": idx, "p": run.session["messages"][idx]["parts"].index(part), "part": part})
    _maybe_save(run, force=True)
    return True


def _with_images(history: list, user_id: int, show: bool = True) -> list:
    out = []
    for m in history:
        names = m.get("_images")
        if not names:
            out.append(m)
            continue
        urls = [u for u in (imagegen.data_url(user_id, name) for name in names) if u] if show else []
        text = m["content"]
        if len(urls) < len(names):
            text += f"\n\n[{len(names) - len(urls)} attached image(s) can't be shown to you. Say so if you need to see them.]"
        out.append({**m, "content": [{"type": "text", "text": text}, *({"type": "image_url", "image_url": {"url": u}} for u in urls)] if urls else text})
    return out


def image_names(s: dict) -> list[str]:
    return [name for m in s["messages"] for item in (m, *(m.get("parts") or [])) for name in item.get("images") or []]


def steer(s: dict, prompt: str, images: list | None = None) -> bool:
    run = runs.get(s["id"])
    if not run or not run.session["messages"] or run.session["messages"][-1].get("role") != "assistant":
        return False
    idx = len(run.session["messages"]) - 1
    question = next((p for p in run.session["messages"][idx]["parts"] if p.get("type") == "question" and p.get("status") == "waiting"), None)
    if question and not images and len(prompt) <= 4000 and answer(s["id"], question["id"], prompt):
        return True
    if len(run.inbox) >= MAX_WAITING_MESSAGES:
        raise ValueError("The agent hasn't read your last messages yet. Wait for it to catch up.")
    part = {"type": "user", "id": secrets.token_hex(6), "text": prompt, "pending": True, "sent": time.time(), **({"images": images} if images else {})}
    _part(run, idx, part)
    run.inbox.append((idx, part))
    _maybe_save(run, force=True)
    if question:
        answer(s["id"], question["id"], "See the message I just sent.")
    return True


def start_turn(s: dict, prompt: str, options: dict | None = None, images: list | None = None):
    if s["id"] in runs:
        raise ValueError("The agent is still working on this session. Stop it or wait for it to finish.")
    if not s.get("device_id"):
        raise ValueError("This session's device was removed. Start a new session on another device.")
    if options:
        s["options"] = {**s["options"], **options}
    run = runs[s["id"]] = Run(s)
    run.task = asyncio.create_task(_turn(run, prompt, images))
    return run


def stop(sid: str):
    run = runs.get(sid)
    if run and run.task:
        run.task.cancel()


def decide(sid: str, step_id: str, approve: bool, always: bool = False, note: str = "", admin: bool = False) -> bool:
    run = runs.get(sid)
    fut = run and run.approvals.get(step_id)
    if not fut or fut.done():
        return False
    app = run.approval_apps.get(step_id)
    if approve and always and app:
        if admin:
            mcp.set_permission(app[0].cfg.get("id"), app[1], "allow")
            audit.log(run.session["user_id"], "App tool always allowed", f"{app[0].cfg['name']}: {app[1]}")
    elif approve and always:
        run.session["mode"] = "auto"
        _emit(sid, {"t": "session", "mode": "auto"})
    fut.set_result({"approve": approve, "note": note.strip()[:2000]})
    return True


def set_mode(s: dict, mode: str):
    s["mode"] = mode
    if s["id"] not in runs:
        db.update("code_sessions", s["id"], mode=mode)
    _emit(s["id"], {"t": "session", "mode": mode})


# ------------------------------------------------------------------ turn
def _part(run: Run, idx: int, part: dict) -> int:
    msg = run.session["messages"][idx]
    msg["parts"].append(part)
    p = len(msg["parts"]) - 1
    _emit(run.session["id"], {"t": "part", "i": idx, "p": p, "part": part})
    return p


def _update(run: Run, idx: int, p: int):
    _emit(run.session["id"], {"t": "part", "i": idx, "p": p, "part": run.session["messages"][idx]["parts"][p]})
    _maybe_save(run)


def _maybe_save(run: Run, force=False):
    if force or time.time() - run.saved_at > 3:
        run.saved_at = time.time()
        _save(run.session)


def _set_status(run: Run, status: str):
    run.session["status"] = status
    _emit(run.session["id"], {"t": "session", "status": status})


def _repair_history(history: list):
    """Every tool call needs a result, or the next request fails (e.g. after a stop)."""
    answered = {m.get("tool_call_id") for m in history if m.get("role") == "tool"}
    out, missing = [], []

    def flush():
        out.extend({"role": "tool", "tool_call_id": cid, "content": "Not run: the user stopped the agent."} for cid in missing)
        missing.clear()

    for m in history:
        if m.get("role") != "tool":
            flush()          # after the results that did come back
        out.append(m)
        if m.get("role") == "assistant":
            missing.extend(c["id"] for c in m.get("tool_calls") or [] if c["id"] not in answered)
    flush()
    history[:] = out


def _close_request(history: list, last: dict | None):
    """Sessions saved before the final reply went into the history end their last request on a tool result.
    Put that request's closing text back, so the model knows how it ended instead of starting it over."""
    if not history or history[-1].get("role") != "tool" or not last:
        return
    parts = last.get("parts") or []
    after = next((i + 1 for i in range(len(parts) - 1, -1, -1) if parts[i].get("type") == "tool"), 0)
    text = "\n\n".join(p["text"].strip() for p in parts[after:] if p.get("type") == "text" and p["text"].strip())
    if text:
        history.append({"role": "assistant", "content": text})


def _size(m: dict) -> int:
    content = m.get("content")
    size = len(content) if isinstance(content, str) else 2000
    size += len(m.get("_images") or []) * agent.IMAGE_TOKENS * CHARS_PER_TOKEN
    size += len(m.get("reasoning_content") or "")
    return size + sum(len(c["function"].get("arguments") or "") + 40 for c in m.get("tool_calls") or [])


def _shorten_arguments(call: dict) -> bool:
    """Replace the long strings in an old tool call's arguments (file contents, edits) with a stub; True if it shrank."""
    try:
        args = json.loads(call["function"].get("arguments") or "{}")
    except ValueError:
        return False
    if not isinstance(args, dict):
        return False
    changed = False
    for k, v in args.items():
        if isinstance(v, str) and len(v) > 300:
            args[k] = "[removed to save context]"
            changed = True
    if changed:
        call["function"]["arguments"] = json.dumps(args)
    return changed


def _trim(history: list, budget: int) -> bool:
    """Make the history fit the character budget, cheapest losses first: the reasoning and results of old
    steps, then the long arguments of old tool calls, then whole early turns. The latest request is always
    kept. True if it had to trim.

    Once it has to trim, it trims down to TRIM_TO of the budget rather than just under it. Each trim changes
    the start of the prompt, so the model server has to read the whole prompt again instead of reusing what it
    already read; trimming a little every round near the limit made every round of a long session that slow."""
    total = sum(_size(m) for m in history)
    if total <= budget:
        return False
    target = int(budget * TRIM_TO)
    call_idx = [i for i, m in enumerate(history) if m.get("role") == "assistant" and m.get("tool_calls")]
    for i in call_idx[:-KEEP_RECENT_TOOL_RESULTS] if len(call_idx) > KEEP_RECENT_TOOL_RESULTS else []:
        if total <= target:
            return True
        total -= len(history[i].pop("reasoning_content", None) or "")
    tool_idx = [i for i, m in enumerate(history) if m.get("role") == "tool"]
    for i in tool_idx[:-KEEP_RECENT_TOOL_RESULTS] if len(tool_idx) > KEEP_RECENT_TOOL_RESULTS else []:
        if total <= target:
            return True
        m = history[i]
        if len(m["content"]) > 300:
            total -= len(m["content"]) - 70
            m["content"] = "[older tool output removed to save context; rely on what you concluded from it, and run the tool again only if you need details you no longer have]"
    for i in call_idx[:-KEEP_RECENT_TOOL_RESULTS] if len(call_idx) > KEEP_RECENT_TOOL_RESULTS else []:
        if total <= target:
            return True
        m = history[i]
        before = _size(m)
        if any([_shorten_arguments(c) for c in m["tool_calls"]]):
            m.pop("_anthropic_content", None)    # it holds the full arguments too
            total -= before - _size(m)
    # Still too long: drop the oldest turns whole (a turn starts at a user message), keeping the last one.
    starts = [i for i, m in enumerate(history) if m.get("role") == "user" and not m.get("_steer")]
    cut = 0
    for start in starts[1:]:
        if total <= target:
            break
        total -= sum(_size(m) for m in history[cut:start])
        cut = start
    if cut:
        note = "[Earlier parts of this session were removed to fit the model's context.]"
        del history[:cut]
        first = history[0]
        if isinstance(first.get("content"), str) and not first["content"].startswith(note):
            first["content"] = note + "\n\n" + first["content"]
    if total <= target:
        return True
    # Still too long: the latest request itself ran for many steps. Drop its oldest steps (a reply with the
    # tool results that answer it), keeping the request and the most recent steps.
    start = next((i + 1 for i in range(len(history) - 1, -1, -1) if history[i].get("role") == "user" and not history[i].get("_steer")), 0)
    steps, i = [], start
    while i < len(history):
        end = i + 1
        while end < len(history) and history[end].get("role") == "tool":
            end += 1
        steps.append((i, end))
        i = end
    drop_to = start
    for begin, end in steps[:-KEEP_RECENT_TOOL_RESULTS]:
        if total <= target:
            break
        total -= sum(_size(m) for m in history[begin:end])
        drop_to = end
    if drop_to > start:
        said = [m for m in history[start:drop_to] if m.get("_steer")]
        del history[start:drop_to]
        if start:
            for m in said:
                _add_message(history[start - 1:start], m["content"], m.get("_images"), m["_sent"])
        note = "[The earlier steps of this request were removed to fit the model's context. Check the current state with tools before relying on what you did before.]"
        request = history[start - 1] if start else None
        if request and isinstance(request.get("content"), str) and not request["content"].endswith(note):
            request["content"] += "\n\n" + note
    return True


def _context_text(ctx: dict | None) -> str:
    if not ctx:
        return ""
    out = f"\n\n## Project snapshot (taken when this session started; check again with tools if it matters)\nTop level of {ctx.get('cwd')}:\n{ctx.get('listing', '')}"
    if ctx.get("git"):
        out += f"\n\nGit: {ctx['git']}"
    if ctx.get("instructions"):
        out += f"\n\n## Project instructions (from files in the repository; follow them for this codebase)\n{ctx['instructions']}"
    return out


def system_prompt(s: dict, device: dict, settings: dict, ctx: dict | None, model_name: str | None) -> str:
    info = device.get("info") or {}
    now = clock.now(settings)
    shell = info.get("shell") or "sh"
    text = (f"You are encore's coding agent, an expert software engineer working on the user's device "
            f"\"{device['name']}\" ({info.get('os', 'unknown OS')}, {info.get('arch', '')}) through tools that run there. "
            f"Your model is {json.dumps(model_name or 'the local model')}. Today is {now.strftime('%A, %B %d, %Y')} ({settings.get('timezone') or now.tzname()}).\n"
            f"Working directory: {s['cwd']} (relative paths resolve against it). Commands run with {shell}"
            + (" (PowerShell syntax)" if shell == "powershell" else "") + ".\n"
            + MODE_TEXT[s["mode"]] + "\n\n"
            "## How to work\n"
            "- Understand first: explore with list_dir, find_files and search, and read the relevant files before changing them.\n"
            "- Make focused changes that fit the existing code style. Use edit_file for changes to existing files "
            "(copy old_text exactly from read_file output, without the line-number prefix); use write_file for new files.\n"
            "- Verify your work: run the project's tests, type checker, linter or build, or run the program, and fix what fails. "
            "Don't claim something works unless you checked it.\n"
            "- Commands have no stdin or TTY: use flags like --yes and avoid editors, pagers and prompts. Start dev servers and "
            "watchers with background=true and stop them when you're done.\n"
            "- Don't do destructive or irreversible things the user didn't ask for (deleting data, git reset/force-push, "
            "global installs, editing files outside the project). Never reveal secrets such as API keys or .env values.\n"
            "- For broad exploration or several independent questions, use delegate: each helper investigates with read-only "
            "tools and reports back, and several delegate calls in one reply run in parallel. Give each a complete task.\n"
            "- Checklist: when a request takes more than two or three steps (several files, a fix plus tests, anything to "
            "verify), make update_plan your first call: 3-6 items of a few words each, the first one in_progress. Then, every "
            "time you finish an item, call update_plan again with it marked done and the next one in_progress, before you "
            "move on. The user watches this list to see where you are, so keep it current and short. Skip it for quick "
            "questions and one-step changes.\n"
            "- Before a group of tool calls, say in one short sentence what you're about to do. Work autonomously; when a "
            "decision is truly the user's (an approach, an ambiguity you can't settle from the code), call ask_user with 2-3 "
            "concrete options and mark the one you'd pick as recommended. Don't ask what you can find out yourself.\n"
            "- The user can open HTML and SVG files you write in the working directory with the Preview button on that step; it "
            "includes the page's own CSS and script files. Don't start a server only to show them a static page.\n"
            "- The user may write to you while you work; their message arrives between your steps. Take it into account right away, "
            "and keep going with the original task unless they say otherwise.\n"
            "- Finish with a concise summary in Markdown: what you changed (files), how you verified it, and anything left to do.")
    if not (info.get("git")):
        text += "\nGit is not installed on this device."
    if (s.get("options") or {}).get("web") and browser.available():
        host = info.get("hostname") or device["name"]
        text += ("\n" + browser.PROMPT + " The browser runs on the encore server, not on this device: localhost in it is "
                 f"the server. To check a dev server running on the device, start it listening on all interfaces "
                 f"(e.g. --host 0.0.0.0) and open it by the device's network name or address (its hostname is {host!r}).")
    if (s.get("options") or {}).get("mcp") and mcp.conns:
        text += ("\nYou also have tools from the user's connected apps (MCP servers), named server__tool. They run on the "
                 "encore server, not on the device; use them when the task needs them. In every mode, ones that delete, "
                 "interrupt or send something wait for the user's approval. If one is declined or blocked, don't try to get "
                 "the same effect another way, including with commands.")
    if settings.get("custom", "").strip():
        text += "\n\n## The user's custom instructions\n" + settings["custom"].strip()
    return text + _context_text(ctx)


def helper_prompt(s: dict, device: dict, ctx: dict | None, model_name: str | None) -> str:
    info = device.get("info") or {}
    now = clock.now(clock.for_user(s["user_id"]))
    return (f"You are a helper for encore's coding agent. You investigate one task on the user's device \"{device['name']}\" "
            f"({info.get('os', 'unknown OS')}) through read-only tools that run there. Your model is "
            f"{json.dumps(model_name or 'the local model')}. Today is {now.strftime('%A, %B %d, %Y')}.\n"
            f"Working directory: {s['cwd']} (relative paths resolve against it).\n\n"
            "## How to work\n"
            "- You can list, read and search files (and use the web if those tools are offered). You can't change files or run commands.\n"
            "- Work efficiently: search before reading, read only the parts you need, and make independent lookups together.\n"
            "- You can't ask questions. If the task is ambiguous, take the most likely reading and say which one you took.\n"
            "- Finish with a report for the agent that sent you; it is all that agent sees of your work. Lead with the answer, then "
            "the evidence: file paths with line numbers, and short code excerpts where they help. Say what you didn't check.") + _context_text(ctx)


def _budget(limit: int | None, shrink: int, system: str, tools: list, model: str | None) -> int:
    """Characters of history that fit the model's context; raises when even a short session can't fit."""
    if not limit:
        return DEFAULT_CONTEXT_CHARS // shrink
    fixed = len(system) + len(json.dumps(tools))
    if limit * CHARS_PER_TOKEN < fixed + MIN_HISTORY_CHARS:
        need = (fixed + MIN_HISTORY_CHARS) // CHARS_PER_TOKEN
        raise RuntimeError(f"{model or 'The model'} has a {limit:,}-token context, too small for coding sessions (they need about "
                           f"{need:,}, and more as they grow; 32,768 is a good size). Raise the context length on the model server: in "
                           "Ollama, set OLLAMA_CONTEXT_LENGTH=32768 and restart it; in LM Studio, raise Context Length in the model's "
                           "settings and reload it.")
    reply = min(REPLY_RESERVE_TOKENS, limit // 8)    # room for the reply, which shares the context
    return max(MIN_HISTORY_CHARS, (limit - reply) * CHARS_PER_TOKEN // shrink - fixed)


async def warm(s: dict, options: dict | None = None) -> dict:
    """Have the model server read this session now, while the user types: the first request of their next turn,
    built the way _turn and _loop build it, without the new message (see agent.warm_cache)."""
    if s["id"] in runs:
        return {"warmed": False, "reason": "running"}
    opts = {**s["options"], **(options or {})}
    ctx = opts.get("snapshot")
    if ctx is None or not s["history"]:
        return {"warmed": False, "reason": "nothing to warm yet"}     # the first turn takes the project snapshot
    connection = providers.get(opts.get("connection_id"), s["user_id"], opts.get("model"))
    device = db.one("SELECT * FROM devices WHERE id=?", s["device_id"])
    if not device:
        return {"warmed": False, "reason": "no device"}
    history = copy.deepcopy(s["history"])
    last = next((m for m in reversed(s["messages"]) if m.get("role") == "assistant"), None)
    _repair_history(history)
    _close_request(history, last)
    for m in history:
        m.pop("reasoning_content", None)
    system = system_prompt({**s, "options": opts}, device, tasks.user_settings(s["user_id"]), ctx, connection["model"] if connection else None)
    apps = app_tools(opts)
    tools = tool_specs(s["mode"], bool(opts.get("web")), apps)
    async with httpx.AsyncClient(timeout=httpx.Timeout(900, connect=10)) as client:
        if connection is not None and await providers.model_loaded(client, connection) is False:
            return {"warmed": False, "reason": "model not loaded"}
        limit = await providers.loaded_context(client, connection) if connection else None
        _trim(history, _budget(limit, 1, system, tools, connection and connection["model"]))
        body = {"messages": agent.with_clock([{"role": "system", "content": system}] + _with_images(history, s["user_id"]), clock.for_user(s["user_id"])),
                "stream": True, "temperature": 0.3, "top_p": 0.9, "top_k": 20, "stream_options": {"include_usage": True},
                "chat_template_kwargs": agent.thinking_options(False, opts.get("reasoning_level"))}
        if limits.get()["coding"] > 0:
            body["tools"] = tools
        return await agent.warm_cache(client, connection, body, f"code:{s['id']}", s["user_id"])


async def _turn(run: Run, prompt: str, images: list | None = None):
    s = run.session
    sid = s["id"]
    now = time.time()
    user_msg = {"role": "user", "content": prompt, "created": now, **({"images": images} if images else {})}
    msg = {"role": "assistant", "parts": [], "created": now}
    last = next((m for m in reversed(s["messages"]) if m.get("role") == "assistant"), None)
    if last and any(item["status"] != "done" for item in last.get("plan") or []):
        msg["plan"] = [dict(item) for item in last["plan"]]     # "continue" picks the unfinished list up again
    s["messages"] += [user_msg, msg]
    idx = len(s["messages"]) - 1
    if s["title"] == "New session":
        s["title"] = " ".join(prompt.split())[:80] or "Coding session"
        _emit(sid, {"t": "session", "title": s["title"]})
    _emit(sid, {"t": "msg", "i": idx - 1, "m": user_msg})
    _emit(sid, {"t": "msg", "i": idx, "m": msg})
    _set_status(run, "running")
    _repair_history(s["history"])
    _close_request(s["history"], last)
    for m in s["history"]:
        # Reasoning goes back to the model only within the request it was for (as the chat templates of
        # thinking models expect): some APIs reject it on older turns, and it would fill the context.
        m.pop("reasoning_content", None)
    s["history"].append(_user_message(prompt, images, time.time()))   # its stamp stays (agent.with_clock)
    _maybe_save(run, force=True)
    failed, connection = False, None
    try:
        opts = s["options"]
        connection = providers.get(opts.get("connection_id"), s["user_id"], opts.get("model"))
        if connection:
            msg["model"] = connection["model"]
        device = db.one("SELECT * FROM devices WHERE id=?", s["device_id"])
        if not device:
            raise RuntimeError("This session's device was removed.")
        # The project snapshot is taken once per session and kept: it sits at the top of the prompt, and
        # retaking it each turn (git status changes after every edit) would make the model server
        # re-read the whole conversation instead of reusing what it already processed.
        ctx = opts.get("snapshot")
        try:
            if ctx is None:
                ctx = (await devices.call(device["id"], "_context", {}, cwd=s["cwd"], timeout=30, wait_online=20))["display"].get("context")
                if ctx is not None:
                    s["options"] = opts = {**opts, "snapshot": ctx}
        except devices.DeviceOffline:
            raise RuntimeError(f"{device['name']} is offline. Start the encore agent on it and send your message again.") from None
        except (TimeoutError, KeyError):
            ctx = None
        settings = tasks.user_settings(s["user_id"])
        system = system_prompt(s, device, settings, ctx, connection["model"] if connection else None)
        async with providers.model_lease(connection):
            await _loop(run, idx, system, connection)
    except asyncio.CancelledError:
        msg["stopped"] = True
    except Exception as exc:  # noqa: BLE001
        failed = True
        msg["error"] = (providers.describe_error(exc, connection) if isinstance(exc, httpx.HTTPError)
                        else str(exc)[:2000] or type(exc).__name__)
        logging.debug("coding turn failed", exc_info=True)
    finally:
        for p, part in enumerate(msg["parts"]):
            if part.get("status") in ("running", "approval", "waiting"):
                part["status"] = "stopped" if msg.get("stopped") else "error"
                _emit(sid, {"t": "part", "i": idx, "p": p, "part": part})
        for fut in run.approvals.values():
            if not fut.done():
                fut.cancel()
        _repair_history(s["history"])
        waiting, run.inbox = [part for _, part in run.inbox], []
        if failed or msg.get("stopped"):
            _hold_messages(s["history"], waiting)
            waiting = []
        elif waiting:
            msg["parts"] = [p for p in msg["parts"] if not any(p is part for part in waiting)]
        s["status"] = "error" if failed else "idle"
        runs.pop(sid, None)
        _save(s)
        _emit(sid, {"t": "msg", "i": idx, "m": msg})
        _emit(sid, {"t": "session", "status": s["status"]})
    if waiting:
        start_turn(s, "\n\n".join(part["text"] for part in waiting), images=[name for part in waiting for name in part.get("images") or []])
        return
    if not failed:
        task = asyncio.create_task(previews.capture({"id": sid, "device_id": s["device_id"], "cwd": s["cwd"], "messages": list(s["messages"])}))
        _captures.add(task)
        task.add_done_callback(_captures.discard)
    if not subscribers.get(sid) and not msg.get("stopped"):
        summary = next((p["text"] for p in reversed(msg["parts"]) if p["type"] == "text" and p["text"].strip()), "")
        await _notify(s, "Coding task failed" if failed else "Coding task finished",
                      s["title"] + ("\n\n" + (msg.get("error") or summary)[:600] if (msg.get("error") or summary) else ""))


async def _notify(s: dict, title: str, body: str):
    try:
        row = db.one("SELECT data FROM notification_channels WHERE user_id=?", s["user_id"])
        if row and row["data"].get("enabled"):
            await notifications.send_devices(row["data"], title, body, click_path=f"/#code/{s['id']}")
    except Exception:  # noqa: BLE001
        logging.exception("Could not send coding notification")


async def _loop(run: Run, idx: int, system: str, connection: dict | None):
    s = run.session
    msg = s["messages"][idx]
    opts = s["options"]
    calls_used, tokens, gen_s, overflow_retries, shrink = 0, 0, 0.0, 0, 1
    tool_budget = limits.get()["coding"]
    started = time.perf_counter()
    repeats, commands = {}, set()
    looping, repeated, restarts, sent = False, False, 0, time.time()
    cutoffs = 0
    backup = providers.backup_connection(s["user_id"], connection)
    show_images, unseen = True, False

    def use_backup(exc):
        nonlocal connection, backup, system, shrink, overflow_retries, show_images, unseen
        failed, connection, backup = connection, backup, None
        run.backup = connection
        if isinstance(exc, httpx.TransportError):
            providers.mark_down(failed)
        system = system.replace(json.dumps(failed["model"] if failed else "the local model"), json.dumps(connection["model"]), 1)
        shrink, overflow_retries, show_images, unseen = 1, 0, True, False
        for m in s["history"]:
            m.pop("reasoning_content", None)
        msg["model"] = connection["model"]
        _part(run, idx, {"type": "notice", "text": providers.backup_note(failed, connection, exc)})
        _maybe_save(run, force=True)

    if backup and providers.is_down(connection):
        use_backup(None)
    async with httpx.AsyncClient(timeout=httpx.Timeout(900, connect=10)) as client:
        while True:
            if _deliver(run):
                repeats.clear()
                tool_budget = calls_used + limits.get()["coding"]
            apps = app_tools(opts)
            tools = tool_specs(s["mode"], bool(opts.get("web")), apps)
            run.app_specs = app_specs(s["mode"], apps)
            names = allowed_tools(tools, run.app_specs, apps[1])
            # Asked every round (it's cached): some servers only report it once the first request has loaded the model.
            limit = await providers.loaded_context(client, connection) if connection else None
            if _trim(s["history"], _budget(limit, shrink, system, tools, connection and connection["model"])):
                repeats.clear()     # it was told to run tools again for output that was trimmed away
            body = {"messages": agent.with_clock([{"role": "system", "content": system}] + _with_images(s["history"], s["user_id"], show_images), clock.for_user(s["user_id"]), sent), "stream": True,
                    "temperature": REPEAT_TEMPERATURE if repeated else 0.3,
                    "top_p": 0.9, "top_k": 20, "stream_options": {"include_usage": True},
                    "chat_template_kwargs": agent.thinking_options(False, opts.get("reasoning_level"))}
            if calls_used < tool_budget:
                body["tools"] = tools
            exact = await agent.exact_prompt_tokens(client, connection, body) if connection else None
            _emit(s["id"], {"t": "context", "i": idx, "v": agent.context_breakdown(body["messages"], body.get("tools"), limit, exact=exact)})
            split_task = asyncio.create_task(agent.safe_parts(client, connection, body)) if connection else None
            calls, finish, native, round_text, round_thinking = {}, None, None, "", ""
            text_p = think_p = None
            streamed = False
            round_usage = None
            t0 = time.perf_counter()
            watch, stream = cutoff.Watch(), providers.stream(client, connection, body, agent.LLAMA, affinity=f"code:{s['id']}")
            try:
                async for payload in stream:
                    streamed = True
                    if unseen:
                        unseen = False
                        if s["messages"][idx - 1].get("images") or any(p.get("images") for p in msg["parts"]):
                            _part(run, idx, {"type": "notice", "text": f"{connection['model'] if connection else 'The model'} can't view images, so your images "
                                                                       "were left out. Pick a model with vision and send them again."})
                    if "_native_content" in payload:
                        native = payload["_native_content"]
                    if payload.get("usage"):
                        round_usage = payload["usage"]
                        usage.record(s["user_id"], "code", payload["usage"], connection["model"] if connection else None)
                    ch = (payload.get("choices") or [None])[0]
                    if not ch:
                        continue
                    d = ch.get("delta") or {}
                    finish = ch.get("finish_reason") or finish
                    if d.get("reasoning_content"):
                        if think_p is None:
                            think_p = _part(run, idx, {"type": "reasoning", "text": ""})
                        msg["parts"][think_p]["text"] += d["reasoning_content"]
                        round_thinking += d["reasoning_content"]
                        _emit(s["id"], {"t": "delta", "i": idx, "p": think_p, "d": d["reasoning_content"]})
                        tokens += 1
                    if d.get("content"):
                        chunk = agent.BOX_MARKERS.sub("", d["content"])
                        if chunk:
                            if text_p is None:
                                text_p = _part(run, idx, {"type": "text", "text": ""})
                            msg["parts"][text_p]["text"] += chunk
                            round_text += chunk
                            _emit(s["id"], {"t": "delta", "i": idx, "p": text_p, "d": chunk})
                            tokens += 1
                    for tc in d.get("tool_calls") or []:
                        c = calls.setdefault(tc.get("index", 0), {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                        c["id"] = tc.get("id") or c["id"]
                        fn = tc.get("function") or {}
                        c["function"]["name"] += fn.get("name") or ""
                        c["function"]["arguments"] += fn.get("arguments") or ""
                        tokens += 1
                    _maybe_save(run)
                    if watch.feed(d):
                        await stream.aclose()       # hangs up, so the server stops writing too
                        break
            except (RuntimeError, httpx.TransportError) as exc:
                overflow = agent.CONTEXT_OVERFLOW.search(str(exc))
                quiet = not (round_text or round_thinking or calls)
                if (quiet and not overflow and show_images and isinstance(exc, RuntimeError) and any(m.get("_images") for m in s["history"])
                        and (VISION_ERROR.search(str(exc)) or getattr(exc, "status", None) in (400, 415, 422))):
                    show_images, unseen = False, True
                    continue
                if backup and quiet and not overflow and providers.unavailable(exc):
                    use_backup(exc)
                    continue
                if overflow and not streamed and overflow_retries < 3:
                    # Retry trimmed to the size the server named (if it named one, and it's news), else to half as much.
                    new_limit = providers.learn_context(connection, exc)
                    if not new_limit or new_limit == limit:
                        shrink *= 2
                    overflow_retries += 1
                    continue
                if overflow:
                    raise RuntimeError("This session no longer fits the model's context. Start a new session (the files on the "
                                       "device keep your changes), or raise the model's context length on the model server "
                                       "(llama.cpp: --ctx-size, which --parallel splits between conversations unless --kv-unified is on; "
                                       "Ollama: OLLAMA_CONTEXT_LENGTH=32768; LM Studio: Context Length in the model's settings).") from exc
                raise
            gen_s += time.perf_counter() - t0
            overflow_retries = 0
            if text_p is not None:
                part = msg["parts"][text_p]
                part["text"] = _clean_text(cutoff.trim(part["text"]) if watch.stuck else part["text"])
            if think_p is not None and watch.stuck:
                msg["parts"][think_p]["text"] = cutoff.trim(msg["parts"][think_p]["text"])
            context = agent.context_breakdown(body["messages"], body.get("tools"), limit, round_usage, exact=exact,
                                              split=await split_task if split_task else None)
            if not calls:
                context = agent.with_reply(context, round_text)
            msg["context"] = context
            _emit(s["id"], {"t": "context", "i": idx, "v": context})
            cut = watch.stuck or finish == "length"
            if cut and cutoffs < cutoff.MAX_RETRIES:
                cutoffs += 1
                repeated = True     # more room at the next try
                cutoff.retry(s["history"], watch.stuck)
                _part(run, idx, {"type": "notice", "text": cutoff.notice(watch.stuck)})
                _maybe_save(run, force=True)
                continue
            if cut and backup:
                cutoffs, repeated = 0, False
                cutoff.retry(s["history"], watch.stuck)
                use_backup(cutoff.reason(watch.stuck))
                continue
            if cut:
                round_text = cutoff.trim(round_text)
            if not calls or cut:
                # The reply goes into the history too: without it the next request (say "continue") looks to
                # the model like this one never finished, so it starts the same checks over and loops.
                reply = _clean_text(round_text)
                if reply or native:
                    s["history"].append({"role": "assistant", "content": reply, **({"_anthropic_content": native} if native and not cut else {})})
                if run.inbox:
                    restarts, repeated, cutoffs = 0, False, 0
                    continue
                if cut:
                    raise RuntimeError(cutoff.failure(watch.stuck))
                break
            cutoffs = 0
            call_list = [calls[k] for k in sorted(calls)]
            for i, c in enumerate(call_list):
                c["id"] = c["id"] or f"call_{secrets.token_hex(6)}_{i}"
            step_msg = {"role": "assistant", "content": round_text, "tool_calls": call_list,
                        **({"_anthropic_content": native} if native else
                           {"reasoning_content": round_thinking} if round_thinking.strip() else {})}
            s["history"].append(step_msg)
            all_repeats = True
            # Helpers start together and run in parallel; the other calls run one by one, in order.
            helpers, repeated = {}, False
            try:
                for call in call_list:
                    if call["function"]["name"] == "delegate" and "delegate" in names and len(helpers) < MAX_HELPERS:
                        helpers[call["id"]] = asyncio.create_task(_run_call(run, idx, call, names))
                for call in call_list:
                    calls_used += 1
                    if call["id"] in helpers:
                        result = await helpers[call["id"]]
                    elif call["function"]["name"] == "delegate":
                        result = f"Error: start at most {MAX_HELPERS} helpers at once. Start this one after the others report back."
                    else:
                        run.last_ok = False
                        result = await _run_call(run, idx, call, names)
                    result = result[:MODEL_RESULT_CHARS]
                    if _changed_things(call, run.last_ok, commands):
                        # Same output after an edit isn't a loop: it's checking whether the edit worked.
                        repeats.clear()
                    seen = _count_repeat(repeats, call, result)
                    all_repeats = all_repeats and seen >= REPEAT_WARN
                    if call["function"]["name"] != "update_plan":
                        run.plan_calls += 1
                        result += _plan_reminder(run, idx)
                    repeated = repeated or seen >= REPEAT_WARN
                    if seen >= REPEAT_STOP:
                        looping = True
                    elif seen == REPEAT_WARN:
                        result += (f"\n\n[You have run this exact call {seen} times in this request and got the same result each "
                                   "time. Running it again won't change it. Use what you have, try a different approach, or stop "
                                   "and tell the user what's blocking you.]")
                    s["history"].append({"role": "tool", "tool_call_id": call["id"], "content": result})
                    _maybe_save(run)
            finally:
                pending = [t for t in helpers.values() if not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            if all_repeats:
                step_msg["_repeat"] = True
            if looping and restarts < MAX_LOOP_RESTARTS:
                restarts += 1
                looping, repeated = False, True
                repeats.clear()
                _restart(s["history"], msg.get("plan"))
                _part(run, idx, {"type": "notice", "text": "The agent was going in circles, so encore cleared out the repeated "
                                                           "steps and restarted it from where it left off."})
                _maybe_save(run, force=True)
            elif looping and calls_used < tool_budget:
                calls_used = tool_budget     # no tools next round
                s["history"][-1]["content"] += ("\n\n[You are repeating the same tool calls and getting the same results, so tools "
                                                "are switched off for the rest of this request. Don't call more tools: tell the user "
                                                "what you did, what's verified, and what's blocking you so they can decide.]")
                msg["parts"].append({"type": "notice", "text": "The agent kept repeating the same tool calls, so encore stopped it."})
            elif calls_used >= tool_budget:
                s["history"][-1]["content"] += ("\n\n[Tool budget for this turn is used up. Don't call more tools: summarize what "
                                                "you did, what's verified, and what's left so the user can continue.]")
    if tokens and gen_s:
        msg["stats"] = f"{tokens / gen_s:.1f} tok/s · {agent._duration(time.perf_counter() - started)} · {calls_used} tool call{'s' if calls_used != 1 else ''}"


EMPTY_FENCE = re.compile(r"```[\w+-]*\s*```")


def _clean_text(text: str) -> str:
    """A reply without tool calls the model wrote out as text (e.g. once its tools are off), or the empty
    code blocks they were wrapped in."""
    return EMPTY_FENCE.sub("", agent.TOOL_CALL_TEXT.sub("", text)).strip()


def _changed_things(call: dict, ok: bool, commands: set) -> bool:
    """Whether a call may have changed what other calls return: an edit that worked, or a command this
    request hasn't run before. Running the same command again doesn't count, so a model re-running the
    tests over and over with nothing in between is still caught."""
    name = call["function"]["name"]
    if name in WRITE_TOOLS:
        return ok
    if name == "run_command":
        key = call["function"]["arguments"]
        try:
            key = json.loads(key or "{}").get("command") or key
        except (ValueError, AttributeError):
            pass
        new = key not in commands
        commands.add(key)
        return new
    return False


def _restart(history: list, plan: list | None):
    """Get a looping model unstuck: take its repeated steps out of this request (seeing itself repeat is
    what keeps a model repeating) and tell it to carry on from where it was, with tools still on."""
    start = next((i + 1 for i in range(len(history) - 1, -1, -1) if history[i].get("role") == "user"), 0)
    dropped, names, kept = set(), [], history[:start]
    for m in history[start:]:
        if m.get("role") == "assistant" and m.get("_repeat"):
            dropped |= {c["id"] for c in m["tool_calls"]}
            names += [c["function"]["name"] for c in m["tool_calls"] if c["function"]["name"] not in names]
        elif not (m.get("role") == "tool" and m.get("tool_call_id") in dropped):
            kept.append(m)
    history[:] = kept
    todo = next((item["text"] for item in plan or [] if item.get("status") != "done"), None)
    note = ("[encore restarted you: you were going in circles, making the same " + (", ".join(names) or "tool") +
            " calls and getting the same results, so those repeated steps were removed. Carry on from where you "
            "left off" + (f' (next on your checklist: "{todo}")' if todo else "") + ". The results you already have "
            "are above: use them instead of running the same calls again. If they don't get you further, try a "
            "different approach, or stop and tell the user what's blocking you.]")
    last = history[-1]
    if isinstance(last.get("content"), str):
        last["content"] += "\n\n" + note
    else:
        history.append({"role": "user", "content": note})


def _count_repeat(repeats: dict, call: dict, result: str) -> int:
    """How often this request has made this call (same tool, same arguments) and got this same result.

    The result is part of the key so that re-running tests after an edit, which changes what they print,
    doesn't count: only calls that can't tell the model anything new do.
    """
    fn = call["function"]
    try:
        args = json.dumps(json.loads(fn["arguments"] or "{}"), sort_keys=True)
    except ValueError:
        args = fn["arguments"]
    key = (fn["name"], args, hashlib.sha1(result.encode()).hexdigest())
    repeats[key] = repeats.get(key, 0) + 1
    return repeats[key]


def _display_args(name: str, args: dict) -> dict:
    """What the dashboard shows about a call (file contents are left out; the diff covers them)."""
    shown = {k: v for k, v in args.items() if k not in ("content", "old_text", "new_text")}
    for k, v in shown.items():
        cap = 20_000 if k == "command" else 2000     # a command is shown whole when its step is opened
        if isinstance(v, str) and len(v) > cap:
            shown[k] = v[:cap] + "…"
    return shown


async def _run_call(run: Run, idx: int, call: dict, allowed: dict) -> str:
    s = run.session
    name = call["function"]["name"]
    try:
        args = json.loads(call["function"]["arguments"] or "{}")
        if not isinstance(args, dict):
            raise ValueError
    except ValueError:
        args = None
    if name == "update_plan" and args is not None and name in allowed:
        return _update_plan(run, idx, args)
    if name == "ask_user" and args is not None and name in allowed:
        return await _ask_user(run, idx, call["id"], args)
    problem = None
    if name == toolbox.CALL and args is not None and name in allowed:
        target, args, problem = toolbox.unwrap(args, run.app_specs)
        name = target or name
    step = {"type": "tool", "id": call["id"], "tool": name, "args": _display_args(name, args or {}), "status": "running"}
    if name == "browser":
        step["label"] = browser.describe(s["user_id"], args or {})
    p = _part(run, idx, step)
    t0 = [time.perf_counter()]

    def finish(status, model_text, /, **shown):
        run.last_ok = status == "done"
        step.update(status=status, secs=round(time.perf_counter() - t0[0], 1), **shown)
        _update(run, idx, p)
        return model_text

    if args is None:
        return finish("error", "Error: the tool arguments were not valid JSON. Try again.", error="Invalid arguments")
    if problem:
        return finish("error", problem, error=problem.removeprefix("Error: ")[:500])
    if name not in allowed:
        why = ("not available in read-only mode" if name in WRITE_TOOLS | EXEC_TOOLS or (s["mode"] == "read_only" and name in app_tools(s["options"])[1])
               else "unknown")
        return finish("error", f"Error: tool {name} is {why}.", error=f"Tool {why}")

    if name == "delegate":
        return await _delegate(run, idx, p, step, args, finish)

    if name == toolbox.FIND:
        return finish("done", toolbox.find(run.app_specs, str(args.get("query") or "")[:300]))

    app, verdict, reason = allowed.get(name), "allow", ""
    if app:
        conn, tool, args = mcp.route(app, args)
        if conn is None:
            return finish("error", args, error=args[7:])
        app = (conn, tool)
        step.update(server=app[0].cfg["name"], app_tool=app[1])
        verdict, reason = permissions.decide(conn, tool, args)
        if verdict == "block":
            return finish("error", "Error: the user has blocked this tool. Don't try to do the same thing another way.",
                          error="Blocked in Settings → Connectors")
    trusted = bool(app) and permissions.override(*app) == "allow"
    if verdict == "ask" or (needs_approval(s["mode"], name, app) and not trusted):
        step["status"] = "approval"
        if app:
            step.update(preview_args=args, reason=reason)
            run.approval_apps[call["id"]] = app
        if name == "write_file":
            step["preview"] = str(args.get("content", ""))[:20000]
        elif name == "edit_file":
            step["preview_old"] = str(args.get("old_text", ""))[:10000]
            step["preview_new"] = str(args.get("new_text", ""))[:10000]
        _set_status(run, "waiting")
        _update(run, idx, p)
        fut = asyncio.get_running_loop().create_future()
        run.approvals[call["id"]] = fut
        if not subscribers.get(s["id"]):
            what = (args.get("command") if name == "run_command" else f"{app[0].cfg['name']}: {app[1]}" if app
                    else f"{name.replace('_', ' ')} {args.get('path', '')}")
            asyncio.create_task(_notify(s, "Approval needed", f"{s['title']}\n\n{what}"[:800]))
        try:
            decision = await fut
        finally:
            run.approvals.pop(call["id"], None)
            run.approval_apps.pop(call["id"], None)
            for key in ("preview", "preview_old", "preview_new", "preview_args", "reason"):
                step.pop(key, None)
        _set_status(run, "running")
        if not decision["approve"]:
            note = decision.get("note")
            return finish("denied", "The user declined this action." + (f" Their note: {note}" if note else
                                                                          " Don't retry it as-is; continue another way or ask what they'd prefer."),
                          note=note or None)
        step["status"] = "running"
        t0[0] = time.perf_counter()     # time the work, not the wait for approval
        _update(run, idx, p)

    live = {"buf": ""}

    def on_progress(chunk: str):
        live["buf"] = (live["buf"] + chunk)[-12000:]
        step["live"] = live["buf"]
        _emit(s["id"], {"t": "out", "i": idx, "p": p, "d": chunk})

    if app:
        output = await mcp.call(app[0], app[1], args)
        failed = output.startswith("Error:")
        return finish("error" if failed else "done", output, output=output[:12000], **({"error": output[7:].strip()[:500]} if failed else {}))
    status, output, shown = await _exec(s, name, args, on_progress if name == "run_command" else None)
    step.pop("live", None)
    return finish(status, output, **shown)


def _update_plan(run: Run, idx: int, args: dict) -> str:
    """Replace the checklist pinned under the reply. It isn't a step of its own: the list is what the user sees."""
    items, result = agent.clean_plan(args)
    if items is None:
        return result
    run.session["messages"][idx]["plan"] = items
    run.plan_calls = 0
    _emit(run.session["id"], {"t": "plan", "i": idx, "v": items})
    _maybe_save(run)
    return result


def _plan_reminder(run: Run, idx: int) -> str:
    """A nudge for the end of a tool result when the model has worked a while without updating its list."""
    text = agent.plan_reminder(run.session["messages"][idx].get("plan"), run.plan_calls)
    if text:
        run.plan_calls = 0
    return text


async def _ask_user(run: Run, idx: int, call_id: str, args: dict) -> str:
    """Show a question with 2-3 options (one recommended) and a box for the user's own answer; wait for it."""
    s = run.session
    step = agent.clean_question(args, call_id)
    if isinstance(step, str):
        return step
    p = _part(run, idx, step)
    _set_status(run, "waiting")
    fut = asyncio.get_running_loop().create_future()
    run.approvals[call_id] = fut
    if not subscribers.get(s["id"]):
        asyncio.create_task(_notify(s, "The agent has a question", f"{s['title']}\n\n{step['question']}"[:800]))
    try:
        reply = await fut
    finally:
        run.approvals.pop(call_id, None)
    step.update(status="answered", answer=reply["answer"])
    _set_status(run, "running")
    _update(run, idx, p)
    return agent.answer_text(step)


def answer(sid: str, step_id: str, text: str) -> bool:
    """The user's answer to an ask_user question: one of its options' labels, or their own words."""
    run = runs.get(sid)
    fut = run and run.approvals.get(step_id)
    text = (text or "").strip()[:4000]
    if not fut or fut.done() or not text:
        return False
    msg = run.session["messages"][-1]
    if not any(p.get("id") == step_id and p.get("type") == "question" for p in msg.get("parts", [])):
        return False
    fut.set_result({"answer": text})
    return True


async def _exec(s: dict, name: str, args: dict, on_progress=None) -> tuple[str, str, dict]:
    """Run a tool on the session's device, or on the web. Returns (status, text for the model, fields to show)."""
    if name == "browser":
        shown = {}
        output = await browser.run_tool(s["user_id"], args, shown)
        return ("error" if shown.get("error") else "done", output,
                {k: shown[k] for k in ("url", "title", "error") if shown.get(k)} | {"output": output[:12000]})
    if name in WEB_TOOL_NAMES:
        web_step = {}
        output = await agent._run_tool(name, args, {}, web_step, None)
        return ("error" if web_step.get("error") else "done", output,
                {k: web_step[k] for k in ("query", "url", "title", "error") if k in web_step} |
                {"results": [{"url": r.get("url"), "title": r.get("title")} for r in web_step.get("results", [])[:6]] or None})
    timeout = 60
    if name == "run_command":
        timeout = (3 + 30) if args.get("background") else min(float(args.get("timeout") or 120), 3600) + 30
    try:
        res = await devices.call(s["device_id"], name, args, cwd=s["cwd"], timeout=timeout,
                                 on_progress=on_progress, wait_online=60)
    except (devices.DeviceOffline, TimeoutError) as exc:
        return "error", f"Error: {exc}", {"error": str(exc)}
    display = {k: v for k, v in res["display"].items() if k in ("path", "lines", "total", "count", "preview", "diff", "added",
                                                                  "removed", "created", "exit_code", "secs", "timed_out",
                                                                  "output", "handle", "background", "error")}
    display.pop("secs", None)
    ok = res["ok"] and not (name == "run_command" and (display.get("timed_out") or display.get("exit_code") not in (0, None)))
    return "done" if ok else "error", res["output"] or "(no output)", display


# ------------------------------------------------------------------ helpers (subagents)
async def _delegate(run: Run, idx: int, p: int, step: dict, args: dict, finish) -> str:
    """Run a read-only helper agent on its own conversation and return its report.

    Each helper has its own affinity key, so when the session's connection is part of a pool, helpers
    started together land on different servers.
    """
    s = run.session
    task = str(args.get("task") or "").strip()
    if not task:
        return finish("error", "Error: give the helper a task.", error="No task given")
    opts = s["options"]
    step.update(steps=[], calls=0)
    connection = None
    try:
        session_connection = run.backup or providers.get(opts.get("connection_id"), s["user_id"], opts.get("model"))
        backup = None if run.backup else providers.backup_connection(s["user_id"], session_connection)
        # The user may run helpers on another model (say, a second machine); if it can't answer, they fall
        # back to the session's model.
        chosen = providers.helper_connection(s["user_id"])
        connection = chosen or session_connection
        can_fall_back = chosen is not None and not (
            session_connection and (chosen["id"], chosen["model"]) == (session_connection["id"], session_connection["model"]))
        fallbacks = ([session_connection] if can_fall_back else []) + ([backup] if backup else [])
        device = db.one("SELECT * FROM devices WHERE id=?", s["device_id"])
        if not device:
            raise RuntimeError("This session's device was removed.")
        model_name = connection["model"] if connection else None
        system = helper_prompt(s, device, opts.get("snapshot"), model_name)
        tools = helper_tool_specs(bool(opts.get("web")))
        names = {t["function"]["name"] for t in tools}
        history = [{"role": "user", "content": task}]
        sent = time.time()
        affinity = f"code:{s['id']}:{step['id']}"
        report = ""
        async with httpx.AsyncClient(timeout=httpx.Timeout(900, connect=10)) as client:
            shrink, retries, cutoffs = 1, 0, 0
            while True:
                limit = await providers.loaded_context(client, connection) if connection else None
                _trim(history, _budget(limit, shrink, system, tools, model_name))
                body = {"messages": agent.with_clock([{"role": "system", "content": system}] + history, clock.for_user(s["user_id"]), sent), "stream": True,
                        "temperature": cutoff.RETRY_TEMPERATURE if cutoffs else 0.3, "top_p": 0.9, "top_k": 20, "stream_options": {"include_usage": True},
                        "chat_template_kwargs": agent.thinking_options(False, opts.get("reasoning_level"))}
                if step["calls"] < HELPER_TOOL_BUDGET:
                    body["tools"] = tools
                calls, finish_reason, native, text = {}, None, None, ""
                watch, stream = cutoff.Watch(), providers.stream(client, connection, body, agent.LLAMA, affinity=affinity, report_endpoint=True)
                try:
                    async for payload in stream:
                        if "_endpoint" in payload:
                            step["endpoint"] = payload["_endpoint"]["name"]
                            _update(run, idx, p)
                            continue
                        if "_native_content" in payload:
                            native = payload["_native_content"]
                        if payload.get("usage"):
                            usage.record(s["user_id"], "code", payload["usage"], model_name)
                        ch = (payload.get("choices") or [None])[0]
                        if not ch:
                            continue
                        d = ch.get("delta") or {}
                        finish_reason = ch.get("finish_reason") or finish_reason
                        text += d.get("content") or ""
                        for tc in d.get("tool_calls") or []:
                            c = calls.setdefault(tc.get("index", 0), {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                            c["id"] = tc.get("id") or c["id"]
                            fn = tc.get("function") or {}
                            c["function"]["name"] += fn.get("name") or ""
                            c["function"]["arguments"] += fn.get("arguments") or ""
                        if watch.feed(d):
                            await stream.aclose()
                            break
                except (RuntimeError, httpx.TransportError) as exc:
                    overflow = isinstance(exc, RuntimeError) and agent.CONTEXT_OVERFLOW.search(str(exc))
                    if retries < 3 and not text and not calls and overflow:
                        # The size estimate was off: retry at the size the server named, else with half the history.
                        new_limit = providers.learn_context(connection, exc)
                        if not new_limit or new_limit == limit:
                            shrink *= 2
                        retries += 1
                        continue
                    if fallbacks and not text and not calls and not overflow and (can_fall_back or providers.unavailable(exc)):
                        # The helper model is down or unreachable (a laptop asleep, a server stopped): carry on
                        # with the session's model.
                        logging.info("helper model %s failed (%s); trying the next one", model_name, exc)
                        connection, can_fall_back = fallbacks.pop(0), False
                        model_name = connection["model"] if connection else None
                        system = helper_prompt(s, device, opts.get("snapshot"), model_name)
                        shrink, retries = 1, 0
                        continue
                    raise
                text = agent.TOOL_CALL_TEXT.sub("", agent.BOX_MARKERS.sub("", text))
                cut = watch.stuck or finish_reason == "length"
                if cut and cutoffs < cutoff.MAX_RETRIES:
                    cutoffs += 1
                    cutoff.retry(history, watch.stuck)
                    continue
                if not calls or cut:
                    report = cutoff.trim(text) + "\n\n[This report was cut off before the helper finished.]" if cut else text
                    break
                cutoffs = 0
                call_list = [calls[k] for k in sorted(calls)]
                for i, c in enumerate(call_list):
                    c["id"] = c["id"] or f"call_{secrets.token_hex(6)}_{i}"
                history.append({"role": "assistant", "content": text, "tool_calls": call_list,
                                **({"_anthropic_content": native} if native else {})})
                for call in call_list:
                    step["calls"] += 1
                    result = await _helper_call(run, idx, p, step, call, names)
                    history.append({"role": "tool", "tool_call_id": call["id"], "content": result[:MODEL_RESULT_CHARS]})
                if step["calls"] >= HELPER_TOOL_BUDGET:
                    history[-1]["content"] += "\n\n[Your tool budget is used up. Don't call more tools: write your report now.]"
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        error = (providers.describe_error(exc, connection) if isinstance(exc, httpx.HTTPError)
                 else str(exc)[:500] or type(exc).__name__)
        return finish("error", f"Error: the helper failed: {error}", error=error)
    report = report.strip()
    if not report:
        return finish("error", "The helper stopped without writing a report.", error="No report")
    return finish("done", report, report=report[:20000])


async def _helper_call(run: Run, idx: int, p: int, step: dict, call: dict, allowed: set) -> str:
    """One tool call by a helper, shown as a line inside the helper's step."""
    name = call["function"]["name"]
    try:
        args = json.loads(call["function"]["arguments"] or "{}")
        if not isinstance(args, dict):
            raise ValueError
    except ValueError:
        return "Error: the tool arguments were not valid JSON. Try again."
    if name not in allowed:
        return f"Error: tool {name} isn't available to helpers. Helpers can only read and search."
    sub = {"tool": name, "args": _display_args(name, args), "status": "running"}
    shown = len(step["steps"]) < HELPER_STEPS_SHOWN
    if shown:
        step["steps"].append(sub)
        _update(run, idx, p)
    status, output, display = await _exec(run.session, name, args)
    sub.update(status=status, **{k: v for k, v in display.items() if k in ("path", "lines", "total", "count", "error", "url", "title", "query")})
    if shown:
        _update(run, idx, p)
    return output
