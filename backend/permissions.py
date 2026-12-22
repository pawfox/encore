import re
from types import SimpleNamespace

MODES = ("allow", "ask", "block")

REASONS = {
    "destructive": "This may delete, overwrite or interrupt something.",
    "outgoing": "This sends or publishes something to others.",
    "access": "This changes who has access.",
    "command": "This runs a command that encore can't tell is safe.",
    "chosen": "This tool is set to always ask.",
}

READ_VERBS = {"get", "list", "read", "search", "find", "fetch", "show", "view", "describe", "lookup", "query", "count",
              "check", "browse", "inspect", "resolve", "status", "stat", "whoami", "ask", "preview"}
JOINERS = {"and", "or", "then"}
DESTRUCTIVE = {"delete", "del", "remove", "rm", "destroy", "drop", "purge", "wipe", "erase", "kill", "truncate", "reset",
               "reinstall", "uninstall", "restore", "rollback", "revert", "suspend", "terminate", "stop", "restart",
               "shutdown", "reboot", "rotate", "overwrite", "ban", "kick", "deactivate", "disable", "clear", "flush",
               "discard", "unpublish"}
DESTRUCTIVE_PREFIXES = ("delete", "remove", "destroy", "purge", "wipe", "uninstall", "truncate")
OUTGOING = {"send", "reply", "forward", "publish", "tweet", "broadcast", "pay", "purchase", "buy", "checkout", "transfer",
            "charge", "refund", "payout", "merge", "deploy", "submit"}
OUTGOING_FIRST = {"post", "email", "share", "release", "order", "message", "notify"}
ACCESS = {"grant", "revoke", "invite", "chmod", "chown", "password", "permission", "permissions", "subuser", "subusers"}
OPEN_ENDED = {"command", "commands", "cmd", "exec", "execute", "eval", "evaluate", "shell", "bash", "powershell",
              "terminal", "sql"}
RUN_VERBS = {"run", "start", "invoke"}
RUNNABLE = {"code", "script", "scripts", "python", "javascript", "js", "query"}
SQL_NAMES = {"sql", "mysql", "postgres", "postgresql", "sqlite", "mariadb"}

ACTION_KEYS = {"action", "operation", "op", "method", "signal", "verb"}
COMMAND_KEYS = {"command", "commands", "cmd", "sql", "query", "statement", "script", "code"}
SAFE_COMMANDS = {"list", "ls", "pwd", "tps", "mspt", "plugins", "pl", "version", "ver", "help", "uptime", "whoami", "df",
                 "du", "ps", "cat", "head", "tail", "grep", "status"}

WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
SQL_COMMENT = re.compile(r"/\*.*?\*/|--[^\n]*", re.S)
SQL_READ = re.compile(r"\s*(?:select|show|describe|explain|with)\b", re.I)
SQL_WRITE_WORD = re.compile(r"\b(?:insert|update|delete|drop|alter|create|truncate|grant|revoke|replace|merge|call|into|attach|"
                            r"exec|execute|set|copy|do|vacuum|analyze|load_file|pg_\w+|lo_\w+|dblink\w*|setval|nextval)\b", re.I)
SQL_WRITE = (r"(?:delete\s+from|drop\s+(?:table|database|schema|index|view|column|user|role)|truncate\s+table|"
             r"update\s+\S+\s+set|alter\s+(?:table|database|schema|user|role|system)|(?:insert|replace)\s+into|"
             r"grant\s+.+\s+to|revoke\s+.+\s+from)\b")
SQL_WRITE_START = re.compile(r"(?:^|;)\s*" + SQL_WRITE, re.I | re.S)
SQL_WRITE_ANYWHERE = re.compile(r"\b" + SQL_WRITE, re.I | re.S)
SHELL_SYNTAX = re.compile(r"[;&|<>`$\\\n\r(){}]")


def words(text) -> list[str]:
    return [w.lower() for w in WORD.findall(str(text))]


def _hint(tool, snake: str, camel: str):
    hints = getattr(tool, "annotations", None)
    value = getattr(hints, snake, None)
    return value if value is not None else getattr(hints, camel, None)


def read_only(tool) -> bool:
    return bool(_hint(tool, "read_only_hint", "readOnlyHint"))


def _pairs(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key), item
            yield from _pairs(item)
    elif isinstance(value, list):
        for item in value:
            yield from _pairs(item)


def _command_texts(args) -> list[str]:
    out = []
    for key, value in _pairs(args):
        if not set(words(key)) & COMMAND_KEYS:
            continue
        if isinstance(value, str):
            out.append(value)
        elif isinstance(value, list) and value and all(isinstance(v, str) for v in value):
            out.append(" ".join(value) if key.lower() in ("command", "cmd") else ";".join(value))
        elif value not in (None, [], {}) and not isinstance(value, (bool, dict)):
            out.append(str(value))
    return out


def _writes_sql(text: str) -> bool:
    text = SQL_COMMENT.sub(" ", text).strip()
    pattern = SQL_WRITE_ANYWHERE if re.match(r"(?:with|explain)\b", text, re.I) else SQL_WRITE_START
    return bool(pattern.search(text))


def _harmless(text: str) -> bool:
    text = text.strip()
    if SQL_READ.match(text):
        query = text[:-1] if text.endswith(";") else text
        return ";" not in query and "/*!" not in query and not SQL_WRITE_WORD.search(query)
    if not text or SHELL_SYNTAX.search(text):
        return False
    return text.split()[0].removeprefix("/").lower() in SAFE_COMMANDS


def _argument_risk(args) -> str | None:
    for key, value in _pairs(args):
        named = set(words(key))
        if value is True and named & (DESTRUCTIVE | {"force"}):
            return "destructive"
        if named & ACTION_KEYS and isinstance(value, str) and len(value) <= 60:
            action = set(words(value))
            if action & DESTRUCTIVE:
                return "destructive"
            if action & OUTGOING:
                return "outgoing"
            if action & ACCESS:
                return "access"
    return "destructive" if any(_writes_sql(t) for t in _command_texts(args)) else None


def risk(tool, args: dict | None = None) -> str | None:
    args = args or {}
    found = _argument_risk(args)
    if found:
        return found
    name = words(tool.name)
    named = set(name)
    if _hint(tool, "destructive_hint", "destructiveHint") and not read_only(tool):
        return "destructive"
    known = READ_VERBS | DESTRUCTIVE | OUTGOING | ACCESS | OPEN_ENDED | RUN_VERBS
    first = next((w for w in name if w in known), None)
    texts = _command_texts(args)
    takes_sql = bool(named & SQL_NAMES or any(set(words(key)) & SQL_NAMES for key, _ in _pairs(args)))
    if takes_sql and texts and not read_only(tool):
        return None if all(_harmless(t) for t in texts) else "command"
    open_ended = bool(named & OPEN_ENDED or (named & RUN_VERBS and named & RUNNABLE))
    if first in READ_VERBS and not named & JOINERS:
        return None
    if named & DESTRUCTIVE or any(w.startswith(DESTRUCTIVE_PREFIXES) for w in name):
        return "destructive"
    if read_only(tool):
        return None
    if open_ended:
        return None if texts and all(_harmless(t) for t in texts) else "command"
    if named & OUTGOING or (name and name[0] in OUTGOING_FIRST):
        return "outgoing"
    if named & ACCESS:
        return "access"
    return None


def override(conn, tool: str) -> str | None:
    mode = (conn.cfg.get("permissions") or {}).get(tool)
    return mode if mode in MODES else None


def decide(conn, tool: str, args: dict | None = None) -> tuple[str, str]:
    chosen = override(conn, tool)
    if chosen == "ask":
        return "ask", REASONS["chosen"]
    if chosen:
        return chosen, ""
    spec = next((t for t in conn.tools if t.name == tool), None) or SimpleNamespace(name=tool)
    found = risk(spec, args)
    return ("ask", REASONS[found]) if found else ("allow", "")


def summary(conn, tool) -> dict:
    return {"mode": override(conn, tool.name) or "auto", "asks": risk(tool) is not None}
