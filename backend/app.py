"""FastAPI app: auth, chats (streamed agent replies), background tasks (one-off and recurring), MCP connectors, static UI."""
import asyncio
import hashlib
import json
import os
import secrets
import shlex
import sqlite3
import time
from contextlib import asynccontextmanager, contextmanager
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from . import agent, approvals, audit, backups, browser, auth, clock, coder, db, devices, imagegen, limits, memory, pool, power, share, sysstats, tasks, titles, previews, notifications, reminders, providers, twofactor
from .auth import admin_user, confirmed_admin, current_user
from .model_manager import manager as model_manager
from .mcp_manager import manager as mcp

WEB_DIR = db.ROOT / "web"
STARTED_AT = time.monotonic()


@asynccontextmanager
async def lifespan(app):
    backups.apply_pending()
    db.init()
    coder.init()
    titles.clean_existing_titles()
    await model_manager.start()
    bg = [asyncio.create_task(tasks.worker()), asyncio.create_task(tasks.scheduler()), asyncio.create_task(titles.worker()), asyncio.create_task(reminders.worker()),
          asyncio.create_task(browser.reaper()), asyncio.create_task(backups.worker())]
    asyncio.create_task(mcp.start_all())
    asyncio.create_task(browser.probe())
    yield
    for t in bg:
        t.cancel()
    await asyncio.gather(*bg, return_exceptions=True)
    await browser.shutdown()
    await model_manager.close()
    await mcp.stop_all()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def no_cache(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Frame-Options"] = "DENY"
    return resp


# ======================================================================= auth
class Creds(BaseModel):
    username: str
    password: str


@app.get("/api/auth/status")
def auth_status(request: Request):
    needs_setup = db.one("SELECT COUNT(*) n FROM users")["n"] == 0
    return {"needs_setup": needs_setup, "user": auth.user_from_request(request)}


@app.post("/api/auth/setup")
def setup(c: Creds, request: Request, response: Response):
    if db.one("SELECT COUNT(*) n FROM users")["n"]:
        raise HTTPException(400, "Already set up")
    auth.validate_new(c.username, c.password)
    uid = db.run("INSERT INTO users(username,pw_hash,is_admin,created) VALUES(?,?,1,?)",
                 c.username, auth.hash_password(c.password), time.time())
    auth.set_cookie(response, auth.create_session(uid, request))
    return {"ok": True}


class LoginIn(Creds):
    code: str = Field(default="", max_length=60)


@app.post("/api/auth/login")
def login(c: LoginIn, request: Request, response: Response):
    ip = request.client.host if request.client else "?"
    auth.check_rate(ip)
    u = db.one("SELECT * FROM users WHERE username=?", c.username)
    if not u or not auth.verify_password(c.password, u["pw_hash"]):
        auth.record_fail(ip)
        raise HTTPException(401, "Wrong username or password")
    if twofactor.is_on(u["id"]):
        if not c.code.strip():
            return {"ok": False, "needs_code": True}
        if _check_code(u, c.code, ip) == "recovery":
            audit.log(u["id"], "Recovery code used", f"from {ip}")
    auth.set_cookie(response, auth.create_session(u["id"], request))
    audit.log(u["id"], "Signed in", f"from {ip}")
    return {"ok": True}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    if tok := request.cookies.get(auth.COOKIE):
        db.run("DELETE FROM sessions WHERE token=?", tok)
    response.delete_cookie(auth.COOKIE, path="/")
    return {"ok": True}


def _check_code(u, code: str, ip: str | None = None) -> str:
    key = f"code:{u['id']}"
    auth.check_rate(key)
    used = twofactor.check(u["id"], code)
    if not used:
        auth.record_fail(key)
        if ip:
            auth.record_fail(ip)
        raise HTTPException(401 if ip else 400, twofactor.WRONG)
    return used


class PasswordIn(BaseModel):
    password: str


class CodeIn(BaseModel):
    code: str = Field(max_length=60)


class PasswordAndCode(PasswordIn):
    code: str = Field(max_length=60)


@app.get("/api/auth/2fa")
def two_factor_status(u=Depends(current_user)):
    return twofactor.status(u["id"])


@app.post("/api/auth/2fa/start")
def two_factor_start(p: PasswordIn, u=Depends(current_user)):
    auth.check_password(u, p.password)
    try:
        return twofactor.begin(u["id"], u["username"])
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/auth/2fa/enable")
def two_factor_enable(c: CodeIn, request: Request, u=Depends(current_user)):
    try:
        codes = twofactor.finish(u["id"], c.code)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    auth.end_other_sessions(u["id"], request.cookies.get(auth.COOKIE))
    audit.log(u["id"], "Two-factor turned on")
    return {"codes": codes}


@app.post("/api/auth/2fa/codes")
def two_factor_codes(p: PasswordAndCode, u=Depends(current_user)):
    auth.check_password(u, p.password)
    _check_code(u, p.code)
    audit.log(u["id"], "New recovery codes")
    return {"codes": twofactor.new_codes(u["id"])}


@app.post("/api/auth/2fa/disable")
def two_factor_disable(p: PasswordAndCode, u=Depends(current_user)):
    auth.check_password(u, p.password)
    _check_code(u, p.code)
    twofactor.turn_off(u["id"])
    audit.log(u["id"], "Two-factor turned off")
    return {"ok": True}


class PwChange(BaseModel):
    old: str
    new: str


@app.post("/api/auth/password")
def change_password(p: PwChange, request: Request, u=Depends(current_user)):
    row = db.one("SELECT pw_hash FROM users WHERE id=?", u["id"])
    if not auth.verify_password(p.old, row["pw_hash"]):
        raise HTTPException(400, "Current password is wrong")
    auth.validate_new(u["username"], p.new)
    db.update("users", u["id"], pw_hash=auth.hash_password(p.new))
    auth.end_other_sessions(u["id"], request.cookies.get(auth.COOKIE))
    audit.log(u["id"], "Password changed", "")
    return {"ok": True}


@app.get("/api/auth/sessions")
def list_sessions(request: Request, u=Depends(current_user)):
    return auth.list_sessions(u["id"], request.cookies.get(auth.COOKIE))


@app.delete("/api/auth/sessions")
def end_other_sessions(request: Request, u=Depends(current_user)):
    auth.end_other_sessions(u["id"], request.cookies.get(auth.COOKIE))
    audit.log(u["id"], "Logged out other devices")
    return {"ok": True}


@app.delete("/api/auth/sessions/{sid}")
def end_session(sid: str, u=Depends(current_user)):
    if not auth.end_session(u["id"], sid):
        raise HTTPException(404, "That device is already logged out.")
    audit.log(u["id"], "Logged out a device")
    return {"ok": True}


@app.get("/api/audit")
def list_audit(u=Depends(current_user)):
    return audit.list_for(u["id"])


# ---- user management (admin)
class NewUser(Creds):
    is_admin: bool = False


@app.get("/api/users")
def list_users(_=Depends(admin_user)):
    return db.all("SELECT id, username, is_admin, created, "
                  "EXISTS(SELECT 1 FROM two_factor t WHERE t.user_id=users.id AND t.enabled=1) AS two_factor FROM users ORDER BY id")


@app.post("/api/users")
def add_user(n: NewUser, _=Depends(admin_user)):
    auth.validate_new(n.username, n.password)
    if db.one("SELECT 1 FROM users WHERE username=?", n.username):
        raise HTTPException(400, "That username is taken")
    db.run("INSERT INTO users(username,pw_hash,is_admin,created) VALUES(?,?,?,?)",
           n.username, auth.hash_password(n.password), int(n.is_admin), time.time())
    return {"ok": True}


@app.delete("/api/users/{uid}")
def delete_user(uid: int, u=Depends(admin_user)):
    if uid == u["id"]:
        raise HTTPException(400, "You can't delete yourself")
    db.run("DELETE FROM users WHERE id=?", uid)
    return {"ok": True}


@app.delete("/api/users/{uid}/2fa")
def reset_two_factor(uid: int, u=Depends(admin_user)):
    if uid == u["id"]:
        raise HTTPException(400, "Turn off your own two-factor login with a code.")
    target = db.one("SELECT username FROM users WHERE id=?", uid)
    if not target:
        raise HTTPException(404, "User not found")
    twofactor.turn_off(uid)
    audit.log(uid, "Two-factor turned off", f"by {u['username']}")
    audit.log(u["id"], "Two-factor turned off", f"for {target['username']}")
    return {"ok": True}


@app.get("/api/backups")
def list_backups(request: Request, _=Depends(admin_user)):
    return {**backups.status(), "confirmed": auth.is_confirmed(request)}


@app.post("/api/backups/confirm")
def confirm_backups(p: PasswordIn, request: Request, u=Depends(admin_user)):
    auth.check_password(u, p.password)
    auth.confirm_session(request)
    return {"ok": True}


@app.post("/api/backups/download")
def prepare_backup(u=Depends(confirmed_admin)):
    try:
        backups.prepare_download(u["id"])
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(500, f"Couldn't make the backup: {exc}") from exc
    return {"ok": True}


@app.get("/api/backups/download")
def download_backup(u=Depends(confirmed_admin)):
    path = backups.download_path(u["id"])
    if not path:
        raise HTTPException(404, "Prepare the backup again.")
    audit.log(u["id"], "Backup downloaded")
    return FileResponse(path, media_type="application/zip", filename=f"encore-backup-{time.strftime('%Y-%m-%d')}.zip",
                        background=BackgroundTask(path.unlink, missing_ok=True))


@app.post("/api/backups/upload")
async def upload_backup(request: Request, u=Depends(confirmed_admin)):
    try:
        await backups.receive(request.stream())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(500, f"Couldn't read the backup: {exc}") from exc
    audit.log(u["id"], "Restore prepared", "from an uploaded file")
    return {"ok": True}


@app.post("/api/backups/{name}/restore")
def restore_backup(name: str, u=Depends(confirmed_admin)):
    try:
        backups.stage_kept(name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(500, f"Couldn't read the backup: {exc}") from exc
    audit.log(u["id"], "Restore prepared", name)
    return {"ok": True}


@app.delete("/api/backups/restore")
def cancel_restore(u=Depends(admin_user)):
    backups.cancel_restore()
    audit.log(u["id"], "Restore cancelled")
    return {"ok": True}


# ======================================================================= settings & health
@app.get("/api/settings")
def get_settings(u=Depends(current_user)):
    return {**tasks.user_settings(u["id"]), "server_timezone": clock.server_zone_name()}


@app.put("/api/settings")
def put_settings(data: dict, u=Depends(current_user)):
    previous = tasks.user_settings(u["id"])
    data = {**previous, **data}
    clean = {"custom": str(data.get("custom", ""))[:4000], "temp": max(0.0, min(1.5, float(data.get("temp", 0.7)))),
             "memory": bool(data.get("memory", True)), "auto_memory": bool(data.get("auto_memory", True))}
    reasoning = data.get("default_reasoning", "off")
    time_format = data.get("time_format", "system")
    if reasoning not in ("off", "low", "high", "xhigh"):
        raise HTTPException(400, "Invalid default reasoning level")
    if time_format not in ("system", "12h", "24h"):
        raise HTTPException(400, "Invalid time format")
    timezone = data.get("timezone")
    if timezone is not None and (not isinstance(timezone, str) or not clock.valid(timezone)):
        raise HTTPException(400, "Unknown time zone")
    clean.update(display_name=str(data.get("display_name") or "").strip()[:64],
                 default_reasoning=reasoning, time_format=time_format, timezone=timezone)
    for key in ("default_web", "default_apps", "auto_scroll", "auto_preview", "suggestions_enabled", "show_metrics", "system_tasks"):
        if not isinstance(data.get(key), bool):
            raise HTTPException(400, f"{key} must be true or false")
        clean[key] = data[key]
    avatar = str(data.get("avatar") or "").strip()[:500]
    if avatar and not avatar.startswith(("https://", "http://")):
        raise HTTPException(400, "Profile picture must be an http(s) URL")
    clean["avatar"] = avatar
    try:
        clean["comfyui_url"] = imagegen.normalize_url(str(data.get("comfyui_url") or ""))[:300]
        clean["image_workflow"] = imagegen.parse_workflow(data["image_workflow"]) if data.get("image_workflow") else None
        clean["image_workflow_name"] = str(data.get("image_workflow_name") or "")[:120] if clean["image_workflow"] else ""
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        clean["power"] = power.clean_settings(data.get("power"), u["id"])
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    clean.update(_default_model_fields(data, u["id"]), onboarded=bool(data.get("onboarded")))
    system = _default_model_fields({"default_connection_id": data.get("system_connection_id"), "default_model": data.get("system_model")}, u["id"])
    clean.update(system_connection_id=system["default_connection_id"], system_model=system["default_model"])
    helper = _default_model_fields({"default_connection_id": data.get("helper_connection_id"), "default_model": data.get("helper_model")}, u["id"])
    clean.update(helper_connection_id=helper["default_connection_id"], helper_model=helper["default_model"])
    backup = _default_model_fields({"default_connection_id": data.get("backup_connection_id"), "default_model": data.get("backup_model")}, u["id"])
    clean.update(backup_connection_id=backup["default_connection_id"] if backup["default_model"] else None, backup_model=backup["default_model"])
    db.run("INSERT INTO user_settings(user_id,data) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET data=excluded.data",
           u["id"], clean)
    if (timezone or "") != (previous.get("timezone") or ""):
        tasks.reschedule_for(u["id"])
    return {**clean, "server_timezone": clock.server_zone_name()}


def _default_model_fields(data, user_id):
    """The connection and model new chats start with."""
    cid, model = data.get("default_connection_id"), str(data.get("default_model") or "").strip()[:200]
    if not isinstance(cid, int) or not providers.find(cid, user_id):
        return {"default_connection_id": None, "default_model": ""}
    return {"default_connection_id": cid, "default_model": model}


class Onboarding(BaseModel):
    display_name: str = Field(default="", max_length=64)
    custom: str = Field(default="", max_length=4000)
    default_web: bool = True
    default_apps: bool = True
    memory: bool = True
    suggestions_enabled: bool = True
    timezone: str | None = Field(default=None, max_length=64)
    connection_id: int
    model: str = Field(min_length=1, max_length=200)


@app.post("/api/onboarding")
def finish_onboarding(data: Onboarding, u=Depends(current_user)):
    """Finish guided setup; requires a model connection."""
    if not providers.find(data.connection_id, u["id"]):
        raise HTTPException(400, "Connect a model before finishing setup")
    if not data.model.strip():
        raise HTTPException(400, "Choose a model")
    payload = data.model_dump(exclude={"connection_id", "model"})
    payload.update(display_name=data.display_name.strip(), default_connection_id=data.connection_id,
                   default_model=data.model.strip(), onboarded=True)
    # The zone is detected from the device, not typed in, so one this server doesn't know shouldn't block setup.
    # Left unset, the app offers it again on the next visit.
    if payload.get("timezone") and not clock.valid(payload["timezone"]):
        payload["timezone"] = None
    return put_settings(payload, u)


class ModelConnectionIn(BaseModel):
    name: str = Field(min_length=1,max_length=80)
    kind: Literal["openai","llama","anthropic"]
    base_url: str = Field(min_length=1,max_length=500)
    api_key: str | None = Field(default=None,max_length=8192)
    reasoning_mode: Literal["auto","none","openai","llama","anthropic_adaptive","anthropic_budget"] = "none"
    max_tokens: int = Field(default=4096,ge=128,le=131072)
    keep_loaded: bool = False
    shared: bool = False
    pool: str = Field(default="", max_length=60)
    slots: int = Field(default=1, ge=1, le=256)


def _connection_fields(data, previous=None):
    try:base_url=providers.normalize_url(data.base_url)
    except ValueError as exc:raise HTTPException(400,str(exc)) from exc
    if not data.name.strip():raise HTTPException(400,"Name is required")
    if (data.kind=="anthropic" and data.reasoning_mode not in ("none","anthropic_adaptive","anthropic_budget")) or (data.kind!="anthropic" and data.reasoning_mode.startswith("anthropic")):
        raise HTTPException(400,"Choose reasoning controls compatible with this API type")
    from . import provider_keys
    from urllib.parse import urlsplit
    same_origin = previous and urlsplit(previous["base_url"]).netloc == urlsplit(base_url).netloc and urlsplit(previous["base_url"]).scheme == urlsplit(base_url).scheme
    key=provider_keys.encrypt(data.api_key.strip()) if data.api_key and data.api_key.strip() else previous["key_cipher"] if same_origin else ""
    return dict(name=data.name.strip(),kind=data.kind,base_url=base_url,key_cipher=key,reasoning_mode=data.reasoning_mode,max_tokens=data.max_tokens,keep_loaded=int(data.keep_loaded),
                pool=" ".join(data.pool.split()),slots=data.slots)


def _check_sharing(data, user_id):
    admin = providers._is_admin(user_id)
    if data.shared and not admin:
        raise HTTPException(403, "Only admins can share a connection with everyone")
    if providers.policy()["admins_only"] and not admin:
        raise HTTPException(403, "Only admins can add or change model connections on this server")


@app.get("/api/model-connections")
def model_connections(u=Depends(current_user)):
    return [providers.public(row, u["id"]) for row in providers.visible(u["id"])]


@app.get("/api/model-connections/status")
async def model_connection_status(u=Depends(current_user)):
    """Whether each connection is ready, busy or offline. Busy is the same for every user: it counts all of their requests."""
    rows = providers.visible(u["id"])
    groups = {row["id"]: pool.members(row) for row in rows}
    await pool.refresh(list({m["id"]: m for group in groups.values() for m in group}.values()))
    return {str(cid): pool.describe(group) for cid, group in groups.items()}


class ConnectionPolicy(BaseModel):
    admins_only: bool


@app.get("/api/connection-policy")
def connection_policy(u=Depends(current_user)):
    return providers.policy() | {"can_add": not providers.policy()["admins_only"] or providers._is_admin(u["id"])}


class ToolLimits(BaseModel):
    chat: int | None = Field(None, ge=1, le=limits.MAX_LIMIT)
    task: int | None = Field(None, ge=1, le=limits.MAX_LIMIT)
    coding: int | None = Field(None, ge=1, le=limits.MAX_LIMIT)


@app.get("/api/tool-limits")
def get_tool_limits(_=Depends(current_user)):
    return limits.get() | {"defaults": limits.DEFAULTS, "max": limits.MAX_LIMIT}


@app.put("/api/tool-limits")
def set_tool_limits(data: ToolLimits, _=Depends(admin_user)):
    return limits.save(data.model_dump()) | {"defaults": limits.DEFAULTS, "max": limits.MAX_LIMIT}


@app.put("/api/connection-policy")
def set_connection_policy(data: ConnectionPolicy, u=Depends(current_user)):
    if not providers._is_admin(u["id"]):
        raise HTTPException(403, "Admins only")
    return providers.set_policy(data.admins_only) | {"can_add": True}


@app.post("/api/model-connections")
def add_model_connection(data:ModelConnectionIn,u=Depends(current_user)):
    _check_sharing(data, u["id"])
    fields=_connection_fields(data)
    cid=db.run("INSERT INTO model_connections(user_id,name,kind,base_url,model,key_cipher,reasoning_mode,max_tokens,keep_loaded,pool,slots,shared) VALUES(?,?,?,?,'',?,?,?,?,?,?,?)",u["id"],*(fields[k] for k in ("name","kind","base_url","key_cipher","reasoning_mode","max_tokens","keep_loaded","pool","slots")),int(data.shared))
    return providers.public(db.one("SELECT * FROM model_connections WHERE id=?",cid),u["id"])


def _editable_connection(cid, u):
    row = providers.find(cid, u["id"])
    if not row:
        raise HTTPException(404, "Connection not found")
    if not providers.can_edit(row, u["id"]):
        raise HTTPException(403, "Only admins can change shared connections")
    return row


@app.put("/api/model-connections/{cid}")
def update_model_connection(cid:int,data:ModelConnectionIn,u=Depends(current_user)):
    previous=_editable_connection(cid,u)
    _check_sharing(data, u["id"])
    if previous.get("buddy_peer") and data.shared:
        raise HTTPException(400, "A buddy lent their GPU to you, not to everyone here, so it can't be shared")
    db.update("model_connections",cid,**_connection_fields(data,previous),shared=int(data.shared))
    pool.forget(previous)
    return providers.public(db.one("SELECT * FROM model_connections WHERE id=?",cid),u["id"])


@app.delete("/api/model-connections/{cid}")
def delete_model_connection(cid:int,u=Depends(current_user)):
    _editable_connection(cid,u)
    db.run("DELETE FROM model_connections WHERE id=?",cid)
    return {"ok":True}


@app.get("/api/model-connections/{cid}/models")
async def connection_models(cid:int,u=Depends(current_user)):
    try:
        connection=providers.get(cid,u["id"],need_model=False)
        async with providers.client_for(connection,timeout=15) as client:
            response=await client.get(connection["base_url"]+"/models",headers=providers.headers(connection))
        if response.status_code!=200:raise ValueError(f"Model listing failed (HTTP {response.status_code}). Check the base URL and API key.")
        data=response.json()
        return {"models":[item["id"] for item in data.get("data",[]) if isinstance(item.get("id"),str)]}
    except (ValueError,httpx.HTTPError) as exc:
        raise HTTPException(400,str(exc) if isinstance(exc,ValueError) else "Could not connect to this API") from exc


@app.get("/api/notifications/devices")
def device_notifications(u=Depends(current_user)):
    return notifications.device_config(u["id"])


class DeviceNotifications(BaseModel):
    enabled: bool = False
    include_preview: bool = False
    base_url: str = Field(default="", max_length=300)


@app.put("/api/notifications/devices")
def save_device_notifications(data: DeviceNotifications, u=Depends(current_user)):
    from urllib.parse import urlsplit
    base_url = data.base_url.strip().rstrip("/")
    if base_url:
        parts = urlsplit(base_url)
        if parts.scheme not in ("https", "http") or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            raise HTTPException(400, "Enter an http(s) address for encore without a query, fragment or credentials")
    config = {**notifications.device_config(u["id"]), "enabled": data.enabled, "include_preview": data.include_preview, "base_url": base_url}
    db.run("UPDATE notification_channels SET data=? WHERE user_id=?", config, u["id"])
    return config


@app.post("/api/notifications/devices/test")
async def test_device_notifications(u=Depends(current_user)):
    try:
        await notifications.send_devices(notifications.device_config(u["id"]), "Test notification", "Your devices are connected to encore.")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "ntfy could not accept the notification. Check the server connection and try again.") from exc
    return {"ok": True}


# ======================================================================= images
class ComfyInspect(BaseModel):
    url: str = Field(min_length=1, max_length=300)
    workflow: dict | str


@app.get("/api/images/templates")
def image_templates(u=Depends(current_user)):
    return imagegen.templates()


@app.post("/api/images/inspect")
async def inspect_image_workflow(data: ComfyInspect, u=Depends(current_user)):
    """Check a workflow against a ComfyUI server: its model-file choices and what Encore will fill in."""
    try:
        workflow = imagegen.parse_workflow(data.workflow)
        return {"workflow": workflow, **await imagegen.inspect(imagegen.normalize_url(data.url), workflow)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/images/{name}")
def get_image(name: str, u=Depends(current_user)):
    path = imagegen.path_for(u["id"], name)
    if not path:
        raise HTTPException(404, "Image not found")
    return FileResponse(path, media_type=imagegen.media_type(name), headers={"Cache-Control": "private, max-age=31536000, immutable"})


# ======================================================================= memory
class MemoryIn(BaseModel):
    content: str = Field(min_length=1, max_length=memory.MAX_LEN)


@app.get("/api/memories")
def list_memories(u=Depends(current_user)):
    return memory.list_for(u["id"])


@app.post("/api/memories")
def add_memory(m: MemoryIn, u=Depends(current_user)):
    try:
        return {"id": memory.add(u["id"], m.content)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.put("/api/memories/{mid}")
def edit_memory(mid: int, m: MemoryIn, u=Depends(current_user)):
    if not db.one("SELECT 1 FROM memories WHERE id=? AND user_id=?", mid, u["id"]):
        raise HTTPException(404, "Memory not found")
    db.update("memories", mid, content=" ".join(m.content.split()))
    return {"ok": True}


@app.delete("/api/memories/{mid}")
def delete_memory(mid: int, u=Depends(current_user)):
    memory.delete(u["id"], mid)
    return {"ok": True}


@app.delete("/api/memories")
def clear_memories(u=Depends(current_user)):
    db.run("DELETE FROM memories WHERE user_id=?", u["id"])
    return {"ok": True}


@app.get("/api/system")
async def system_stats(_=Depends(current_user)):
    return await asyncio.to_thread(sysstats.snapshot)


class ReminderCreate(BaseModel):
    message: str = Field(min_length=1, max_length=1000)
    delay_seconds: float | None = None
    at: str | None = None


@app.get("/api/reminders")
def list_reminders(u=Depends(current_user)):
    return reminders.list_for(u["id"])


@app.post("/api/reminders")
def create_reminder(data: ReminderCreate, u=Depends(current_user)):
    try:
        return reminders.create(u["id"], data.message, delay_seconds=data.delay_seconds, at=data.at)
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.delete("/api/reminders/{rid}")
def cancel_reminder(rid: int, u=Depends(current_user)):
    if not reminders.cancel(u["id"], rid):
        raise HTTPException(409, "Reminder is already sent, sending, cancelled, or not found")
    return {"ok": True}


class ModelState(BaseModel):
    loaded: bool


@app.post("/api/model")
async def change_model(data: ModelState, _=Depends(admin_user)):
    from .model_manager import ModelUnavailable
    try:
        return await model_manager.set_loaded(data.loaded)
    except ModelUnavailable as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/health")
async def health(u=Depends(current_user)):
    busy = bool(titles.active or tasks.live)
    model = "offline"
    # Only probe llama-server when running; a refused connection takes ~2s on Windows.
    if model_manager.state in ("ready", "loading") or model_manager.leases:
        try:
            async with httpx.AsyncClient(timeout=3) as c:
                r = await c.get(f"{agent.LLAMA}/health")
                if r.status_code == 200:
                    slots = await c.get(f"{agent.LLAMA}/slots")
                    if slots.status_code == 200:
                        busy = busy or any(slot.get("is_processing", False) for slot in slots.json())
            model = "ready" if r.status_code == 200 else "loading"
        except httpx.HTTPError:
            model = "offline"
    unseen = db.one("SELECT COUNT(*) n FROM tasks WHERE user_id=? AND seen=0 AND status IN ('done','error')", u["id"])["n"]
    running = db.one("SELECT COUNT(*) n FROM tasks WHERE user_id=? AND status IN ('queued','running')", u["id"])["n"]
    mcp_tools = sum(len(c.tools) for c in mcp.conns.values() if c.status == "connected")
    return {"model_control": model_manager.snapshot(), "model": model, "unseen_tasks": unseen, "active_tasks": running, "mcp_tools": mcp_tools,
            "busy": busy or bool(coder.runs), "code": coder.counts(u["id"]), "share_pending": share.pending_count(u["id"]),
            "approvals": approvals.list_for(u["id"])}


@app.get("/api/about")
async def about(_=Depends(current_user)):
    import platform
    import psutil
    from importlib.metadata import version
    control = model_manager.snapshot()
    system = await asyncio.to_thread(sysstats.snapshot)
    model = {"name": "Qwen4-35B-A3B", "quantization": "Q4_K_M", "engine": "llama.cpp",
             "context_tokens": 32768, "vision": None, "state": control["state"],
             "desired_loaded": control["desired_loaded"], "temporary": control["temporary"]}
    if control["state"] == "ready":
        try:
            async with httpx.AsyncClient(timeout=3) as client:
                response = await client.get(f"{agent.LLAMA}/props")
                if response.status_code == 200:
                    props = response.json()
                    model["alias"] = props.get("model_alias")
                    model["quantization"] = props.get("model_ftype") or model["quantization"]
                    model["context_tokens"] = props.get("default_generation_settings", {}).get("n_ctx", 32768)
                    model["vision"] = props.get("modalities", {}).get("vision", False)
        except httpx.HTTPError:
            pass
    return {"system": {"os": f"{platform.system()} {platform.release()}", "architecture": platform.machine(),
                       "processor": platform.processor(), "physical_cores": psutil.cpu_count(logical=False),
                       "logical_cores": psutil.cpu_count(), "ram_total": system["ram_total"],
                       "gpu": system.get("gpu")},
            "server": {"python": platform.python_version(), "fastapi": version("fastapi"),
                       "uptime_seconds": round(time.monotonic() - STARTED_AT)}, "model": model}


@app.get("/api/suggestions")
def suggestions(u=Depends(current_user)):
    settings = tasks.user_settings(u["id"])
    if not settings.get("suggestions_enabled", True) or not settings.get("system_tasks", True):
        return {"items": [], "generated": None}
    row = db.one("SELECT data,generated FROM recommendations WHERE user_id=?", u["id"])
    return {"items": row["data"] if row else [], "generated": row["generated"] if row else None}


@app.get("/api/usage")
async def usage_analytics(u=Depends(current_user)):
    totals = db.one("SELECT COUNT(*) requests, COALESCE(SUM(prompt_tokens),0) input_tokens, "
                    "COALESCE(SUM(completion_tokens),0) output_tokens, MIN(created) started, "
                    "COALESCE(SUM(energy_wh),0) energy_wh, COALESCE(SUM(CASE WHEN local=1 THEN seconds END),0) gpu_seconds "
                    "FROM usage_events WHERE user_id=?", u["id"])
    events = db.all("SELECT created,kind,prompt_tokens,completion_tokens,model,cached_tokens,seconds,energy_wh,local "
                    "FROM usage_events WHERE user_id=? AND created>=? ORDER BY created", u["id"], time.time() - 30 * 86400)
    settings = power.settings_for(u["id"])
    source = power.source_of(u["id"], settings)
    reading = power.latest(source)
    if source not in (None, "fixed") and (not reading or time.time() - reading["at"] > 30):
        try:
            watts = await asyncio.wait_for(power.read_now(source), power.DEVICE_TIMEOUT + 1)
        except asyncio.TimeoutError:
            watts = None
        reading = {"watts": watts, "at": time.time()} if watts is not None else None
    devices_list = [{"id": d["id"], "name": d["name"]} for d in db.all("SELECT id,name FROM devices WHERE user_id=? ORDER BY name", u["id"])]
    return {"totals": totals, "events": events,
            "power": {"settings": settings, "source": source, "reading": reading, "host": power._host_readable(),
                      "devices": devices_list}}


# ======================================================================= chats
def _chat(cid: str, u):
    c = db.one("SELECT * FROM chats WHERE id=? AND user_id=?", cid, u["id"])
    if not c:
        raise HTTPException(404, "Chat not found")
    return c


@app.get("/api/chats")
def list_chats(q: str = "", u=Depends(current_user)):
    if q:
        like = f"%{q}%"
        return db.all("SELECT id,title,updated,pinned FROM chats WHERE user_id=? AND (title LIKE ? OR messages LIKE ?) "
                      "ORDER BY pinned DESC, updated DESC", u["id"], like, like)
    return db.all("SELECT id,title,updated,pinned FROM chats WHERE user_id=? ORDER BY pinned DESC, updated DESC", u["id"])


@app.get("/api/chats/{cid}")
def get_chat(cid: str, u=Depends(current_user)):
    return {**_chat(cid, u), "live": cid in live_replies}


class ChatPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    pinned: bool | None = None


@app.patch("/api/chats/{cid}")
def rename_chat(cid: str, p: ChatPatch, u=Depends(current_user)):
    _chat(cid, u)
    fields = {}
    if p.title is not None:
        if not p.title.strip():
            raise HTTPException(400, "Title cannot be blank")
        fields.update(title=p.title.strip(), title_manual=1)
    if p.pinned is not None:
        fields["pinned"] = int(p.pinned)
    db.update("chats", cid, **fields)
    return {"ok": True}


@app.delete("/api/chats/{cid}")
def delete_chat(cid: str, u=Depends(current_user)):
    db.run("DELETE FROM chats WHERE id=? AND user_id=?", cid, u["id"])
    db.run("DELETE FROM recommendations WHERE user_id=?", u["id"])
    return {"ok": True}


@app.delete("/api/chats")
def delete_all_chats(u=Depends(current_user)):
    db.run("DELETE FROM chats WHERE user_id=?", u["id"])
    db.run("DELETE FROM recommendations WHERE user_id=?", u["id"])
    return {"ok": True}


class Document(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    text: str | None = Field(default=None, max_length=1_500_000)     # a text file, read by the browser
    data: str | None = Field(default=None, max_length=15_000_000)    # a PDF, base64; the server extracts its text


class IncognitoMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(default="", max_length=80000)
    images: list[str] = Field(default_factory=list, max_length=4)
    documents: list[Document] = Field(default_factory=list, max_length=8)
    image_prompts: list[str] = Field(default_factory=list, max_length=4)   # what an assistant reply's images were


class Send(BaseModel):
    connection_id: int | None = Field(default=None, gt=0)
    model: str | None = Field(default=None, max_length=200)
    incognito: bool = False
    incognito_personalization: bool = False
    incognito_history: list[IncognitoMessage] = Field(default_factory=list, max_length=80)
    chat_id: str | None = None
    content: str | None = None       # new user message
    images: list[str] = Field(default_factory=list, max_length=4)
    documents: list[Document] = Field(default_factory=list, max_length=8)
    edit_index: int | None = None    # replace the user message at this index (drops everything after)
    regenerate: bool = False         # drop the last assistant reply and answer again
    web: bool = True
    think: bool = False
    reasoning_level: Literal["off", "low", "high", "xhigh"] | None = None
    mcp: bool = True


def _sse(obj) -> str:
    return f"data: {json.dumps(obj)}\n\n"


# Set when the server is told to stop. The dashboard's live streams never end by themselves, and the server
# waits for every open request before it stops: without this, one open dashboard kept it from stopping at all.
stopping = asyncio.Event()


class ServerStopping(Exception):
    pass


async def _next_event(q: asyncio.Queue, timeout: float = 15):
    """The next item from a stream's queue, or None after `timeout` seconds of quiet (time for a keep-alive).
    Raises ServerStopping once the server is shutting down, so the stream can end."""
    if stopping.is_set():
        raise ServerStopping
    get, stop = asyncio.ensure_future(q.get()), asyncio.ensure_future(stopping.wait())
    try:
        await asyncio.wait({get, stop}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.cancel()
        if not get.done():
            get.cancel()
    if get.done() and not get.cancelled():
        return get.result()
    if stopping.is_set():
        raise ServerStopping
    return None


MAX_DOCS = 8
MAX_DOC_TEXT = 50_000          # characters of text kept per document
MAX_DOC_TOTAL = 200_000        # characters of text kept across all documents
MAX_PDF_BYTES = 10 * 1024 * 1024


def _pdf_text(raw: bytes) -> str:
    try:
        import io
        from pypdf import PdfReader
    except ImportError:
        raise HTTPException(400, "PDF attachments need the pypdf package on the server")
    try:
        reader = PdfReader(io.BytesIO(raw))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception as exc:  # noqa: BLE001 - a corrupt or encrypted PDF
        raise HTTPException(400, f"Could not read the PDF: {str(exc)[:200]}") from exc


def _prepare_documents(docs) -> list[dict]:
    """Validate document attachments and return [{name, text}] with the text capped."""
    if not isinstance(docs, list):
        raise HTTPException(400, "Documents must be a list")
    if len(docs) > MAX_DOCS:
        raise HTTPException(400, f"Attach up to {MAX_DOCS} documents per message")
    out, total = [], 0
    for d in docs:
        if not isinstance(d, dict):
            raise HTTPException(400, "Each document needs a name")
        name = " ".join(str(d.get("name") or "").split())[:200]
        if not name:
            raise HTTPException(400, "Each document needs a name")
        text, data = d.get("text"), d.get("data")
        if data:
            import base64, binascii
            try:
                raw = base64.b64decode(data, validate=True)
            except (ValueError, binascii.Error):
                raise HTTPException(400, f"{name} is not a valid file")
            if len(raw) > MAX_PDF_BYTES:
                raise HTTPException(400, f"{name} must be 10 MB or smaller")
            text = _pdf_text(raw)
        text = str(text or "")
        if not text.strip():
            raise HTTPException(400, f"{name} is empty or couldn't be read as text")
        text = text[:MAX_DOC_TEXT]
        if total >= MAX_DOC_TOTAL:
            text = ""
        else:
            text = text[:MAX_DOC_TOTAL - total]
        total += len(text)
        if text.strip():
            out.append({"name": name, "text": text})
    return out


def _chat_context(s: "Send", u, messages: list, connection) -> dict:
    """What a chat reply runs with: settings, tools on or off, and the model history (system prompt first).
    The cache warm-up builds its request from the same, so it matches the real one."""
    settings = tasks.user_settings(u["id"])
    # Incognito images aren't saved: they come back inline and live only in the open page.
    images = ({"url": settings["comfyui_url"], "workflow": settings["image_workflow"], "owner": None if s.incognito else u["id"]}
              if settings.get("comfyui_url") and settings.get("image_workflow") else None)
    if s.incognito and not s.incognito_personalization:
        settings = {"temp": settings.get("temp", 0.7), "memory": False}
    use_mcp = s.mcp and bool(mcp.conns) and not s.incognito
    tool_budget = limits.get()["chat"]
    history = [{"role": "system", "content": agent.system_prompt(settings, web=s.web, mcp_on=use_mcp,
                                                                  task_mode=False, budget=tool_budget,
                                                                  memories=None if s.incognito and not s.incognito_personalization else tasks.memories_for(u["id"], settings), incognito=s.incognito, model_name=connection["model"] if connection else None,
                                                                  images=bool(images),
                                                                  use_browser=agent.browser_offered(s.web, u["id"], "incognito" if s.incognito else "chat"))}]
    for m in messages:
        content = m["content"]
        if m.get("documents"):
            docs = "\n\n".join(f"--- Attached document: {d['name']} ---\n{d['text']}" for d in m["documents"])
            content = f"{docs}\n\n{content}" if content else docs
        if m.get("images"):
            content = [{"type": "text", "text": content or "Describe this image."}] + [
                {"type": "image_url", "image_url": {"url": image}} for image in m["images"]]
        if m.get("image_prompts"):
            m = {**m, "steps": [{"type": "image", "url": "inline", "prompt": p[:1000]} for p in m["image_prompts"]]}
        history += agent.replay({**m, "content": content})
    return {"settings": settings, "images": images, "use_mcp": use_mcp, "tool_budget": tool_budget, "history": history}


@app.post("/api/chat")
async def chat(s: Send, u=Depends(current_user)):
    try:connection = providers.get(s.connection_id,u["id"],s.model)
    except ValueError as exc:raise HTTPException(400,str(exc)) from exc
    if connection is None and not model_manager.desired_loaded:
        raise HTTPException(400, "Choose a model to chat with.")
    if s.incognito and s.chat_id:
        raise HTTPException(400, "Incognito chats cannot reference saved chats")
    if s.chat_id and s.chat_id in live_replies:
        raise HTTPException(409, "A reply is still being written in this chat. Stop it first.")
    if s.incognito_history and not s.incognito:
        raise HTTPException(400, "Incognito history requires incognito mode")
    private_messages = [message.model_dump() for message in s.incognito_history] if s.incognito else []
    if s.incognito:
        if not private_messages or private_messages[0]["role"] != "user" or private_messages[-1]["role"] != "user":
            raise HTTPException(400, "An incognito request must end with a user message")
        if sum(len(m["content"]) for m in private_messages) > 100000 or sum(len(image) for m in private_messages for image in m["images"]) > 56000000:
            raise HTTPException(400, "This incognito conversation is too large. Start a new chat.")
    for image in s.images + [image for message in private_messages for image in message["images"]]:
        try:
            imagegen.read_upload(image)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    documents = _prepare_documents([d.model_dump() for d in s.documents])
    for message in private_messages:
        if message.get("documents"):
            message["documents"] = _prepare_documents(message["documents"])
    if s.incognito:
        c = {"id": None, "title": "Incognito"}
        messages = private_messages
    elif s.chat_id:
        c = _chat(s.chat_id, u)
        messages = c["messages"]
    else:
        if not s.content and not s.images and not documents:
            raise HTTPException(400, "Empty message")
        c = {"id": secrets.token_urlsafe(9), "title": "New conversation"}
        messages = []
        db.run("INSERT INTO chats(id,user_id,title,updated,messages) VALUES(?,?,?,?,?)",
               c["id"], u["id"], c["title"], time.time(), [])
    if not s.incognito:
        if s.regenerate:
            if messages and messages[-1]["role"] == "assistant":
                messages.pop()
        elif s.edit_index is not None:
            if not (0 <= s.edit_index < len(messages)) or messages[s.edit_index]["role"] != "user" or not s.content:
                raise HTTPException(400, "Bad edit")
            old_docs = messages[s.edit_index].get("documents")
            messages = messages[: s.edit_index] + [{"role": "user", "content": s.content or "", "images": s.images, "sent": time.time(),
                                                   **({"documents": old_docs} if old_docs else {})}]
        else:
            if not s.content and not s.images and not documents:
                raise HTTPException(400, "Empty message")
            messages.append({"role": "user", "content": s.content or "", "images": s.images, "sent": time.time(),
                             **({"documents": documents} if documents else {})})
    if not messages or messages[-1]["role"] != "user":
        raise HTTPException(400, "Nothing to answer")
    if not s.incognito:
        db.update("chats", c["id"], messages=messages, updated=time.time(), connection_id=s.connection_id, model_label=connection["model"] if connection else "Qwen4-35B-A3B")

    ctx = _chat_context(s, u, messages, connection)
    settings, images, use_mcp, tool_budget, history = ctx["settings"], ctx["images"], ctx["use_mcp"], ctx["tool_budget"], ctx["history"]

    queue: asyncio.Queue = asyncio.Queue()
    partial = {"content": "", "reasoning": "", "steps": []}
    live = LiveReply(u["id"], partial)

    async def on_event(kind, payload):
        if kind == "content":
            partial["content"] += payload
            await queue.put({"t": "content", "d": payload})
        elif kind == "content_set":
            partial["content"] = payload
            await queue.put({"t": "content_set", "v": payload})
        elif kind == "reasoning":
            partial["reasoning"] += payload
            await queue.put({"t": "reasoning", "d": payload})
        elif kind == "steps":
            partial["steps"] = payload["steps"]
            await queue.put({"t": "steps", "v": payload["steps"]})
        elif kind == "loading":
            await queue.put({"t": "loading", "model": payload})
        elif kind == "loaded":
            await queue.put({"t": "loaded"})
        elif kind == "model":
            partial["model"] = payload
            await queue.put({"t": "model", "v": payload})
        elif kind == "context":
            partial["context"] = payload
            await queue.put({"t": "context", "v": payload})
        elif kind == "plan":
            partial["plan"] = payload
            await queue.put({"t": "plan", "v": payload})

    async def ask(step):
        """Wait for the user's answer to an ask_user question (POST /api/chat/answer)."""
        fut = asyncio.get_running_loop().create_future()
        chat_questions[step["id"]] = (u["id"], fut)
        try:
            return await fut
        finally:
            chat_questions.pop(step["id"], None)

    async def approve(step, conn, tool):
        return await approvals.request(u["id"], step, conn, tool, title=c["title"], path=f"/#c/{c['id']}", notify=not live.subs)

    async def work():
        try:
            async with providers.model_lease(connection):
                final = await agent.run_agent(history, settings=settings, web=s.web, think=s.think, use_mcp=use_mcp,
                                              budget=tool_budget, on_event=on_event,
                                              user_id=None if s.incognito else u["id"], use_memory=not s.incognito and settings.get("memory", True),
                                              usage_kind="incognito" if s.incognito else "chat", reasoning_level=s.reasoning_level, connection=connection,
                                              shown_notices={st.get("text") for m in messages for st in (m.get("steps") or []) if st.get("type") == "notice"},
                                              affinity=f"chat:{c['id']}" if c["id"] else None, helpers=True, images=images, ask=ask, approve=approve,
                                              backup=None if s.incognito else providers.backup_connection(u["id"], connection))
            await queue.put({"t": "done", "message": final})
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            await queue.put({"t": "error", "error": str(e)})

    def save(msg):
        msg.setdefault("role", "assistant")
        if connection:
            msg.setdefault("model", connection["model"])
        if s.incognito:
            return
        db.update("chats", c["id"], messages=messages + [msg], updated=time.time())

    async def runner():
        """Runs the reply to the end even if nobody is watching, so a refresh or another device can rejoin it."""
        job = asyncio.create_task(work())
        live.job = job
        saved = False
        try:
            while True:
                try:
                    ev = await _next_event(queue)
                except ServerStopping:   # the partial reply is saved below, as when the user stops it
                    break
                if ev is None:
                    live.send(None)
                    continue
                if ev["t"] == "done":
                    if not any(st.get("type") == "image" and st.get("url") for st in ev["message"].get("steps") or []):
                        ev["message"]["content"] = ev["message"]["content"] or "*(no answer)*"
                    save(ev["message"]); saved = True
                elif ev["t"] == "error":
                    save({**partial, "content": partial["content"].strip(), "error": ev["error"]}); saved = True
                live.send(ev)
                if ev["t"] in ("done", "error"):
                    break
        except asyncio.CancelledError:
            pass
        finally:
            if not saved:     # stopped: keep the partial reply
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
                for st in partial["steps"]:
                    st.pop("pending", None)
                    if st.get("status") == "waiting":     # an unanswered question
                        st["status"] = "stopped"
                save({**partial, "content": partial["content"] or "*(stopped)*"})
                live.send({"t": "stopped"})
            titles.active.discard(active_key)
            if live_replies.get(c["id"]) is live:
                live_replies.pop(c["id"], None)
            live.send(END)

    active_key = c["id"] or secrets.token_urlsafe(9)
    titles.active.add(active_key)
    if c["id"]:
        live_replies[c["id"]] = live
    sub = live.subscribe(snapshot=False)
    live.runner = asyncio.create_task(runner())
    first = _sse({"t": "chat", "id": c["id"], "title": c["title"]}) if not s.incognito else _sse({"t": "incognito"})
    # Incognito replies can't be rejoined, so closing the page still stops them.
    return StreamingResponse(_follow(live, sub, first, stop_on_leave=s.incognito), media_type="text/event-stream",
                             headers={"X-Accel-Buffering": "no"})


END = object()


class LiveReply:
    """A chat reply being written, and the open pages following it."""
    def __init__(self, user_id, partial):
        self.user_id, self.partial, self.subs = user_id, partial, []
        self.job = self.runner = None

    def subscribe(self, snapshot=True):
        q: asyncio.Queue = asyncio.Queue()
        if snapshot:
            q.put_nowait({"t": "snapshot", "v": json.loads(json.dumps(self.partial, default=str))})
        self.subs.append(q)
        return q

    def send(self, ev):
        for q in list(self.subs):
            q.put_nowait(ev)


# chat id -> the reply being written in it
live_replies: dict[str, LiveReply] = {}


async def _follow(live: LiveReply, q: asyncio.Queue, first: str | None, stop_on_leave=False):
    try:
        if first:
            yield first
        while True:
            try:
                ev = await _next_event(q)
            except ServerStopping:
                break
            if ev is END:
                break
            yield ": keep-alive\n\n" if ev is None else _sse(ev)
    finally:
        if q in live.subs:
            live.subs.remove(q)
        if stop_on_leave and live.runner and not live.runner.done():
            live.runner.cancel()
            await asyncio.gather(live.runner, return_exceptions=True)


@app.get("/api/chats/{cid}/live")
async def follow_chat(cid: str, u=Depends(current_user)):
    _chat(cid, u)
    live = live_replies.get(cid)
    if not live or live.user_id != u["id"]:
        raise HTTPException(404, "No reply is being written")
    return StreamingResponse(_follow(live, live.subscribe(), None), media_type="text/event-stream",
                             headers={"X-Accel-Buffering": "no"})


@app.post("/api/chats/{cid}/stop")
async def stop_chat(cid: str, u=Depends(current_user)):
    _chat(cid, u)
    live = live_replies.get(cid)
    if live and live.user_id == u["id"] and live.runner:
        live.runner.cancel()
        await asyncio.gather(live.runner, return_exceptions=True)
    return {"ok": True}


# ask_user questions waiting in open chat streams: step id -> (user id, future for the answer)
chat_questions: dict[str, tuple[int, asyncio.Future]] = {}


class ChatAnswer(BaseModel):
    step: str = Field(min_length=1, max_length=200)
    answer: str = Field(min_length=1, max_length=4000)


# ---- cache warm-up: while the user types, the model server reads the conversation so far (agent.warm_cache)
class Warm(BaseModel):
    connection_id: int | None = Field(default=None, gt=0)
    model: str | None = Field(default=None, max_length=200)
    web: bool = True
    think: bool = False
    reasoning_level: Literal["off", "low", "high", "xhigh"] | None = None
    mcp: bool = True


WARM_AGAIN_SECONDS = 300
_warmed: dict[str, tuple[float, str]] = {}        # conversation -> (when, what was warmed)
_warming: set[str] = set()


def _warm_skip(connection, key: str, version: str) -> str | None:
    """Why not to warm this now, or None. Only models on this machine or the local network: a cloud API would
    charge for it, and a buddy's GPU isn't ours to keep busy."""
    if connection is None:
        if model_manager.state != "ready":
            return "model not loaded"
    elif connection.get("kind") == "anthropic" or not providers._metered(connection):
        return "not a local model"
    if key in _warming:
        return "already warming"
    when, what = _warmed.get(key, (0, ""))
    if what == version and time.time() - when < WARM_AGAIN_SECONDS:
        return "warmed recently"
    return None


async def _run_warm(key: str, version: str, job) -> dict:
    _warming.add(key)
    try:
        result = await job
        if result.get("warmed"):
            _warmed[key] = (time.time(), version)
            for old in [k for k, (t, _) in _warmed.items() if time.time() - t > 3600]:
                _warmed.pop(old, None)
        return result
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        return {"warmed": False, "reason": str(exc)[:200] or type(exc).__name__}
    finally:
        _warming.discard(key)


@app.post("/api/chats/{cid}/warm")
async def warm_chat(cid: str, w: Warm, u=Depends(current_user)):
    c = _chat(cid, u)
    try:
        connection = providers.get(w.connection_id, u["id"], w.model)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    messages = c["messages"]
    if not messages or messages[-1]["role"] != "assistant" or cid in titles.active:
        return {"warmed": False, "reason": "nothing to warm"}
    key = f"chat:{cid}"
    version = hashlib.sha256(json.dumps([len(messages), str(messages[-1].get("content"))[-500:], w.model_dump()],
                                        sort_keys=True).encode()).hexdigest()
    reason = _warm_skip(connection, key, version)
    if reason:
        return {"warmed": False, "reason": reason}
    s = Send(connection_id=w.connection_id, model=w.model, chat_id=cid, web=w.web, think=w.think,
             reasoning_level=w.reasoning_level, mcp=w.mcp)
    ctx = _chat_context(s, u, messages, connection)

    async def no_questions(step):     # the warm-up never gets as far as asking anything
        return ""

    async def job():
        async with providers.model_lease(connection):
            return await agent.run_agent(ctx["history"], settings=ctx["settings"], web=w.web, think=w.think, use_mcp=ctx["use_mcp"],
                                         budget=ctx["tool_budget"], user_id=u["id"], use_memory=ctx["settings"].get("memory", True),
                                         usage_kind="chat", reasoning_level=w.reasoning_level, connection=connection,
                                         affinity=key, helpers=True, images=ctx["images"], ask=no_questions, warm=True)
    return await _run_warm(key, version, job())


@app.post("/api/code/sessions/{sid}/warm")
async def warm_code_session(sid: str, w: Warm, u=Depends(current_user)):
    s = _code_session(sid, u)
    options = {k: v for k, v in {"connection_id": w.connection_id, "model": w.model, "web": w.web,
                                 "reasoning_level": w.reasoning_level}.items() if v is not None}
    try:
        connection = providers.get(options.get("connection_id", s["options"].get("connection_id")), u["id"],
                                   options.get("model", s["options"].get("model")))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    key = f"code:{sid}"
    version = hashlib.sha256(json.dumps([len(s["history"]), s["mode"], options], sort_keys=True, default=str).encode()).hexdigest()
    reason = _warm_skip(connection, key, version)
    if reason:
        return {"warmed": False, "reason": reason}
    return await _run_warm(key, version, coder.warm(s, options))


@app.post("/api/chat/answer")
async def answer_chat_question(d: ChatAnswer, u=Depends(current_user)):
    owner, fut = chat_questions.get(d.step, (None, None))
    if owner != u["id"] or fut.done():
        raise HTTPException(409, "That question was already answered, or the reply stopped")
    fut.set_result(d.answer.strip())
    return {"ok": True}


@app.post("/api/incognito/chat")
async def incognito_chat(s: Send, u=Depends(current_user)):
    if not s.incognito:
        raise HTTPException(400, "Incognito mode is required")
    return await chat(s, u)


class ApprovalDecision(BaseModel):
    approve: bool
    always: bool = False
    note: str = Field(default="", max_length=2000)


@app.post("/api/approvals/{aid}/decide")
async def decide_approval(aid: str, d: ApprovalDecision, u=Depends(current_user)):
    entry = approvals.find(u["id"], aid)
    if not entry:
        raise HTTPException(409, "That action is no longer waiting for approval")
    if d.approve and d.always:
        if not u["is_admin"]:
            raise HTTPException(403, "Only admins can always allow a tool")
        mcp.set_permission(entry.server_id, entry.tool, "allow")
        audit.log(u["id"], "App tool always allowed", f"{entry.server}: {entry.tool}")
    approvals.settle(entry, d.approve, d.note)
    return {"ok": True}


@app.post("/api/approvals/{aid}/answer")
async def answer_approval(aid: str, token: str, approve: bool):
    entry = approvals.find_with_token(aid, token)
    if not entry:
        raise HTTPException(404, "That action is no longer waiting for approval")
    approvals.settle(entry, approve)
    return {"ok": True}


# ======================================================================= tasks
class NewTask(BaseModel):
    connection_id: int | None = Field(default=None, gt=0)
    model: str | None = Field(default=None, max_length=200)
    prompt: str = Field(min_length=1, max_length=20000)
    title: str | None = None
    web: bool = True
    think: bool = False
    reasoning_level: Literal["off", "low", "high", "xhigh"] | None = None
    mcp: bool = True
    kind: str | None = None      # None = one-off run; set = a recurring task (a schedule)
    spec: dict = {}              # schedule spec, required when kind is set
    enabled: bool = True
    remember: bool = False
    notify: Literal["always", "changes", "never"] = "always"


def _task_options(t: NewTask, connection) -> dict:
    opts = {"web": t.web, "think": t.think, "reasoning_level": t.reasoning_level, "mcp": t.mcp,
            "connection_id": t.connection_id, "model": connection["model"] if connection else None}
    return {**opts, "remember": t.remember, "notify": t.notify} if t.kind else opts


def _task(tid: int, u):
    t = db.one("SELECT * FROM tasks WHERE id=? AND user_id=?", tid, u["id"])
    if not t:
        raise HTTPException(404, "Task not found")
    return t


@app.get("/api/tasks")
def list_tasks(u=Depends(current_user)):
    rows = db.all("SELECT * FROM tasks WHERE user_id=? AND kind IS NOT NULL ORDER BY id DESC", u["id"])
    rows += db.all("SELECT * FROM tasks WHERE user_id=? AND kind IS NULL ORDER BY id DESC LIMIT 300", u["id"])
    waiting = {a["path"] for a in approvals.list_for(u["id"])}
    for r in rows:
        r["waiting"] = f"/#task/{r['id']}" in waiting
        if r["id"] in tasks.live:
            r["progress"] = len(tasks.live[r["id"]]["steps"])
    return rows


@app.post("/api/tasks")
def new_task(t: NewTask, u=Depends(current_user)):
    try:connection = providers.get(t.connection_id,u["id"],t.model)
    except ValueError as exc:raise HTTPException(400,str(exc)) from exc
    opts = _task_options(t, connection)
    if t.kind:
        tz = clock.zone(tasks.user_settings(u["id"]))
        try:tasks.validate_schedule(t.kind, t.spec, tz)
        except (ValueError, KeyError, TypeError) as e:raise HTTPException(400, f"Invalid schedule: {e}")
        nxt = tasks.next_run(t.kind, t.spec, tz=tz) if t.enabled else None
        tid = tasks.create_scheduled(u["id"], (t.title or t.prompt).strip()[:80], t.prompt, opts, t.kind, t.spec, t.enabled, nxt)
    else:
        if connection is None and not model_manager.desired_loaded:
            raise HTTPException(400, "Choose a model before starting a background task.")
        tid = tasks.create_task(u["id"], t.prompt, t.title, opts)
    return {"id": tid}


@app.get("/api/tasks/{tid}")
def get_task(tid: int, u=Depends(current_user)):
    t = _task(tid, u)
    if tid in tasks.live:
        lv = tasks.live[tid]
        t.update(result=lv["content"], reasoning=lv["reasoning"], steps=lv["steps"])
    return t


@app.post("/api/tasks/{tid}/seen")
def task_seen(tid: int, u=Depends(current_user)):
    _task(tid, u)
    db.update("tasks", tid, seen=1)
    return {"ok": True}


@app.post("/api/tasks/{tid}/cancel")
def task_cancel(tid: int, u=Depends(current_user)):
    _task(tid, u)
    tasks.cancel_task(tid)
    return {"ok": True}


@app.post("/api/tasks/{tid}/rerun")
def task_rerun(tid: int, u=Depends(current_user)):
    t = _task(tid, u)
    return {"id": tasks.create_task(u["id"], t["prompt"], t["title"], t["options"])}


@app.delete("/api/tasks/{tid}")
def task_delete(tid: int, u=Depends(current_user)):
    _task(tid, u)
    tasks.cancel_task(tid)
    db.run("DELETE FROM tasks WHERE id=?", tid)
    return {"ok": True}


@app.post("/api/tasks/{tid}/to-chat")
def task_to_chat(tid: int, u=Depends(current_user)):
    t = _task(tid, u)
    cid = secrets.token_urlsafe(9)
    msgs = [{"role": "user", "content": t["prompt"]},
            {"role": "assistant", "content": t["result"] or "", "steps": t["steps"], "reasoning": t["reasoning"] or ""}]
    db.run("INSERT INTO chats(id,user_id,title,updated,messages) VALUES(?,?,?,?,?)",
           cid, u["id"], t["title"][:60], time.time(), msgs)
    return {"id": cid}


# ======================================================================= recurring tasks (schedules live here now)
@app.put("/api/tasks/{tid}")
def task_edit(tid: int, t: NewTask, u=Depends(current_user)):
    row = _task(tid, u)
    if not row["kind"]:
        raise HTTPException(400, "Only recurring tasks can be edited.")
    if not t.kind:
        raise HTTPException(400, "A recurring task needs a schedule.")
    # Pausing or renaming a task still works after its connection was removed; runs then use the default model.
    removed = (t.connection_id is not None and t.connection_id == row["options"].get("connection_id")
               and not providers.find(t.connection_id, u["id"]))
    try:connection = {"model": t.model} if removed else providers.get(t.connection_id,u["id"],t.model)
    except ValueError as exc:raise HTTPException(400,str(exc)) from exc
    tz = clock.zone(tasks.user_settings(u["id"]))
    try:tasks.validate_schedule(t.kind, t.spec, tz)
    except (ValueError, KeyError, TypeError) as e:raise HTTPException(400, f"Invalid schedule: {e}")
    opts = _task_options(t, connection)
    nxt = tasks.next_run(t.kind, t.spec, tz=tz) if t.enabled else None
    db.update("tasks", tid, title=(t.title or t.prompt).strip()[:80], prompt=t.prompt, options=opts,
              kind=t.kind, spec=t.spec, enabled=int(t.enabled), next_run=nxt)
    return {"ok": True}


@app.post("/api/tasks/{tid}/run")
def task_run_now(tid: int, u=Depends(current_user)):
    row = _task(tid, u)
    if not row["kind"]:
        raise HTTPException(400, "Only recurring tasks can be run on demand.")
    run_id = tasks.create_task(u["id"], row["prompt"], row["title"], row["options"], parent_id=tid)
    db.update("tasks", tid, last_run=time.time())
    return {"id": run_id}


# ======================================================================= MCP connectors
class McpIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    transport: str
    command: str | None = None       # full command line for stdio, e.g. "npx -y @modelcontextprotocol/server-memory"
    env: dict[str, str] = {}
    url: str | None = None
    headers: dict[str, str] = {}
    enabled: bool = True


def _mcp_fields(m: McpIn):
    if m.transport not in ("stdio", "http", "sse"):
        raise HTTPException(400, "Transport must be stdio, http or sse")
    if m.transport == "stdio":
        parts = shlex.split(m.command or "", posix=os.name != "nt")
        parts = [p.strip('"') for p in parts]
        if not parts:
            raise HTTPException(400, "Enter the command to launch the server")
        return dict(name=m.name.strip(), transport="stdio", command=parts[0], args=parts[1:], env=m.env,
                    url=None, headers={}, enabled=int(m.enabled))
    if not (m.url or "").startswith(("http://", "https://")):
        raise HTTPException(400, "Enter the server URL (http:// or https://)")
    return dict(name=m.name.strip(), transport=m.transport, command=None, args=[], env={}, url=m.url,
                headers=m.headers, enabled=int(m.enabled))


def _mcp_out(row, admin: bool):
    out = {k: row[k] for k in ("id", "name", "transport", "enabled")}
    out.update(mcp.info(row["id"]))
    if admin:
        out.update(command=" ".join([row["command"] or ""] + [shlex.quote(a) if " " in a else a for a in row["args"]]).strip(),
                   env=row["env"], url=row["url"], headers=row["headers"])
    return out


@app.get("/api/mcp")
def list_mcp(u=Depends(current_user)):
    return [_mcp_out(r, bool(u["is_admin"])) for r in db.all("SELECT * FROM mcp_servers ORDER BY id")]


@app.post("/api/mcp")
async def add_mcp(m: McpIn, _=Depends(admin_user)):
    f = _mcp_fields(m)
    if db.one("SELECT 1 FROM mcp_servers WHERE name=?", f["name"]):
        raise HTTPException(400, "A connector with that name already exists")
    sid = db.run("INSERT INTO mcp_servers(name,transport,command,args,env,url,headers,enabled,created) "
                 "VALUES(?,?,?,?,?,?,?,?,?)", f["name"], f["transport"], f["command"], f["args"], f["env"],
                 f["url"], f["headers"], f["enabled"], time.time())
    await mcp.reload(sid)
    return _mcp_out(db.one("SELECT * FROM mcp_servers WHERE id=?", sid), True)


@app.put("/api/mcp/{sid}")
async def edit_mcp(sid: int, m: McpIn, _=Depends(admin_user)):
    if not db.one("SELECT 1 FROM mcp_servers WHERE id=?", sid):
        raise HTTPException(404, "Not found")
    db.update("mcp_servers", sid, **_mcp_fields(m))
    await mcp.reload(sid)
    return _mcp_out(db.one("SELECT * FROM mcp_servers WHERE id=?", sid), True)


class McpPermission(BaseModel):
    tool: str = Field(min_length=1, max_length=200)
    mode: Literal["auto", "allow", "ask", "block"]


@app.put("/api/mcp/{sid}/permissions")
async def set_mcp_permission(sid: int, p: McpPermission, u=Depends(admin_user)):
    row = db.one("SELECT * FROM mcp_servers WHERE id=?", sid)
    if not row:
        raise HTTPException(404, "Not found")
    mcp.set_permission(sid, p.tool, p.mode)
    audit.log(u["id"], "App tool permission changed", f"{row['name']}: {p.tool} → {p.mode}")
    return {"ok": True}


@app.post("/api/mcp/{sid}/restart")
async def restart_mcp(sid: int, _=Depends(admin_user)):
    await mcp.reload(sid)
    return _mcp_out(db.one("SELECT * FROM mcp_servers WHERE id=?", sid), True)


@app.delete("/api/mcp/{sid}")
async def delete_mcp(sid: int, _=Depends(admin_user)):
    await mcp.remove(sid)
    db.run("DELETE FROM mcp_servers WHERE id=?", sid)
    return {"ok": True}


@app.post("/api/mcp/import")
async def import_mcp(data: dict, _=Depends(admin_user)):
    """Import the common `{"mcpServers": {...}}` JSON format."""
    servers = data.get("mcpServers", data)
    if not isinstance(servers, dict) or not servers:
        raise HTTPException(400, 'Paste JSON like {"mcpServers": {"name": {"command": "...", "args": [...]}}}')
    added, skipped = [], []
    for name, cfg in servers.items():
        if not isinstance(cfg, dict) or db.one("SELECT 1 FROM mcp_servers WHERE name=?", name):
            skipped.append(name)
            continue
        if cfg.get("url"):
            transport = "sse" if cfg.get("type") == "sse" or cfg["url"].rstrip("/").endswith("/sse") else "http"
            sid = db.run("INSERT INTO mcp_servers(name,transport,url,headers,enabled,created) VALUES(?,?,?,?,1,?)",
                         name, transport, cfg["url"], cfg.get("headers") or {}, time.time())
        elif cfg.get("command"):
            sid = db.run("INSERT INTO mcp_servers(name,transport,command,args,env,enabled,created) "
                         "VALUES(?,'stdio',?,?,?,1,?)", name, cfg["command"], cfg.get("args") or [],
                         cfg.get("env") or {}, time.time())
        else:
            skipped.append(name)
            continue
        added.append(name)
        await mcp.reload(sid)
    return {"added": added, "skipped": skipped}


# ======================================================================= coding agents: devices
AGENT_DIR = db.ROOT / "agent"


@app.get("/api/devices")
def list_devices(u=Depends(current_user)):
    return devices.list_for(u["id"])


@app.post("/api/devices/pair")
def create_pairing(u=Depends(current_user)):
    return devices.create_pairing(u["id"])


class DevicePatch(BaseModel):
    name: str = Field(min_length=1, max_length=60)


@app.patch("/api/devices/{did}")
def rename_device(did: int, p: DevicePatch, u=Depends(current_user)):
    devices.get_for(u["id"], did)
    if not p.name.strip():
        raise HTTPException(400, "Name cannot be blank")
    db.update("devices", did, name=p.name.strip())
    return {"ok": True}


@app.delete("/api/devices/{did}")
async def delete_device(did: int, u=Depends(current_user)):
    device = devices.get_for(u["id"], did)
    for sid in [s["id"] for s in coder.list_for(u["id"], did)]:
        coder.stop(sid)
    devices.remove(did)
    audit.log(u["id"], "Device removed", device["name"] if device else str(did))
    return {"ok": True}


@app.get("/api/devices/{did}/browse")
async def browse_device(did: int, path: str = "", u=Depends(current_user)):
    devices.get_for(u["id"], did)
    try:
        res = await devices.call(did, "_browse", {"path": path[:4000]}, timeout=20, wait_online=0)
    except (devices.DeviceOffline, TimeoutError) as exc:
        raise HTTPException(409, str(exc)) from exc
    if not res["ok"]:
        raise HTTPException(400, res["output"].removeprefix("Error: "))
    return res["display"]["browse"]


# ---- endpoints the agent calls (bearer token, not cookies)
class PairIn(BaseModel):
    code: str = Field(min_length=4, max_length=40)
    name: str = Field(default="", max_length=60)
    info: dict = Field(default_factory=dict)


@app.post("/api/agent/pair")
def agent_pair(p: PairIn, request: Request):
    ip = request.client.host if request.client else "?"
    auth.check_rate(ip)
    try:
        result = devices.pair(p.code, p.name, p.info)
        dev = db.one("SELECT user_id, name FROM devices WHERE id=?", result["device_id"])
        if dev:
            audit.log(dev["user_id"], "Device paired", dev["name"])
        return result
    except ValueError as exc:
        auth.record_fail(ip)
        raise HTTPException(401, str(exc)) from exc


@app.post("/api/agent/hello")
def agent_hello(request: Request):
    d = devices.from_request(request)
    return {"ok": True, "name": d["name"]}


@app.post("/api/agent/poll")
async def agent_poll(data: dict, request: Request):
    d = devices.from_request(request)
    running = [str(x) for x in data.get("running") or []][:500]
    return {"commands": await devices.poll(d, running, data.get("info"))}


@app.post("/api/agent/result")
async def agent_result(data: dict, request: Request):
    return {"ok": devices.deliver_result(devices.from_request(request), data)}


@app.post("/api/agent/progress")
async def agent_progress(data: dict, request: Request):
    devices.deliver_progress(devices.from_request(request), data)
    return {"ok": True}


@app.get("/agent/{name}")
def agent_files(name: str):
    """The agent script and installers, so a device can fetch them from this server."""
    files = {"encore_agent.py": "text/x-python", "install.sh": "text/x-shellscript", "install.ps1": "text/plain",
             "Dockerfile": "text/plain", "README.md": "text/markdown"}
    if name not in files or not (AGENT_DIR / name).is_file():
        raise HTTPException(404, "Not found")
    return FileResponse(AGENT_DIR / name, media_type=files[name] + "; charset=utf-8")


# ======================================================================= GPU sharing with buddies
def _share_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except share.ShareError as exc:
        raise HTTPException(exc.status, exc.message) from exc


class ShareAway(BaseModel):
    start: str = Field(max_length=5)
    end: str = Field(max_length=5)
    days: list[int] = Field(default_factory=list, max_length=7)


class ShareSettingsIn(BaseModel):
    enabled: bool | None = None
    name: str | None = Field(default=None, max_length=40)
    connections: list[int] | None = Field(default=None, max_length=200)
    away: list[ShareAway] | None = Field(default=None, max_length=share.MAX_WINDOWS)
    any_time: bool | None = None
    auto_seconds: int | None = Field(default=None, ge=0, le=share.MAX_WAIT)
    outside_seconds: int | None = Field(default=None, ge=0, le=share.MAX_WAIT)
    url: str | None = Field(default=None, max_length=300)
    watch_device: int | None = Field(default=None, ge=0)          # 0 = don't watch a computer
    idle_minutes: int | None = Field(default=None, ge=0, le=share.MAX_IDLE_MINUTES)
    busy_percent: int | None = Field(default=None, ge=0, le=100)


class ShareInviteIn(BaseModel):
    invite: str = Field(min_length=10, max_length=4000)


class ShareAskIn(BaseModel):
    hours: float = Field(default=share.DEFAULT_HOURS, gt=0, le=share.MAX_HOURS)


class ShareDecisionIn(BaseModel):
    approve: bool


@app.get("/api/share")
async def share_overview(u=Depends(current_user)):
    return await share.overview(u["id"])


@app.put("/api/share/settings")
async def share_settings(data: ShareSettingsIn, u=Depends(current_user)):
    changes = data.model_dump(exclude_none=True, exclude={"any_time", "away"})
    if data.any_time:
        changes["away"] = None
    elif data.away is not None:
        changes["away"] = [w.model_dump() for w in data.away]
    _share_call(share.save, u["id"], changes)
    return await share.overview(u["id"])


@app.post("/api/share/invites")
async def share_invite(u=Depends(current_user)):
    return _share_call(share.make_invite, u["id"], await share.address(u["id"]))


@app.post("/api/share/pair")
async def share_pair(data: ShareInviteIn, u=Depends(current_user)):
    try:
        row = await share.pair(u["id"], data.invite, await share.address(u["id"]))
    except share.ShareError as exc:
        raise HTTPException(exc.status, exc.message) from exc
    return {"connection": providers.public(row, u["id"]), "overview": await share.overview(u["id"])}


@app.delete("/api/share/buddies/{peer}")
async def share_remove(peer: str, u=Depends(current_user)):
    buddy = db.one("SELECT name FROM share_buddies WHERE user_id=? AND peer=?", u["id"], peer)
    await share.remove(u["id"], peer)
    audit.log(u["id"], "Buddy removed", buddy["name"] if buddy else peer)
    return await share.overview(u["id"])


@app.get("/api/share/buddies/{peer}/status")
async def share_buddy_status(peer: str, u=Depends(current_user)):
    try:
        return await share.remote(u["id"], peer, "GET", "/share/v1/status")
    except share.ShareError as exc:
        raise HTTPException(exc.status, exc.message) from exc


@app.post("/api/share/buddies/{peer}/request")
async def share_ask(peer: str, data: ShareAskIn, u=Depends(current_user)):
    try:
        return await share.remote(u["id"], peer, "POST", "/share/v1/requests", {"hours": data.hours})
    except share.ShareError as exc:
        raise HTTPException(exc.status, exc.message) from exc


@app.get("/api/share/requests")
def share_pending(u=Depends(current_user)):
    return share.pending_requests(u["id"])


@app.post("/api/share/requests/{rid}/decide")
def share_decide(rid: int, data: ShareDecisionIn, u=Depends(current_user)):
    return _share_call(share.decide, u["id"], rid, data.approve)


@app.post("/api/share/requests/{rid}/answer")
def share_answer(rid: int, token: str, approve: bool):
    """Approve/Deny buttons on a push notification: the one-time token in the link stands in for a login."""
    req = _share_call(share.decide_with_token, rid, token, approve)
    return {"ok": True, "status": req["status"]}


@app.post("/api/share/leases/{rid}/end")
def share_end(rid: int, u=Depends(current_user)):
    share.end_lease(u["id"], rid)
    return {"ok": True}


# ======================================================================= coding agents: sessions
# Endpoints that start, stop or steer a turn are async: they touch asyncio objects owned by the event loop.
class CodeOptions(BaseModel):
    connection_id: int | None = Field(default=None, gt=0)
    model: str | None = Field(default=None, max_length=200)
    reasoning_level: Literal["off", "low", "high", "xhigh"] | None = None
    web: bool = False
    mcp: bool = False


class NewCodeSession(CodeOptions):
    device_id: int
    cwd: str = Field(default="", max_length=4000)
    prompt: str = Field(default="", max_length=50000)
    images: list[str] = Field(default_factory=list, max_length=4)
    mode: Literal["read_only", "ask", "edits", "auto"] = "edits"


class CodeMessage(CodeOptions):
    prompt: str = Field(default="", max_length=50000)
    images: list[str] = Field(default_factory=list, max_length=4)


class CodePatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    mode: Literal["read_only", "ask", "edits", "auto"] | None = None


class CodeDecision(BaseModel):
    step: str = Field(max_length=200)
    approve: bool
    always: bool = False
    note: str = Field(default="", max_length=2000)


def _code_options(o: CodeOptions, user_id: int) -> dict:
    try:
        connection = providers.get(o.connection_id, user_id, o.model)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if connection is None and not model_manager.desired_loaded:
        raise HTTPException(400, "Choose a model for the coding agent.")
    return {"connection_id": o.connection_id, "model": connection["model"] if connection else None,
            "reasoning_level": o.reasoning_level, "web": o.web, "mcp": o.mcp}


@contextmanager
def _code_message(data, user_id: int):
    prompt = data.prompt.strip() or ("Look at the attached image." if data.images else "")
    if not prompt:
        raise HTTPException(400, "Write a message first")
    try:
        names = imagegen.save_uploads(user_id, data.images)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        yield prompt, names
    except Exception:
        imagegen.remove(user_id, names)
        raise


def _code_session(sid: str, u):
    s = coder.load(sid, u["id"])
    if not s:
        raise HTTPException(404, "Session not found")
    return s


@app.get("/api/code/sessions")
def list_code_sessions(device_id: int | None = None, u=Depends(current_user)):
    return coder.list_for(u["id"], device_id)


@app.post("/api/code/sessions")
async def new_code_session(data: NewCodeSession, u=Depends(current_user)):
    device = devices.get_for(u["id"], data.device_id)
    options = _code_options(data, u["id"])
    cwd = data.cwd.strip() or ((device["info"] or {}).get("roots") or [""])[0]
    if not cwd:
        raise HTTPException(400, "Choose a working folder")
    if devices.online(device["id"]):
        try:
            res = await devices.call(device["id"], "_browse", {"path": cwd}, timeout=20, wait_online=0)
        except (devices.DeviceOffline, TimeoutError) as exc:
            raise HTTPException(409, str(exc)) from exc
        if not res["ok"]:
            raise HTTPException(400, res["output"].removeprefix("Error: "))
        cwd = res["display"]["browse"]["path"]
    with _code_message(data, u["id"]) as (prompt, images):
        s = coder.create(u["id"], device["id"], cwd, data.mode, options)
        coder.start_turn(s, prompt, images=images)
    return {"id": s["id"]}


@app.get("/api/code/sessions/{sid}")
def get_code_session(sid: str, u=Depends(current_user)):
    return coder.public(_code_session(sid, u))


@app.get("/api/code/sessions/{sid}/preview")
async def preview_code_file(sid: str, path: str, u=Depends(current_user)):
    s = _code_session(sid, u)
    if not s["device_id"]:
        raise HTTPException(400, "This session's device was removed")
    try:
        return previews.remember(sid, await previews.build(s["device_id"], s["cwd"], path[:4000]))
    except (devices.DeviceOffline, TimeoutError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/code/sessions/{sid}/preview/{version}")
def saved_code_preview(sid: str, version: int, u=Depends(current_user)):
    _code_session(sid, u)
    page = previews.saved(sid, version)
    if not page:
        raise HTTPException(404, "That version is no longer saved")
    return page


@app.post("/api/code/sessions/{sid}/messages")
async def code_message(sid: str, data: CodeMessage, u=Depends(current_user)):
    s = _code_session(sid, u)
    try:
        with _code_message(data, u["id"]) as (prompt, images):
            if not coder.steer(s, prompt, images):
                coder.start_turn(s, prompt, _code_options(data, u["id"]), images)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True}


@app.patch("/api/code/sessions/{sid}")
async def patch_code_session(sid: str, p: CodePatch, u=Depends(current_user)):
    s = _code_session(sid, u)
    if p.mode:
        coder.set_mode(s, p.mode)
    if p.title and p.title.strip():
        s["title"] = p.title.strip()
        db.update("code_sessions", sid, title=s["title"])
    return {"ok": True}


@app.post("/api/code/sessions/{sid}/stop")
async def stop_code_session(sid: str, u=Depends(current_user)):
    _code_session(sid, u)
    coder.stop(sid)
    return {"ok": True}


@app.post("/api/code/sessions/{sid}/decide")
async def decide_code_step(sid: str, d: CodeDecision, u=Depends(current_user)):
    _code_session(sid, u)
    if not coder.decide(sid, d.step, d.approve, d.always, d.note, admin=bool(u["is_admin"])):
        raise HTTPException(409, "That step is no longer waiting for approval")
    return {"ok": True}


class CodeAnswer(BaseModel):
    step: str = Field(min_length=1, max_length=200)
    answer: str = Field(min_length=1, max_length=4000)


@app.post("/api/code/sessions/{sid}/answer")
async def answer_code_question(sid: str, d: CodeAnswer, u=Depends(current_user)):
    _code_session(sid, u)
    if not coder.answer(sid, d.step, d.answer):
        raise HTTPException(409, "That question was already answered, or the agent stopped")
    return {"ok": True}


@app.delete("/api/code/sessions/{sid}")
async def delete_code_session(sid: str, u=Depends(current_user)):
    s = _code_session(sid, u)
    coder.stop(sid)
    imagegen.remove(u["id"], coder.image_names(s))
    db.run("DELETE FROM code_sessions WHERE id=? AND user_id=?", sid, u["id"])
    return {"ok": True}


@app.get("/api/code/sessions/{sid}/events")
async def code_events(sid: str, request: Request, u=Depends(current_user)):
    q, snapshot = coder.subscribe(sid, u["id"])
    if q is None:
        raise HTTPException(404, "Session not found")

    async def stream():
        try:
            yield _sse({"t": "snapshot", "session": snapshot})
            while True:
                try:
                    event = await _next_event(q)
                except ServerStopping:
                    break
                if event is None:
                    if await request.is_disconnected():
                        break
                    yield ": ping\n\n"
                    continue
                yield event
        finally:
            coder.unsubscribe(sid, q)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})


# ======================================================================= browser
class BrowserInput(BaseModel):
    kind: Literal["move", "down", "up", "wheel", "key", "text", "open", "new_tab", "back", "forward", "reload",
                  "switch_tab", "close_tab"]
    x: float | None = None
    y: float | None = None
    dx: float | None = None
    dy: float | None = None
    button: str | None = Field(default=None, max_length=10)
    count: int | None = Field(default=None, ge=1, le=3)
    key: str | None = Field(default=None, max_length=60)
    text: str | None = Field(default=None, max_length=5000)
    url: str | None = Field(default=None, max_length=4000)
    tab: int | None = Field(default=None, ge=1, le=100)


@app.get("/api/browser")
async def browser_state(u=Depends(current_user)):
    return await browser.public_state(u["id"])


@app.post("/api/browser/input")
async def browser_input(data: BrowserInput, u=Depends(current_user)):
    try:
        await browser.user_input(u["id"], data.model_dump())
    except browser.BrowserError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception as exc:  # noqa: BLE001   (Playwright: the page navigated away mid-click and the like)
        raise HTTPException(409, (str(exc).splitlines() or ["The browser couldn't do that"])[0][:300]) from None
    return {"ok": True}


@app.post("/api/browser/close")
async def browser_close(u=Depends(current_user)):
    await browser.close(u["id"])
    return {"ok": True}


@app.get("/api/browser/stream")
async def browser_stream(request: Request, u=Depends(current_user)):
    q = await browser.watch(u["id"])

    async def stream():
        try:
            while True:
                try:
                    event = await _next_event(q)
                except ServerStopping:
                    break
                if event is None:
                    if await request.is_disconnected():
                        break
                    yield ": ping\n\n"
                    continue
                yield event
        finally:
            await browser.unwatch(u["id"], q)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})


# ======================================================================= static UI
@app.get("/")
def index():
    return FileResponse(WEB_DIR / "index.html")


app.mount("/", StaticFiles(directory=WEB_DIR), name="web")


def main():
    import uvicorn
    # QWEN_* are the older names, still honored.
    host = os.environ.get("ENCORE_HOST") or os.environ.get("QWEN_HOST", "127.0.0.1")
    port = int(os.environ.get("ENCORE_PORT") or os.environ.get("QWEN_PORT", "8080"))
    print(f"encore running at http://localhost:{port}" + (f"  (also on your network via {host})" if host != "127.0.0.1" else ""), flush=True)
    share_port = os.environ.get("ENCORE_SHARE_PORT")

    class Server(uvicorn.Server):
        """Ends the dashboard's live streams as soon as it's told to stop (see `stopping`)."""
        async def serve(self, sockets=None):
            self.loop = asyncio.get_running_loop()
            await super().serve(sockets)

        def handle_exit(self, sig, frame):
            super().handle_exit(sig, frame)
            self.loop.call_soon_threadsafe(stopping.set)     # this runs in a signal handler

    # Whatever is still running this long after the stop signal (a buddy's long reply, say) is cut off.
    grace = {"timeout_graceful_shutdown": 5}
    if not share_port:
        Server(uvicorn.Config(app, host=host, port=port, log_level="warning", **grace)).run()
        return
    # GPU sharing: buddies reach only this second server, which serves the OpenAI chat API and nothing else.
    share_host = os.environ.get("ENCORE_SHARE_HOST") or host
    print(f"GPU sharing gateway on {share_host}:{share_port}", flush=True)
    servers = [Server(uvicorn.Config(app, host=host, port=port, log_level="warning", **grace)),
               Server(uvicorn.Config(share.gateway, host=share_host, port=int(share_port), log_level="warning",
                                     access_log=False, lifespan="off", **grace))]

    async def serve():
        # Each server takes the stop signal in turn, so when one stops, stop the other too.
        running = [asyncio.create_task(server.serve()) for server in servers]
        _, rest = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
        for server in servers:
            server.should_exit = True
        await asyncio.gather(*rest, return_exceptions=True)
    asyncio.run(serve())
