import base64
import html
import logging
import posixpath
import re
import time
from urllib.parse import unquote

from . import db, devices

PAGES = (".html", ".htm", ".svg")
TYPES = {".css": "text/css", ".js": "text/javascript", ".mjs": "text/javascript", ".svg": "image/svg+xml"}
ALLOWED = {"link": (".css",), "script": (".js", ".mjs"), "img": (".svg",)}
MAX_CHARS = 4_000_000
MAX_FILES = 40
LINE_LIMIT = 2000
MAX_SAVED_CHARS = 2_000_000
VERSIONS_PER_PAGE = 15
VERSIONS_PER_SESSION = 60

TAG = re.compile(r"<(link|script|img)\b[^>]*>", re.I)
ATTRIBUTE = re.compile(r"""(\s(src|href)\s*=\s*)("[^"]*"|'[^']*'|[^\s"'>]+)""", re.I)
IMPORTS = {".css": re.compile(r"""(@import\s+(?:url\(\s*)?)(["']?)([^"')\s;]+)(["']?)"""),
           ".js": re.compile(r"""(\bfrom\s*|\bimport\s*\(?\s*)(["'])(\.{1,2}/[^"'\n]+)(["'])""")}
WEB = re.compile(r"""(?:url\(|@import|\bfrom|\bimport|\bfetch)\s*\(?\s*["'`]?https://""", re.I)


class _Page:
    def __init__(self, device_id: int, cwd: str):
        self.device_id, self.cwd = device_id, cwd
        self.files: dict[str, str] = {}
        self.size = 0
        self.missing: list[str] = []
        self.web = False

    async def read(self, path: str) -> tuple[str, str]:
        lines, offset, name = [], 1, path
        while True:
            res = await devices.call(self.device_id, "read_file", {"path": path, "offset": offset}, cwd=self.cwd, timeout=20, wait_online=0)
            if not res["ok"]:
                raise ValueError(res["output"].removeprefix("Error: "))
            name, total = res["display"]["path"], res["display"]["total"]
            if name.startswith(("/", "..")) or re.match(r"[A-Za-z]:", name):
                raise ValueError(f"{path} is outside this session's folder")
            if not total:
                return name, ""
            count = int(res["display"]["lines"].split("-")[1]) - offset + 1 if res["display"]["lines"] else 0
            chunk = [line.split("| ", 1)[1] for line in res["output"].split("\n")[:count]]
            if any(len(line) >= LINE_LIMIT for line in chunk):
                raise ValueError(f"{path} has lines that are too long to preview")
            lines += chunk
            self.size += sum(map(len, chunk))
            if self.size > MAX_CHARS:
                raise ValueError("This page is too large to preview")
            offset += count
            if offset > total or not count:
                return name, "\n".join(lines)

    async def load(self, folder: str, link: str, kinds: tuple, parents: tuple = ()) -> str | None:
        link = html.unescape(link).strip()
        if not link or link.startswith(("#", "//")) or re.match(r"[a-z][a-z0-9+.-]*:", link, re.I):
            return None
        clean = unquote(re.split(r"[?#]", link)[0])
        path = posixpath.normpath(clean.lstrip("/") if clean.startswith("/") else posixpath.join(folder, clean))
        kind = posixpath.splitext(path)[1].lower()
        if path in self.files:
            return self.files[path]
        if kind not in kinds or path in parents or len(self.files) >= MAX_FILES:
            self.missing.append(link)
            return None
        try:
            _, text = await self.read(path)
        except ValueError:
            self.missing.append(link)
            return None
        self.web = self.web or bool(WEB.search(text))
        pattern = IMPORTS.get(".js" if kind == ".mjs" else kind)
        if pattern:
            text = await self.replace(pattern, text, posixpath.dirname(path), kinds, (*parents, path))
        self.files[path] = f"data:{TYPES[kind]};charset=utf-8;base64,{base64.b64encode(text.encode()).decode()}"
        return self.files[path]

    async def replace(self, pattern, text: str, folder: str, kinds: tuple, parents: tuple) -> str:
        out, last = [], 0
        for m in pattern.finditer(text):
            data = await self.load(folder, m[3], kinds, parents)
            if data:
                out += [text[last:m.start(3)], data]
                last = m.end(3)
        return "".join(out) + text[last:]

    async def tags(self, text: str, folder: str) -> str:
        out, last = [], 0
        for tag in TAG.finditer(text):
            name = tag[1].lower()
            if name == "link" and not re.search(r"\brel\s*=\s*[\"']?[^\"'>]*stylesheet", tag[0], re.I):
                continue
            for attribute in ATTRIBUTE.finditer(tag[0]):
                if attribute[2].lower() != ("href" if name == "link" else "src"):
                    continue
                data = await self.load(folder, attribute[3].strip("\"'"), ALLOWED[name])
                if data:
                    out += [text[last:tag.start() + attribute.start(3)], f'"{data}"']
                    last = tag.start() + attribute.end(3)
        return "".join(out) + text[last:]


async def _index_for(page: _Page, path: str) -> tuple[str, str]:
    folder = posixpath.dirname(path.replace("\\", "/"))
    for _ in range(6):
        try:
            return await page.read(posixpath.join(folder, "index.html"))
        except ValueError:
            if not folder or folder == posixpath.dirname(folder):
                break
            folder = posixpath.dirname(folder)
    raise ValueError("Couldn't find an index.html that goes with this file.")


async def build(device_id: int, cwd: str, path: str) -> dict:
    page = _Page(device_id, cwd)
    kind = posixpath.splitext(path)[1].lower()
    if kind in PAGES:
        name, text = await page.read(path)
    elif kind in TYPES:
        name, text = await _index_for(page, path)
    else:
        raise ValueError("Only web pages can be previewed.")
    if not name.lower().endswith(".svg"):
        text = await page.tags(text, posixpath.dirname(name))
    return {"path": name, "code": text, "missing": list(dict.fromkeys(page.missing))[:10], "web": page.web}


def remember(sid: str, page: dict) -> dict:
    last = db.one("SELECT id, code FROM code_previews WHERE session_id=? AND path=? ORDER BY id DESC LIMIT 1", sid, page["path"])
    version = last["id"] if last and last["code"] == page["code"] else None
    if version is None and len(page["code"]) <= MAX_SAVED_CHARS and db.one("SELECT id FROM code_sessions WHERE id=?", sid):
        version = db.run("INSERT INTO code_previews(session_id,path,code,data,created) VALUES(?,?,?,?,?)", sid, page["path"], page["code"],
                         {"missing": page["missing"], "web": page["web"]}, time.time())
        db.run("DELETE FROM code_previews WHERE session_id=? AND path=? AND id NOT IN "
               "(SELECT id FROM code_previews WHERE session_id=? AND path=? ORDER BY id DESC LIMIT ?)",
               sid, page["path"], sid, page["path"], VERSIONS_PER_PAGE)
        db.run("DELETE FROM code_previews WHERE session_id=? AND id NOT IN "
               "(SELECT id FROM code_previews WHERE session_id=? ORDER BY id DESC LIMIT ?)", sid, sid, VERSIONS_PER_SESSION)
    versions = db.all("SELECT id, created FROM code_previews WHERE session_id=? AND path=? ORDER BY id", sid, page["path"])
    return {**page, "version": version, "versions": versions}


def saved(sid: str, version: int) -> dict | None:
    row = db.one("SELECT * FROM code_previews WHERE session_id=? AND id=?", sid, version)
    return {"path": row["path"], "code": row["code"], "version": row["id"], **row["data"]} if row else None


def _written(message: dict) -> list[str]:
    return [p.get("path") or (p.get("args") or {}).get("path") or "" for p in message.get("parts") or []
            if p.get("type") == "tool" and p.get("status") == "done" and p.get("tool") in ("write_file", "edit_file")]


def page_for(messages: list) -> str | None:
    recent = _written(messages[-1]) if messages else []

    def last(paths, *kinds):
        return next((p for p in reversed(paths) if p.lower().endswith(kinds)), None)
    page = last(recent, ".html", ".htm")
    if not page and last(recent, ".css", ".js", ".mjs"):
        page = last([p for m in messages for p in _written(m)], ".html", ".htm")
    return page or last(recent, ".svg")


async def capture(s: dict):
    path = page_for(s["messages"])
    if not path or not s.get("device_id"):
        return
    try:
        remember(s["id"], await build(s["device_id"], s["cwd"], path))
    except Exception:  # noqa: BLE001
        logging.debug("could not save a preview version", exc_info=True)
