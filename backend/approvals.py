import asyncio
import hashlib
import hmac
import json
import logging
import secrets
from dataclasses import dataclass

from . import audit, db, notifications

TASK_WAIT_SECONDS = 10 * 60


@dataclass
class Pending:
    id: str
    user_id: int
    server: str
    server_id: int | None
    tool: str
    title: str
    path: str
    token_hash: str
    future: asyncio.Future


waiting: dict[str, Pending] = {}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def request(user_id: int, step: dict, conn, tool: str, *, title: str, path: str, notify: bool = False,
                  timeout: float | None = None) -> dict:
    token = secrets.token_urlsafe(24)
    entry = Pending(step["id"], user_id, conn.cfg["name"], conn.cfg.get("id"), tool, title, path, _hash(token),
                    asyncio.get_running_loop().create_future())
    waiting[entry.id] = entry
    notice = asyncio.create_task(_notify(entry, step, token, timeout)) if notify else None
    try:
        return await asyncio.wait_for(entry.future, timeout)
    except asyncio.TimeoutError:
        return {"approve": False, "note": "", "expired": True}
    finally:
        waiting.pop(entry.id, None)
        if notice and not notice.done():
            notice.cancel()


def find(user_id: int, approval_id: str) -> Pending | None:
    entry = waiting.get(approval_id)
    return entry if entry and entry.user_id == user_id and not entry.future.done() else None


def find_with_token(approval_id: str, token: str) -> Pending | None:
    entry = waiting.get(approval_id)
    if not entry or entry.future.done() or not hmac.compare_digest(entry.token_hash, _hash(token or "")):
        return None
    return entry


def settle(entry: Pending, approve: bool, note: str = ""):
    entry.future.set_result({"approve": approve, "note": note.strip()[:2000], "expired": False})
    audit.log(entry.user_id, "App action approved" if approve else "App action denied", f"{entry.server}: {entry.tool}")


def list_for(user_id: int) -> list[dict]:
    return [{"id": e.id, "server": e.server, "tool": e.tool, "title": e.title, "path": e.path}
            for e in waiting.values() if e.user_id == user_id and not e.future.done()]


async def _notify(entry: Pending, step: dict, token: str, timeout: float | None):
    try:
        row = db.one("SELECT data FROM notification_channels WHERE user_id=?", entry.user_id)
        if not row or not row["data"].get("enabled"):
            return
        config = row["data"]
        body = f"{entry.title}\n\n{entry.server}: {entry.tool}\n{step.get('reason') or ''}".strip()
        if config.get("include_preview"):
            body += "\n\n" + json.dumps(step.get("args") or {}, ensure_ascii=False)[:800]
        if timeout:
            body += f"\n\nSkipped if you don't answer within {round(timeout / 60)} minutes."
        base = (config.get("base_url") or "").rstrip("/")
        actions = None
        if base:
            url = f"{base}/api/approvals/{entry.id}/answer?token={token}"
            actions = [{"action": "http", "label": "Approve", "url": url + "&approve=true", "method": "POST", "clear": True},
                       {"action": "http", "label": "Deny", "url": url + "&approve=false", "method": "POST", "clear": True}]
        await notifications.send_devices(config, "Approval needed", body, click_path=entry.path, actions=actions)
    except Exception:
        logging.exception("Could not send approval notification")
