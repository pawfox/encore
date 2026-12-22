"""Background tasks (run one at a time) and the scheduler that creates them."""
import asyncio
import json
import time
from datetime import datetime, timedelta

from . import agent, approvals, clock, db, limits, memory, notifications, providers, runs
from .model_manager import manager as model_manager

live: dict[int, dict] = {}          # task id -> in-progress message
_running: dict[int, asyncio.Task] = {}
_queue: asyncio.Queue = asyncio.Queue()


def user_settings(user_id: int) -> dict:
    row = db.one("SELECT data FROM user_settings WHERE user_id=?", user_id)
    # Pre-onboarding accounts count as set up once they've used the app (a connection alone doesn't count).
    onboarded = bool(row) or bool(db.one("SELECT 1 FROM chats WHERE user_id=? LIMIT 1", user_id))
    return {"onboarded": onboarded, "default_connection_id": None, "default_model": "",
            "system_connection_id": None, "system_model": "",
            "backup_connection_id": None, "backup_model": "",
            "helper_connection_id": None, "helper_model": "",   # coding agents' helpers; None = the session's model
            "custom": "", "temp": 0.7, "memory": True, "auto_memory": True, "display_name": "", "default_reasoning": "off",
            "default_web": True, "default_apps": True, "auto_scroll": True, "auto_preview": True, "suggestions_enabled": True, "show_metrics": True,
            "system_tasks": True,   # chat titles and suggestions written by the System model
            "time_format": "system", "timezone": None, "comfyui_url": "", "image_workflow": None, "image_workflow_name": "",   # IANA name; "" = the server's zone; None = not chosen yet (the app sets the device's)
            **(row["data"] if row else {})}


def memories_for(user_id: int, settings: dict):
    """The user's memories, or None when memory is off."""
    return memory.list_for(user_id) if settings.get("memory", True) else None


def create_task(user_id: int, prompt: str, title: str | None = None, options: dict | None = None,
                parent_id: int | None = None) -> int:
    title = (title or prompt).strip().replace("\n", " ")[:80]
    tid = db.run("INSERT INTO tasks(user_id,title,prompt,options,status,created,parent_id) VALUES(?,?,?,?,?,?,?)",
                 user_id, title, prompt, options or {}, "queued", time.time(), parent_id)
    _queue.put_nowait(tid)
    return tid


def create_scheduled(user_id: int, title: str, prompt: str, options: dict, kind: str, spec: dict,
                     enabled: bool, next_run: float | None) -> int:
    """A recurring task (a schedule). Not queued — the scheduler turns it into runs (child tasks)."""
    return db.run("INSERT INTO tasks(user_id,title,prompt,options,status,created,kind,spec,enabled,next_run) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?)",
                  user_id, title, prompt, options or {}, "scheduled", time.time(), kind, spec, int(enabled), next_run)


def cancel_task(tid: int):
    t = db.one("SELECT status FROM tasks WHERE id=?", tid)
    if not t:
        return
    if t["status"] == "queued":
        db.update("tasks", tid, status="cancelled", finished=time.time())
    elif tid in _running:
        _running[tid].cancel()


async def _run(tid: int):
    t = db.one("SELECT * FROM tasks WHERE id=?", tid)
    if not t or t["status"] != "queued":
        return
    opts = {"web": True, "think": False, "mcp": True, "remember": False, "notify": "always", **t["options"]}
    settings = user_settings(t["user_id"])
    prompt, judged = runs.prepare(t, opts, settings)
    never = bool(t.get("parent_id")) and opts["notify"] == "never"
    db.update("tasks", tid, status="running", started=time.time())
    tool_budget = limits.get()["task"]
    history = [
        {"role": "system", "content": agent.system_prompt(settings, web=opts["web"], mcp_on=opts["mcp"],
                                                           task_mode=True, budget=tool_budget,
                                                           memories=memories_for(t["user_id"], settings),
                                                           use_browser=agent.browser_offered(opts["web"], t["user_id"], "task"))},
        {"role": "user", "content": prompt},
    ]
    msg = live[tid] = {"role": "assistant", "content": "", "reasoning": "", "steps": []}
    last_save = 0.0

    async def on_event(kind, payload):
        nonlocal last_save
        if kind == "content":
            msg["content"] += payload
        elif kind == "content_set":
            msg["content"] = payload
        elif kind == "reasoning":
            msg["reasoning"] += payload
        elif kind == "steps":
            msg["steps"] = payload["steps"]
        if time.time() - last_save > 3:   # persist progress periodically
            last_save = time.time()
            db.update("tasks", tid, steps=msg["steps"])

    unanswered = False

    async def approve(step, conn, tool):
        nonlocal unanswered
        if unanswered:
            return {"approve": False, "expired": True}
        decision = await approvals.request(t["user_id"], step, conn, tool, title=t["title"], path=f"/#task/{tid}",
                                           notify=True, timeout=approvals.TASK_WAIT_SECONDS)
        unanswered = unanswered or decision["expired"]
        return decision

    try:
        connection = providers.get_or_default(opts.get("connection_id"),t["user_id"],opts.get("model"))
        if connection:
            history[0]["content"] = agent.system_prompt(settings,web=opts["web"],mcp_on=opts["mcp"],task_mode=True,budget=tool_budget,memories=memories_for(t["user_id"],settings),model_name=connection["model"],images=agent.image_tools(settings,t["user_id"]),use_browser=agent.browser_offered(opts["web"],t["user_id"],"task"))
        async with providers.model_lease(connection,scheduled=t.get("parent_id") is not None):
            final = await agent.run_agent(history, settings=settings, web=opts["web"], think=opts["think"],
                                          use_mcp=opts["mcp"], budget=tool_budget, on_event=on_event,
                                          user_id=t["user_id"], use_memory=settings.get("memory", True), usage_kind="task", reasoning_level=opts.get("reasoning_level"), connection=connection, affinity=f"task:{tid}", helpers=True, approve=approve, backup=providers.backup_connection(t["user_id"], connection), must_finish=True)
        result, news, summary = runs.verdict(final["content"]) if judged else (final["content"], None, "")
        quiet = news is False and not unanswered
        db.update("tasks", tid, status="done", finished=time.time(), result=result or summary,
                  reasoning=final.get("reasoning") or None, steps=final["steps"], stats=final.get("stats"),
                  seen=int(quiet or never), quiet=int(quiet), summary=summary or None)
    except asyncio.CancelledError:
        db.update("tasks", tid, status="cancelled", finished=time.time(), result=msg["content"] or None,
                  steps=msg["steps"])
    except Exception as e:  # noqa: BLE001
        db.update("tasks", tid, status="error", finished=time.time(), error=str(e)[:1000],
                  result=msg["content"] or None, steps=msg["steps"], seen=int(never))
        if not never:
            await notifications.task_finished(t, settings, failed=True, result=str(e))
    else:
        if not quiet and not never:
            await notifications.task_finished(t, settings, result="\n\n".join(x for x in (summary, result) if x))
    finally:
        live.pop(tid, None)


async def worker():
    # Re-queue tasks interrupted by the last shutdown.
    for t in db.all("SELECT id FROM tasks WHERE status IN ('queued','running') ORDER BY id"):
        db.update("tasks", t["id"], status="queued")
        _queue.put_nowait(t["id"])
    while True:
        tid = await _queue.get()
        job = asyncio.create_task(_run(tid))
        _running[tid] = job
        try:
            await asyncio.gather(job, return_exceptions=True)
        finally:
            _running.pop(tid, None)


# ------------------------------------------------------------------ scheduling
def next_run(kind: str, spec: dict, after: float | None = None, tz=None) -> float | None:
    """kinds: once {at:'YYYY-MM-DDTHH:MM'} | interval {minutes:N} | daily {time:'HH:MM'} | weekly {time, days:[0-6, Mon=0]}

    Times are wall-clock times in tz (a ZoneInfo, or None for the server's local time)."""
    now = datetime.fromtimestamp(after or time.time(), tz)
    if kind == "once":
        at = datetime.fromisoformat(spec["at"])
        if at.tzinfo is None and tz is not None:
            at = at.replace(tzinfo=tz)
        elif at.tzinfo is not None and tz is None:
            at = at.astimezone().replace(tzinfo=None)
        return at.timestamp() if at > now else None
    if kind == "interval":
        return (now + timedelta(minutes=max(1, int(spec["minutes"])))).timestamp()
    hh, mm = map(int, spec["time"].split(":"))
    days = set(spec.get("days") or range(7)) if kind == "weekly" else set(range(7))
    for i in range(8):
        cand = (now + timedelta(days=i)).replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand > now and cand.weekday() in days:
            return cand.timestamp()
    return None


def validate_schedule(kind: str, spec: dict, tz=None):
    if kind not in ("once", "interval", "daily", "weekly"):
        raise ValueError("Unknown schedule type")
    if kind == "once" and next_run(kind, spec, tz=tz) is None:
        raise ValueError("That time is in the past")
    if kind == "interval" and int(spec.get("minutes", 0)) < 5:
        raise ValueError("Interval must be at least 5 minutes")
    if kind == "weekly" and not spec.get("days"):
        raise ValueError("Pick at least one day")
    next_run(kind, spec, tz=tz)  # raises on bad time format


def reschedule_for(user_id: int):
    """Recompute upcoming runs after the user's time zone changes (intervals keep their pace)."""
    tz = clock.zone(user_settings(user_id))
    for t in db.all("SELECT * FROM tasks WHERE user_id=? AND kind IS NOT NULL AND enabled=1 AND kind!='interval'", user_id):
        try:
            nxt = next_run(t["kind"], t["spec"], tz=tz)
        except (ValueError, KeyError, TypeError):
            continue
        db.update("tasks", t["id"], next_run=nxt, enabled=1 if nxt else 0)


async def scheduler():
    while True:
        try:
            now = time.time()
            for t in db.all("SELECT * FROM tasks WHERE kind IS NOT NULL AND enabled=1 AND next_run IS NOT NULL AND next_run <= ?", now):
                tid = create_task(t["user_id"], t["prompt"], t["title"], t["options"], parent_id=t["id"])
                nxt = next_run(t["kind"], t["spec"], now, clock.zone(user_settings(t["user_id"])))
                db.update("tasks", t["id"], last_run=now, next_run=nxt, enabled=1 if nxt else 0)
        except Exception as e:  # noqa: BLE001
            print("[scheduler]", e, flush=True)
        await asyncio.sleep(20)
