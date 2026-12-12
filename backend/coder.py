"""Coding sessions: the model runs here on the server, and its tools run on a paired device through the encore agent.

A session belongs to one device and working folder. Each user prompt starts a turn that runs in the
background (closing the dashboard doesn't stop it); the dashboard follows along over Server-Sent Events.
"""
import asyncio
import json
import logging
import secrets
import time

import httpx

from . import agent, clock, db, devices, limits, notifications, providers, tasks, usage
from .mcp_manager import manager as mcp

MODES = ("read_only", "ask", "edits", "auto")
WRITE_TOOLS = {"write_file", "edit_file"}
EXEC_TOOLS = {"run_command", "process"}
WEB_TOOL_NAMES = {"web_search", "open_url"}
MODEL_RESULT_CHARS = 30_000      # one tool result, as the model sees it
CHARS_PER_TOKEN = 3
MIN_HISTORY_CHARS = 8_000        # room a session needs besides its system prompt and tools
KEEP_RECENT_TOOL_RESULTS = 6     # never trim these when the context gets tight
REPEAT_WARN = 3                  # the same call with the same result this often in one request: warn the model
REPEAT_STOP = 5                  # ...this often: take its tools away so it wraps up instead of looping
DEFAULT_CONTEXT_CHARS = 200_000
REPLY_RESERVE_TOKENS = 4096
HELPER_TOOLS = {"list_dir", "read_file", "search", "find_files"}
HELPER_TOOL_BUDGET = 30          # tool calls per helper
MAX_HELPERS = 8                  # helpers one reply can start at once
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
        self.saved_at = 0.0


# ------------------------------------------------------------------ helpers
def tool_specs(mode: str, web: bool, apps: tuple[list, dict] = ([], {})) -> list:
    tools = [t for t in CODE_TOOLS if mode != "read_only" or t["function"]["name"] not in WRITE_TOOLS | EXEC_TOOLS]
    specs, mapping = apps
    if mode == "read_only":
        specs = [t for t in specs if _app_read_only(mapping.get(t["function"]["name"]))]
    return tools + (agent.WEB_TOOLS if web else []) + specs + [DELEGATE_TOOL]


def app_tools(opts: dict) -> tuple[list, dict]:
    """The connected apps' (MCP servers') tools, when the session has apps on: specs plus a name → (conn, tool) map."""
    return mcp.tool_specs() if opts.get("mcp") else ([], {})


def _app_read_only(entry) -> bool:
    """Whether an app's tool says it only reads (MCP readOnlyHint); unmarked tools count as able to change things."""
    if not entry:
        return False
    conn, name = entry
    tool = next((t for t in conn.tools if t.name == name), None)
    hints = getattr(tool, "annotations", None)
    return bool(getattr(hints, "read_only_hint", None) or getattr(hints, "readOnlyHint", None))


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
        msgs = s["messages"]
        if msgs and msgs[-1].get("role") == "assistant":
            msgs[-1]["error"] = "Interrupted because the encore server restarted."
            for part in msgs[-1].get("parts", []):
                if part.get("status") in ("running", "approval"):
                    part["status"] = "error"
        db.update("code_sessions", s["id"], status="idle", messages=msgs)


# ------------------------------------------------------------------ public actions
def create(user_id: int, device_id: int, cwd: str, mode: str, options: dict) -> dict:
    now = time.time()
    sid = secrets.token_urlsafe(9)
    db.run("INSERT INTO code_sessions(id,user_id,device_id,title,cwd,mode,status,options,messages,history,created,updated) "
           "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", sid, user_id, device_id, "New session", cwd, mode, "idle", options, [], [], now, now)
    return db.one("SELECT * FROM code_sessions WHERE id=?", sid)


def start_turn(s: dict, prompt: str, options: dict | None = None):
    if s["id"] in runs:
        raise ValueError("The agent is still working on this session. Stop it or wait for it to finish.")
    if not s.get("device_id"):
        raise ValueError("This session's device was removed. Start a new session on another device.")
    if options:
        s["options"] = {**s["options"], **options}
    run = runs[s["id"]] = Run(s)
    run.task = asyncio.create_task(_turn(run, prompt))
    return run


def stop(sid: str):
    run = runs.get(sid)
    if run and run.task:
        run.task.cancel()


def decide(sid: str, step_id: str, approve: bool, always: bool = False, note: str = "") -> bool:
    run = runs.get(sid)
    fut = run and run.approvals.get(step_id)
    if not fut or fut.done():
        return False
    if approve and always:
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


def _size(m: dict) -> int:
    content = m.get("content")
    size = len(content) if isinstance(content, str) else 2000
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


def _trim(history: list, budget: int):
    """Make the history fit the character budget, cheapest losses first: old tool results, then the
    long arguments of old tool calls, then whole early turns. The latest request is always kept."""
    total = sum(_size(m) for m in history)
    if total <= budget:
        return
    tool_idx = [i for i, m in enumerate(history) if m.get("role") == "tool"]
    for i in tool_idx[:-KEEP_RECENT_TOOL_RESULTS] if len(tool_idx) > KEEP_RECENT_TOOL_RESULTS else []:
        if total <= budget:
            return
        m = history[i]
        if len(m["content"]) > 300:
            total -= len(m["content"]) - 70
            m["content"] = "[older tool output removed to save context; run the tool again if you need it]"
    call_idx = [i for i, m in enumerate(history) if m.get("role") == "assistant" and m.get("tool_calls")]
    for i in call_idx[:-KEEP_RECENT_TOOL_RESULTS] if len(call_idx) > KEEP_RECENT_TOOL_RESULTS else []:
        if total <= budget:
            return
        m = history[i]
        before = _size(m)
        if any([_shorten_arguments(c) for c in m["tool_calls"]]):
            m.pop("_anthropic_content", None)    # it holds the full arguments too
            total -= before - _size(m)
    # Still too long: drop the oldest turns whole (a turn starts at a user message), keeping the last one.
    starts = [i for i, m in enumerate(history) if m.get("role") == "user"]
    cut = 0
    for start in starts[1:]:
        if total <= budget:
            break
        total -= sum(_size(m) for m in history[cut:start])
        cut = start
    if cut:
        note = "[Earlier parts of this session were removed to fit the model's context.]"
        del history[:cut]
        first = history[0]
        if isinstance(first.get("content"), str) and not first["content"].startswith(note):
            first["content"] = note + "\n\n" + first["content"]
    if total <= budget:
        return
    # Still too long: the latest request itself ran for many steps. Drop its oldest steps (a reply with the
    # tool results that answer it), keeping the request and the most recent steps.
    start = next((i + 1 for i in range(len(history) - 1, -1, -1) if history[i].get("role") == "user"), 0)
    steps, i = [], start
    while i < len(history):
        end = i + 1
        while end < len(history) and history[end].get("role") == "tool":
            end += 1
        steps.append((i, end))
        i = end
    drop_to = start
    for begin, end in steps[:-KEEP_RECENT_TOOL_RESULTS]:
        if total <= budget:
            break
        total -= sum(_size(m) for m in history[begin:end])
        drop_to = end
    if drop_to > start:
        del history[start:drop_to]
        note = "[The earlier steps of this request were removed to fit the model's context. Check the current state with tools before relying on what you did before.]"
        request = history[start - 1] if start else None
        if request and isinstance(request.get("content"), str) and not request["content"].endswith(note):
            request["content"] += "\n\n" + note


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
            "- Before a group of tool calls, say in one short sentence what you're about to do. Work autonomously; only ask "
            "the user when you're truly blocked or a decision is theirs.\n"
            "- Finish with a concise summary in Markdown: what you changed (files), how you verified it, and anything left to do.")
    if not (info.get("git")):
        text += "\nGit is not installed on this device."
    if (s.get("options") or {}).get("mcp") and mcp.conns:
        text += ("\nYou also have tools from the user's connected apps (MCP servers), named server__tool. They run on the "
                 "encore server, not on the device; use them when the task needs them.")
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


async def _turn(run: Run, prompt: str):
    s = run.session
    sid = s["id"]
    now = time.time()
    user_msg = {"role": "user", "content": prompt, "created": now}
    msg = {"role": "assistant", "parts": [], "created": now}
    s["messages"] += [user_msg, msg]
    idx = len(s["messages"]) - 1
    if s["title"] == "New session":
        s["title"] = " ".join(prompt.split())[:80] or "Coding session"
        _emit(sid, {"t": "session", "title": s["title"]})
    _emit(sid, {"t": "msg", "i": idx - 1, "m": user_msg})
    _emit(sid, {"t": "msg", "i": idx, "m": msg})
    _set_status(run, "running")
    _repair_history(s["history"])
    s["history"].append({"role": "user", "content": prompt})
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
            if part.get("status") in ("running", "approval"):
                part["status"] = "stopped" if msg.get("stopped") else "error"
                _emit(sid, {"t": "part", "i": idx, "p": p, "part": part})
        for fut in run.approvals.values():
            if not fut.done():
                fut.cancel()
        _repair_history(s["history"])
        s["status"] = "error" if failed else "idle"
        runs.pop(sid, None)
        _save(s)
        _emit(sid, {"t": "msg", "i": idx, "m": msg})
        _emit(sid, {"t": "session", "status": s["status"]})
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
    repeats, looping = {}, False
    async with httpx.AsyncClient(timeout=httpx.Timeout(900, connect=10)) as client:
        while True:
            apps = app_tools(opts)
            tools = tool_specs(s["mode"], bool(opts.get("web")), apps)
            names = {t["function"]["name"]: apps[1].get(t["function"]["name"]) for t in tools}
            # Asked every round (it's cached): some servers only report it once the first request has loaded the model.
            limit = await providers.loaded_context(client, connection) if connection else None
            _trim(s["history"], _budget(limit, shrink, system, tools, connection and connection["model"]))
            body = {"messages": agent.with_clock([{"role": "system", "content": system}] + s["history"], clock.for_user(s["user_id"])), "stream": True, "temperature": 0.3,
                    "top_p": 0.9, "top_k": 20, "stream_options": {"include_usage": True},
                    "chat_template_kwargs": agent.thinking_options(False, opts.get("reasoning_level"))}
            if calls_used < tool_budget:
                body["tools"] = tools
            calls, finish, native, round_text = {}, None, None, ""
            text_p = think_p = None
            streamed = False
            t0 = time.perf_counter()
            try:
                async for payload in providers.stream(client, connection, body, agent.LLAMA, affinity=f"code:{s['id']}"):
                    streamed = True
                    if "_native_content" in payload:
                        native = payload["_native_content"]
                    if payload.get("usage"):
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
            except RuntimeError as exc:
                overflow = agent.CONTEXT_OVERFLOW.search(str(exc))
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
                part["text"] = agent.TOOL_CALL_TEXT.sub("", part["text"])
            if not calls:
                break
            if finish == "length":
                msg["parts"].append({"type": "notice", "text": "The model hit its output limit in the middle of a tool call."})
                break
            call_list = [calls[k] for k in sorted(calls)]
            for i, c in enumerate(call_list):
                c["id"] = c["id"] or f"call_{secrets.token_hex(6)}_{i}"
            s["history"].append({"role": "assistant", "content": round_text, "tool_calls": call_list,
                                 **({"_anthropic_content": native} if native else {})})
            # Helpers start together and run in parallel; the other calls run one by one, in order.
            helpers = {}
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
                        result = await _run_call(run, idx, call, names)
                    result = result[:MODEL_RESULT_CHARS]
                    seen = _count_repeat(repeats, call, result)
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
            if looping and calls_used < tool_budget:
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
    key = (fn["name"], args, result)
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
    step = {"type": "tool", "id": call["id"], "tool": name, "args": _display_args(name, args or {}), "status": "running"}
    p = _part(run, idx, step)
    t0 = [time.perf_counter()]

    def finish(status, model_text, /, **shown):
        step.update(status=status, secs=round(time.perf_counter() - t0[0], 1), **shown)
        _update(run, idx, p)
        return model_text

    if args is None:
        return finish("error", "Error: the tool arguments were not valid JSON. Try again.", error="Invalid arguments")
    if name not in allowed:
        why = ("not available in read-only mode" if name in WRITE_TOOLS | EXEC_TOOLS or (s["mode"] == "read_only" and name in app_tools(s["options"])[1])
               else "unknown")
        return finish("error", f"Error: tool {name} is {why}.", error=f"Tool {why}")

    if name == "delegate":
        return await _delegate(run, idx, p, step, args, finish)

    app = allowed.get(name)
    if app:
        step.update(server=app[0].cfg["name"], app_tool=app[1])
    if needs_approval(s["mode"], name, app):
        step["status"] = "approval"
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
            for key in ("preview", "preview_old", "preview_new"):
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


async def _exec(s: dict, name: str, args: dict, on_progress=None) -> tuple[str, str, dict]:
    """Run a tool on the session's device, or on the web. Returns (status, text for the model, fields to show)."""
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
        connection = providers.get(opts.get("connection_id"), s["user_id"], opts.get("model"))
        device = db.one("SELECT * FROM devices WHERE id=?", s["device_id"])
        if not device:
            raise RuntimeError("This session's device was removed.")
        model_name = connection["model"] if connection else None
        system = helper_prompt(s, device, opts.get("snapshot"), model_name)
        tools = helper_tool_specs(bool(opts.get("web")))
        names = {t["function"]["name"] for t in tools}
        history = [{"role": "user", "content": task}]
        affinity = f"code:{s['id']}:{step['id']}"
        report = ""
        async with httpx.AsyncClient(timeout=httpx.Timeout(900, connect=10)) as client:
            shrink, retries = 1, 0
            while True:
                limit = await providers.loaded_context(client, connection) if connection else None
                _trim(history, _budget(limit, shrink, system, tools, model_name))
                body = {"messages": agent.with_clock([{"role": "system", "content": system}] + history, clock.for_user(s["user_id"])), "stream": True,
                        "temperature": 0.3, "top_p": 0.9, "top_k": 20, "stream_options": {"include_usage": True},
                        "chat_template_kwargs": agent.thinking_options(False, opts.get("reasoning_level"))}
                if step["calls"] < HELPER_TOOL_BUDGET:
                    body["tools"] = tools
                calls, finish_reason, native, text = {}, None, None, ""
                try:
                    async for payload in providers.stream(client, connection, body, agent.LLAMA, affinity=affinity, report_endpoint=True):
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
                except RuntimeError as exc:
                    if retries < 3 and not text and not calls and agent.CONTEXT_OVERFLOW.search(str(exc)):
                        # The size estimate was off: retry at the size the server named, else with half the history.
                        new_limit = providers.learn_context(connection, exc)
                        if not new_limit or new_limit == limit:
                            shrink *= 2
                        retries += 1
                        continue
                    raise
                text = agent.TOOL_CALL_TEXT.sub("", agent.BOX_MARKERS.sub("", text))
                if not calls or finish_reason == "length":
                    report = text
                    break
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
