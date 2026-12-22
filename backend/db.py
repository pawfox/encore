"""Tiny SQLite layer over data/app.db."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "app.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS model_connections (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL, kind TEXT NOT NULL, base_url TEXT NOT NULL, model TEXT NOT NULL,
  key_cipher TEXT NOT NULL DEFAULT '', reasoning_mode TEXT NOT NULL DEFAULT 'none',
  max_tokens INTEGER NOT NULL DEFAULT 4096
);
CREATE TABLE IF NOT EXISTS reminders (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, message TEXT NOT NULL,
  due REAL NOT NULL, created REAL NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
  sent REAL, attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL,
  last_error TEXT
);
CREATE INDEX IF NOT EXISTS reminders_due ON reminders(status,next_attempt);
CREATE TABLE IF NOT EXISTS server_settings (
  key TEXT PRIMARY KEY, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notification_channels (
  user_id INTEGER PRIMARY KEY, data TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS usage_events (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, created REAL NOT NULL,
  kind TEXT NOT NULL, prompt_tokens INTEGER NOT NULL, completion_tokens INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_user_time ON usage_events(user_id, created);
CREATE TABLE IF NOT EXISTS recommendations (
  user_id INTEGER PRIMARY KEY, data TEXT NOT NULL DEFAULT '[]',
  source_updated REAL NOT NULL, generated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL COLLATE NOCASE, pw_hash TEXT NOT NULL,
  is_admin INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created REAL NOT NULL, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS user_settings (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, data TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS chats (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title TEXT NOT NULL, updated REAL NOT NULL, messages TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS chats_user ON chats(user_id, updated);
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title TEXT NOT NULL, prompt TEXT NOT NULL, options TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'queued',            -- queued | running | done | error | cancelled | scheduled
  created REAL NOT NULL, started REAL, finished REAL,
  result TEXT, reasoning TEXT, steps TEXT NOT NULL DEFAULT '[]', error TEXT, stats TEXT,
  seen INTEGER NOT NULL DEFAULT 0,
  kind TEXT, spec TEXT, enabled INTEGER, next_run REAL, last_run REAL,   -- recurring task; NULL kind = one-off
  parent_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL              -- a run of a recurring task
);
CREATE INDEX IF NOT EXISTS tasks_user ON tasks(user_id, created);
CREATE TABLE IF NOT EXISTS devices (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL, info TEXT NOT NULL DEFAULT '{}',
  created REAL NOT NULL, last_seen REAL
);
CREATE TABLE IF NOT EXISTS device_pairings (
  code_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created REAL NOT NULL, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS code_sessions (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  device_id INTEGER REFERENCES devices(id) ON DELETE SET NULL, title TEXT NOT NULL, cwd TEXT NOT NULL,
  mode TEXT NOT NULL DEFAULT 'edits', status TEXT NOT NULL DEFAULT 'idle',   -- idle | running | waiting | error
  options TEXT NOT NULL DEFAULT '{}', messages TEXT NOT NULL DEFAULT '[]', history TEXT NOT NULL DEFAULT '[]',
  created REAL NOT NULL, updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS code_sessions_user ON code_sessions(user_id, updated);
CREATE TABLE IF NOT EXISTS code_previews (
  id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL REFERENCES code_sessions(id) ON DELETE CASCADE,
  path TEXT NOT NULL, code TEXT NOT NULL, data TEXT NOT NULL DEFAULT '{}', created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS code_previews_session ON code_previews(session_id, path, id);
CREATE TABLE IF NOT EXISTS share_settings (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, data TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS share_invites (
  code_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created REAL NOT NULL, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS share_buddies (                 -- people who may borrow this user's GPU
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  peer TEXT NOT NULL, name TEXT NOT NULL, key_hash TEXT UNIQUE NOT NULL, created REAL NOT NULL, last_used REAL,
  prompt_tokens INTEGER NOT NULL DEFAULT 0, completion_tokens INTEGER NOT NULL DEFAULT 0,
  UNIQUE(user_id, peer)
);
CREATE TABLE IF NOT EXISTS share_requests (
  id INTEGER PRIMARY KEY, buddy_id INTEGER NOT NULL REFERENCES share_buddies(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  status TEXT NOT NULL,                                     -- pending | approved | denied | expired
  hours REAL NOT NULL, created REAL NOT NULL, decide_by REAL, decided REAL, decided_by TEXT, expires REAL, token_hash TEXT
);
CREATE INDEX IF NOT EXISTS share_requests_buddy ON share_requests(buddy_id, status);
CREATE TABLE IF NOT EXISTS mcp_servers (
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, transport TEXT NOT NULL,   -- stdio | http | sse
  command TEXT, args TEXT NOT NULL DEFAULT '[]', env TEXT NOT NULL DEFAULT '{}',
  url TEXT, headers TEXT NOT NULL DEFAULT '{}', enabled INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL
);
"""

JSON_COLS = {"messages", "spec", "options", "steps", "args", "env", "headers", "data", "info", "history", "permissions"}


def connect():
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init():
    DB_PATH.parent.mkdir(exist_ok=True)
    with closing(connect()) as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        columns = {row[1] for row in c.execute("PRAGMA table_info(chats)")}
        for name, definition in {
            "title_initial": "INTEGER NOT NULL DEFAULT 0",
            "title_idle_updated": "REAL NOT NULL DEFAULT 0",
            "title_manual": "INTEGER NOT NULL DEFAULT 0",
            "pinned": "INTEGER NOT NULL DEFAULT 0",
            "connection_id": "INTEGER",
            "model_label": "TEXT",
        }.items():
            if name not in columns:
                c.execute(f"ALTER TABLE chats ADD COLUMN {name} {definition}")
        # What the automatic memory check has read. Chats from before it existed count as read.
        if "memory_checked" not in columns:
            c.execute("ALTER TABLE chats ADD COLUMN memory_checked REAL NOT NULL DEFAULT 0")
            c.execute("ALTER TABLE chats ADD COLUMN memory_seen INTEGER NOT NULL DEFAULT 0")
            c.execute("UPDATE chats SET memory_checked=updated, memory_seen="
                      "CASE WHEN json_valid(messages) THEN json_array_length(messages) ELSE 0 END")
        columns = {row[1] for row in c.execute("PRAGMA table_info(model_connections)")}
        for name, definition in {
            "keep_loaded": "INTEGER NOT NULL DEFAULT 0",
            "shared": "INTEGER NOT NULL DEFAULT 0",     # usable by every user; only admins edit it
            "pool": "TEXT NOT NULL DEFAULT ''",         # connections in one pool serve the same models
            "slots": "INTEGER NOT NULL DEFAULT 1",      # requests the server runs at once
            "buddy_peer": "TEXT NOT NULL DEFAULT ''",   # a buddy's shared GPU, reached through the sharing network
        }.items():
            if name not in columns:
                c.execute(f"ALTER TABLE model_connections ADD COLUMN {name} {definition}")
        # Once: connections left on "Provider default" (setup's old default) move to "Automatic", which lets the
        # thinking picker work on local servers and still sends nothing to cloud APIs.
        if not c.execute("SELECT 1 FROM server_settings WHERE key='migrated_auto_reasoning'").fetchone():
            c.execute("UPDATE model_connections SET reasoning_mode='auto' WHERE reasoning_mode='none' AND kind<>'anthropic'")
            c.execute("INSERT INTO server_settings(key,data) VALUES('migrated_auto_reasoning','true')")
        session_columns = {row[1] for row in c.execute("PRAGMA table_info(sessions)")}
        for name, definition in {"agent": "TEXT NOT NULL DEFAULT ''", "ip": "TEXT NOT NULL DEFAULT ''", "last_seen": "REAL"}.items():
            if name not in session_columns:
                c.execute(f"ALTER TABLE sessions ADD COLUMN {name} {definition}")
        if "permissions" not in {row[1] for row in c.execute("PRAGMA table_info(mcp_servers)")}:
            c.execute("ALTER TABLE mcp_servers ADD COLUMN permissions TEXT NOT NULL DEFAULT '{}'")
        usage_columns = {row[1] for row in c.execute("PRAGMA table_info(usage_events)")}
        for name, definition in {"model": "TEXT",
                                 "cached_tokens": "INTEGER",   # prompt tokens the server had cached
                                 "seconds": "REAL",            # how long the request took
                                 "energy_wh": "REAL",          # the GPU energy it drew (local models)
                                 "local": "INTEGER"}.items():  # 1 = this machine or the local network
            if name not in usage_columns:
                c.execute(f"ALTER TABLE usage_events ADD COLUMN {name} {definition}")
        # Schedules were merged into tasks: a recurring task is a task row with kind set (status 'scheduled'),
        # and each run is a child task (parent_id). Migrate any old schedules table into that shape, once.
        task_columns = {row[1] for row in c.execute("PRAGMA table_info(tasks)")}
        for name, definition in {
            "kind": "TEXT", "spec": "TEXT", "enabled": "INTEGER", "next_run": "REAL", "last_run": "REAL",
            "parent_id": "INTEGER REFERENCES tasks(id) ON DELETE SET NULL",
            "quiet": "INTEGER NOT NULL DEFAULT 0", "summary": "TEXT",
        }.items():
            if name not in task_columns:
                c.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")
        c.execute("CREATE INDEX IF NOT EXISTS tasks_schedule ON tasks(enabled, next_run)")
        if not c.execute("SELECT 1 FROM server_settings WHERE key='migrated_schedules_into_tasks'").fetchone():
            if c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='schedules'").fetchone():
                for s in c.execute("SELECT * FROM schedules").fetchall():
                    tid = c.execute(
                        "INSERT INTO tasks(user_id,title,prompt,options,status,created,kind,spec,enabled,next_run,last_run) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (s["user_id"], s["name"], s["prompt"], s["options"], "scheduled", s["created"],
                         s["kind"], s["spec"], s["enabled"], s["next_run"], s["last_run"])).lastrowid
                    c.execute("UPDATE tasks SET parent_id=? WHERE schedule_id=?", (tid, s["id"]))
                c.execute("ALTER TABLE tasks DROP COLUMN schedule_id")
                c.execute("DROP TABLE schedules")
            c.execute("INSERT INTO server_settings(key,data) VALUES('migrated_schedules_into_tasks','true')")
        c.commit()


def _row(r):
    d = dict(r)
    for k in JSON_COLS & d.keys():
        if isinstance(d[k], str):
            try:
                d[k] = json.loads(d[k])
            except ValueError:
                pass
    return d


def _args(args):
    return tuple(json.dumps(a) if isinstance(a, (dict, list)) else a for a in args)


def all(sql, *args):
    with closing(connect()) as c:
        return [_row(r) for r in c.execute(sql, _args(args)).fetchall()]


def one(sql, *args):
    with closing(connect()) as c:
        r = c.execute(sql, _args(args)).fetchone()
        return _row(r) if r else None


def run(sql, *args):
    """Execute a write; returns lastrowid."""
    with closing(connect()) as c:
        cur = c.execute(sql, _args(args))
        c.commit()
        return cur.lastrowid


def update(table, id_, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    run(f"UPDATE {table} SET {cols} WHERE id=?", *fields.values(), id_)
