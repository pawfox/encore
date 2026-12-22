import base64
import hashlib
import hmac
import re
import secrets
import sys
import time
from contextlib import closing
from urllib.parse import quote

from . import audit, db, provider_keys, qr

db.SCHEMA += """
CREATE TABLE IF NOT EXISTS two_factor (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  secret TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
  last_step INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS recovery_codes (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  code_hash TEXT NOT NULL, PRIMARY KEY(user_id, code_hash)
);
"""

STEP_SECONDS = 30
RECOVERY_CODES = 8
WRONG = "That code is wrong or was already used. Wait for the next one and try again."


def _code(secret: str, step: int) -> str:
    digest = hmac.new(base64.b32decode(secret), step.to_bytes(8, "big"), "sha1").digest()
    start = digest[-1] & 15
    return f"{(int.from_bytes(digest[start:start + 4], 'big') & 0x7FFFFFFF) % 1_000_000:06d}"


def _clean(text: str) -> str:
    return re.sub(r"[\s-]", "", text or "").lower()


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _changed(sql: str, *args) -> bool:
    with closing(db.connect()) as c:
        count = c.execute(sql, args).rowcount
        c.commit()
        return count > 0


def _matching_step(row: dict, typed: str) -> int | None:
    if not re.fullmatch(r"[0-9]{6}", typed):
        return None
    try:
        secret = provider_keys.decrypt(row["secret"])
    except ValueError:
        return None
    now = int(time.time() // STEP_SECONDS)
    return next((step for step in (now, now - 1, now + 1)
                 if step > row["last_step"] and hmac.compare_digest(_code(secret, step), typed)), None)


def _row(user_id: int, enabled: bool) -> dict | None:
    return db.one("SELECT * FROM two_factor WHERE user_id=? AND enabled=?", user_id, int(enabled))


def is_on(user_id: int) -> bool:
    return _row(user_id, True) is not None


def status(user_id: int) -> dict:
    left = db.one("SELECT COUNT(*) n FROM recovery_codes WHERE user_id=?", user_id)["n"]
    return {"enabled": is_on(user_id), "codes_left": left}


def begin(user_id: int, username: str) -> dict:
    if is_on(user_id):
        raise ValueError("Two-factor login is already on.")
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    db.run("INSERT INTO two_factor(user_id,secret,created) VALUES(?,?,?) "
           "ON CONFLICT(user_id) DO UPDATE SET secret=excluded.secret, created=excluded.created WHERE enabled=0",
           user_id, provider_keys.encrypt(secret), time.time())
    label = username
    while len(quote(label)) > 40:
        label = label[:-1]
    uri = f"otpauth://totp/Encore:{quote(label)}?secret={secret}&issuer=Encore"
    return {"secret": secret, "uri": uri, "qr": qr.rows(uri)}


def finish(user_id: int, text: str) -> list[str]:
    row = _row(user_id, False)
    if not row:
        raise ValueError("Start the setup again.")
    step = _matching_step(row, _clean(text))
    if step is None:
        raise ValueError(WRONG)
    codes = new_codes(user_id)
    if not _changed("UPDATE two_factor SET enabled=1, last_step=? WHERE user_id=? AND secret=? AND enabled=0",
                    step, user_id, row["secret"]):
        raise ValueError("Start the setup again.")
    return codes


def new_codes(user_id: int) -> list[str]:
    codes = [base64.b32encode(secrets.token_bytes(10)).decode().lower() for _ in range(RECOVERY_CODES)]
    with closing(db.connect()) as c:
        c.execute("DELETE FROM recovery_codes WHERE user_id=?", (user_id,))
        c.executemany("INSERT INTO recovery_codes(user_id,code_hash) VALUES(?,?)", [(user_id, _hash(x)) for x in codes])
        c.commit()
    return ["-".join(x[i:i + 4] for i in range(0, 16, 4)) for x in codes]


def check(user_id: int, text: str) -> str | None:
    typed = _clean(text)
    row = _row(user_id, True)
    if not row or not typed:
        return None
    step = _matching_step(row, typed)
    if step is not None:
        used = _changed("UPDATE two_factor SET last_step=? WHERE user_id=? AND last_step<?", step, user_id, step)
        return "app" if used else None
    return "recovery" if _changed("DELETE FROM recovery_codes WHERE user_id=? AND code_hash=?", user_id, _hash(typed)) else None


def turn_off(user_id: int):
    with closing(db.connect()) as c:
        c.execute("DELETE FROM two_factor WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM recovery_codes WHERE user_id=?", (user_id,))
        c.commit()


def main(args: list[str]) -> int:
    if len(args) != 2 or args[0] != "off":
        print("Usage: python -m backend.twofactor off <username>")
        return 2
    user = db.one("SELECT id FROM users WHERE username=?", args[1])
    if not user:
        print(f"There is no user called {args[1]}.")
        return 1
    turn_off(user["id"])
    audit.log(user["id"], "Two-factor turned off", "from the server's command line")
    print(f"Two-factor login is off for {args[1]}.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
