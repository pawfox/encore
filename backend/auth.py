"""Password hashing (scrypt), cookie sessions and a small login rate-limiter."""
import hashlib
import hmac
import secrets
import sqlite3
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request

from . import db

COOKIE = "qsession"
SESSION_DAYS = 30
SEEN_SECONDS = 300
_N, _R, _P = 2 ** 14, 8, 1


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${salt.hex()}${h.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, salt, h = stored.split("$")
        calc = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=_N, r=_R, p=_P, dklen=32)
        return hmac.compare_digest(calc.hex(), h)
    except Exception:
        return False


def validate_new(username: str, password: str):
    if not username or len(username) > 40 or not all(ch.isalnum() or ch in "._-" for ch in username):
        raise HTTPException(400, "Username must be 1-40 letters, numbers, dots, dashes or underscores")
    if len(password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters")


def _client(request) -> tuple[str, str]:
    agent = (getattr(request, "headers", None) or {}).get("user-agent") or ""
    client = getattr(request, "client", None)
    return agent[:300], client.host if client else ""


def create_session(user_id: int, request: Request | None = None) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    db.run("INSERT INTO sessions(token,user_id,created,expires,agent,ip,last_seen) VALUES(?,?,?,?,?,?,?)",
           token, user_id, now, now + SESSION_DAYS * 86400, *_client(request), now)
    db.run("DELETE FROM sessions WHERE expires < ?", now)
    return token


def set_cookie(response, token: str):
    response.set_cookie(COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="strict", path="/")


def user_from_request(request: Request):
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    now = time.time()
    u = db.one("""SELECT u.id, u.username, u.is_admin, s.last_seen FROM sessions s JOIN users u ON u.id = s.user_id
                  WHERE s.token = ? AND s.expires > ?""", token, now)
    if u and (u.pop("last_seen") or 0) < now - SEEN_SECONDS:
        try:
            db.run("UPDATE sessions SET last_seen=?, agent=?, ip=? WHERE token=?", now, *_client(request), token)
        except sqlite3.Error:
            pass
    return u


def session_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:24]


def list_sessions(user_id: int, current: str | None) -> list[dict]:
    rows = db.all("SELECT token, agent, ip, created, last_seen FROM sessions WHERE user_id=? AND expires>?", user_id, time.time())
    items = [{"id": session_id(r["token"]), "agent": r["agent"], "ip": r["ip"], "created": r["created"],
              "last_seen": r["last_seen"] or r["created"], "current": r["token"] == current} for r in rows]
    return sorted(items, key=lambda x: (x["current"], x["last_seen"]), reverse=True)


def end_session(user_id: int, sid: str) -> bool:
    for row in db.all("SELECT token FROM sessions WHERE user_id=?", user_id):
        if hmac.compare_digest(session_id(row["token"]).encode(), sid.encode()):
            db.run("DELETE FROM sessions WHERE token=?", row["token"])
            return True
    return False


def end_other_sessions(user_id: int, current: str | None):
    db.run("DELETE FROM sessions WHERE user_id=? AND token<>?", user_id, current or "")


def current_user(request: Request):
    u = user_from_request(request)
    if not u:
        raise HTTPException(401, "Not logged in")
    return u


def admin_user(request: Request):
    u = current_user(request)
    if not u["is_admin"]:
        raise HTTPException(403, "Admins only")
    return u


# --- login rate limit: 8 failures per IP per 10 minutes
_fails: dict[str, deque] = defaultdict(deque)


def check_rate(ip: str):
    q = _fails[ip]
    while q and q[0] < time.time() - 600:
        q.popleft()
    if len(q) >= 8:
        raise HTTPException(429, "Too many failed attempts. Try again in a few minutes.")


def record_fail(ip: str):
    _fails[ip].append(time.time())


CONFIRM_SECONDS = 600
_confirmed: dict[str, float] = {}


def check_password(user, password: str):
    key = f"password:{user['id']}"
    check_rate(key)
    row = db.one("SELECT pw_hash FROM users WHERE id=?", user["id"])
    if not row or not verify_password(password, row["pw_hash"]):
        record_fail(key)
        raise HTTPException(400, "Wrong password")


def confirm_session(request: Request):
    now = time.time()
    for token in [t for t, until in _confirmed.items() if until < now]:
        _confirmed.pop(token, None)
    _confirmed[request.cookies.get(COOKIE)] = now + CONFIRM_SECONDS


def is_confirmed(request: Request) -> bool:
    return _confirmed.get(request.cookies.get(COOKIE), 0) > time.time()


def confirmed_admin(request: Request):
    u = admin_user(request)
    if not is_confirmed(request):
        raise HTTPException(403, "Enter your password again first")
    return u
