"""Keeps a live connection to every enabled MCP server (stdio, Streamable HTTP or SSE) and exposes their tools."""
import asyncio
import json
import os
import re
from contextlib import AsyncExitStack

from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from . import db, permissions

MAX_RESULT_CHARS = 8000


def _unwrap(e: BaseException) -> str:
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    msg = str(e) or type(e).__name__
    return f"{type(e).__name__}: {msg}" if type(e).__name__ not in msg else msg


def _slug(s: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "_", s).strip("_").lower() or "server"


class Connection:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.session: ClientSession | None = None
        self.tools = []
        self.status = "starting"
        self.error = None
        self._stop = asyncio.Event()
        self._ready = asyncio.Event()
        self._task = None
        self._errlog = None
        self._errlog_start = 0

    async def start(self, timeout=90):
        self._task = asyncio.create_task(self._run())
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except asyncio.TimeoutError:
            self.status, self.error = "error", f"Timed out after {timeout}s while connecting"
            await self.stop()

    async def _run(self):
        c = self.cfg
        try:
            async with AsyncExitStack() as stack:
                if c["transport"] == "stdio":
                    params = StdioServerParameters(command=c["command"], args=c.get("args") or [],
                                                   env={**os.environ, **(c.get("env") or {})})
                    log_path = db.ROOT / "data" / f"mcp-{_slug(c['name'])}.log"
                    self._errlog = stack.enter_context(open(log_path, "a", encoding="utf-8", errors="replace"))
                    self._errlog_start = self._errlog.tell()
                    read, write = await stack.enter_async_context(stdio_client(params, errlog=self._errlog))
                elif c["transport"] == "http":
                    client = create_mcp_http_client(headers=c.get("headers") or None)
                    await stack.enter_async_context(client)
                    read, write = await stack.enter_async_context(streamable_http_client(c["url"], http_client=client))
                elif c["transport"] == "sse":
                    read, write = await stack.enter_async_context(sse_client(c["url"], headers=c.get("headers") or None))
                else:
                    raise ValueError(f"Unknown transport {c['transport']}")
                session = await stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                self.tools = (await session.list_tools()).tools
                self.session, self.status, self.error = session, "connected", None
                self._ready.set()
                await self._stop.wait()
        except asyncio.CancelledError:
            pass
        except BaseException as e:  # noqa: BLE001
            self.status, self.error = "error", _unwrap(e)
            if self._errlog is not None and (said := self._stderr_tail()):
                self.error += f" — the server said: {said}"
        finally:
            self.session = None
            if self.status == "connected":
                self.status = "stopped"
            self._ready.set()

    def _stderr_tail(self, lines=4, limit=600) -> str:
        """What a stdio server printed to stderr this run: usually why it exited ("Connection closed" alone says nothing)."""
        try:
            if not self._errlog.closed:
                self._errlog.flush()
            with open(self._errlog.name, encoding="utf-8", errors="replace") as f:
                f.seek(self._errlog_start)
                text = f.read()
        except (OSError, ValueError):
            return ""
        if "spawn git" in text:
            return "git isn't installed where encore runs, and npx needs it to install github: packages."
        keep = [ln.strip() for ln in text.splitlines() if ln.strip() and "complete log of this run" not in ln]
        return " / ".join(keep[-lines:])[-limit:]

    async def stop(self):
        self._stop.set()
        if self._task:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), 10)
            except (asyncio.TimeoutError, Exception):
                self._task.cancel()

    def info(self):
        return {"status": self.status, "error": self.error,
                "tools": [{"name": t.name, "description": (t.description or "")[:300], **permissions.summary(self, t)} for t in self.tools]}


class Group:
    """Several connected servers with identical tools, offered to the model as one set."""
    def __init__(self, conns: list[Connection]):
        self.by_name = {c.cfg["name"]: c for c in conns}
        self.tools = conns[0].tools
        self.cfg = {"name": " / ".join(self.by_name)}
        self.prefix = _common_prefix([_slug(c.cfg["name"]) for c in conns])


def _common_prefix(names: list[str]) -> str:
    p = os.path.commonprefix(names).rstrip("_-")
    return p if len(p) >= 3 else "_".join(names)[:24].rstrip("_") or "server"


class Manager:
    def __init__(self):
        self.conns: dict[int, Connection] = {}
        self._lock = asyncio.Lock()

    async def start_all(self):
        for cfg in db.all("SELECT * FROM mcp_servers WHERE enabled=1"):
            await self.reload(cfg["id"])

    async def reload(self, server_id: int):
        async with self._lock:
            old = self.conns.pop(server_id, None)
            if old:
                await old.stop()
            cfg = db.one("SELECT * FROM mcp_servers WHERE id=?", server_id)
            if cfg and cfg["enabled"]:
                conn = Connection(cfg)
                self.conns[server_id] = conn
                await conn.start()

    async def remove(self, server_id: int):
        async with self._lock:
            old = self.conns.pop(server_id, None)
            if old:
                await old.stop()

    async def stop_all(self):
        for conn in list(self.conns.values()):
            await conn.stop()

    def info(self, server_id: int):
        conn = self.conns.get(server_id)
        return conn.info() if conn else {"status": "disabled", "error": None, "tools": []}

    def set_permission(self, server_id: int | None, tool: str, mode: str):
        row = db.one("SELECT permissions FROM mcp_servers WHERE id=?", server_id)
        if not row:
            return
        chosen = {k: v for k, v in (row["permissions"] or {}).items() if k != tool}
        if mode in permissions.MODES:
            chosen[tool] = mode
        db.update("mcp_servers", server_id, permissions=chosen)
        if server_id in self.conns:
            self.conns[server_id].cfg["permissions"] = chosen

    # ---- exposed to the agent
    @staticmethod
    def _schema(t):
        return getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {"type": "object", "properties": {}}

    def tool_specs(self):
        """OpenAI-style tool definitions plus a name → (conn, tool) map.

        Servers that offer exactly the same tools (say one MCP server added several times for different
        projects) are sent once: each shared tool gains a required "server" argument naming which to use."""
        groups: dict[str, list[Connection]] = {}
        for conn in self.conns.values():
            if conn.status != "connected":
                continue
            sig = json.dumps(sorted([t.name, t.description or "", self._schema(t)] for t in conn.tools), sort_keys=True, default=str)
            groups.setdefault(sig if conn.tools else f"empty-{id(conn)}", []).append(conn)
        specs, mapping = [], {}
        for conns in groups.values():
            target = conns[0] if len(conns) == 1 else Group(conns)
            for t in conns[0].tools:
                usable = [c.cfg["name"] for c in conns if permissions.override(c, t.name) != "block"]
                if not usable:
                    continue
                prefix = target.prefix if isinstance(target, Group) else _slug(target.cfg["name"])
                name = f"{prefix}__{_slug(t.name)}"[:64]
                mapping[name] = (target, t.name)
                params = self._schema(t)
                if isinstance(target, Group):
                    params = {**params, "type": "object",
                              "properties": {"server": {"type": "string", "enum": usable,
                                                        "description": "Which server to use"}, **(params.get("properties") or {})},
                              "required": ["server", *[r for r in params.get("required") or [] if r != "server"]]}
                specs.append({"type": "function", "function": {
                    "name": name,
                    "description": f"[{target.cfg['name']}] {(t.description or t.name)[:1000]}",
                    "parameters": params,
                }})
        return specs, mapping

    @staticmethod
    def route(entry, args: dict):
        """The concrete (conn, tool, args) for a mapping entry; for merged servers, picks by args["server"]."""
        conn, tool = entry
        if not isinstance(conn, Group):
            return conn, tool, args
        args = dict(args)
        pick = str(args.pop("server", "") or "")
        chosen = conn.by_name.get(pick) or next((c for n, c in conn.by_name.items() if n.lower() == pick.lower()), None)
        if not chosen:
            return None, tool, f"Error: set \"server\" to one of: {', '.join(conn.by_name)}"
        return chosen, tool, args

    @staticmethod
    async def call(conn: Connection, tool: str, args: dict) -> str:
        if not conn.session:
            return f"Error: MCP server '{conn.cfg['name']}' is not connected"
        try:
            res = await conn.session.call_tool(tool, args, read_timeout_seconds=180)
        except BaseException as e:  # noqa: BLE001
            if isinstance(e, asyncio.CancelledError):
                raise
            return "Error: " + _unwrap(e)
        parts = []
        for block in getattr(res, "content", None) or []:
            kind = getattr(block, "type", "")
            if kind == "text":
                parts.append(block.text)
            elif kind == "resource" and getattr(block.resource, "text", None):
                parts.append(block.resource.text)
            else:
                parts.append(f"[{kind or 'non-text'} content omitted]")
        if not parts and (getattr(res, "structured_content", None) or getattr(res, "structuredContent", None)):
            parts.append(json.dumps(getattr(res, "structured_content", None) or getattr(res, "structuredContent", None)))
        out = "\n".join(parts) or "(no output)"
        if getattr(res, "is_error", False) or getattr(res, "isError", False):
            out = "Error: " + out
        return out[:MAX_RESULT_CHARS] + ("\n[output truncated]" if len(out) > MAX_RESULT_CHARS else "")


manager = Manager()
