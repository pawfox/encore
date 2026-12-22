import asyncio
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
import zlib
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import clock, db

HOUR = 3
KEEP = {"nightly": 7, "before-restore": 3}
SPARE_BYTES = 100_000_000
NAME = re.compile(r"(nightly|before-restore)-[0-9-]+\.zip")
IMAGE = re.compile(r"images/[0-9]+/[A-Za-z0-9_-]+\.[a-z0-9]+")
BROKEN = "That file isn't a working Encore backup."

_lock = threading.Lock()
errors = {"backup": None, "restore": None}


def _data() -> Path:
    return db.DB_PATH.parent


def _folder() -> Path:
    folder = _data() / "backups"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return folder


def _staged() -> Path:
    return _data() / "restore"


def _images() -> list[Path]:
    return [p for p in (_data() / "images").glob("*/*") if p.is_file() and IMAGE.fullmatch(f"images/{p.parent.name}/{p.name}")]


def _need(folder: Path, size: int):
    if shutil.disk_usage(folder).free < size + SPARE_BYTES:
        raise OSError("There isn't enough free disk space.")


def _tables(c) -> set[str]:
    return {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _check(c):
    if c.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
        raise sqlite3.DatabaseError("The database is damaged.")


def _copy_database(target: Path):
    with closing(db.connect()) as source, closing(sqlite3.connect(target)) as copy:
        source.backup(copy)
        copy.execute("PRAGMA journal_mode=DELETE")
        _check(copy)
        if "sessions" in _tables(copy):
            copy.execute("DELETE FROM sessions")
            copy.commit()
        copy.execute("VACUUM")


def _create(name: str, images: bool = False) -> Path:
    with _lock:
        folder = _folder()
        pictures = _images() if images else []
        database = sum(p.stat().st_size for p in _data().glob(f"{db.DB_PATH.name}*"))
        _need(folder, database * 3 + sum(p.stat().st_size for p in pictures))
        with tempfile.TemporaryDirectory(dir=folder, prefix=".work-") as work:
            copy, part = Path(work) / "app.db", Path(work) / "backup.zip"
            _copy_database(copy)
            with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as z:
                z.write(copy, "app.db")
                key = _data() / ".provider-key"
                if key.is_file():
                    z.write(key, "provider-key")
                for p in pictures:
                    try:
                        z.write(p, f"images/{p.parent.name}/{p.name}", zipfile.ZIP_STORED)
                    except FileNotFoundError:
                        continue
            part.chmod(0o600)
            os.replace(part, folder / name)
        return folder / name


def _prune(kind: str):
    kept = sorted((p for p in _folder().glob(f"{kind}-*.zip") if NAME.fullmatch(p.name)), key=lambda p: p.name, reverse=True)
    for old in kept[KEEP[kind]:]:
        old.unlink(missing_ok=True)


def _clean(older_than: float = 0):
    before = time.time() - older_than
    for p in [*_folder().glob(".work-*"), *_folder().glob(".download-*"), _data() / "restore.part"]:
        if not p.exists() or p.stat().st_mtime > before:
            continue
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)


def _nightly_name(now: datetime) -> str:
    return f"nightly-{now:%Y-%m-%d}.zip"


def due(now: datetime) -> bool:
    return now.hour >= HOUR and not (_folder() / _nightly_name(now)).exists()


def nightly(now: datetime):
    _create(_nightly_name(now))
    _prune("nightly")
    _clean(older_than=6 * 3600)


async def worker():
    while True:
        try:
            now = clock.from_ts(time.time())
            if due(now):
                await asyncio.to_thread(nightly, now)
                errors["backup"] = None
        except Exception as e:  # noqa: BLE001
            errors["backup"] = str(e)[:300]
            print("[backups]", e, flush=True)
        await asyncio.sleep(600)


def status() -> dict:
    found = [p for p in _folder().iterdir() if NAME.fullmatch(p.name)]
    items = [{"name": p.name, "kind": NAME.fullmatch(p.name).group(1), "created": p.stat().st_mtime, "size": p.stat().st_size}
             for p in found]
    pending = None
    if (_staged() / "app.db").is_file():
        try:
            pending = json.loads((_staged() / "info.json").read_text())
        except (OSError, ValueError):
            pending = {}
    return {"backups": sorted(items, key=lambda x: x["created"], reverse=True), "pending": pending, "errors": errors}


def prepare_download(user_id: int):
    _create(f".download-{int(user_id)}.zip", images=True)


def download_path(user_id: int) -> Path | None:
    path = _folder() / f".download-{int(user_id)}.zip"
    return path if path.is_file() else None


def _extract(path: Path, work: Path):
    with zipfile.ZipFile(path) as z:
        wanted = [i for i in z.infolist() if i.filename in ("app.db", "provider-key") or IMAGE.fullmatch(i.filename)]
        if not any(i.filename == "app.db" for i in wanted):
            raise ValueError(BROKEN)
        _need(work, sum(i.file_size for i in wanted))
        for item in wanted:
            target = work / item.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(item) as source, target.open("wb") as out:
                shutil.copyfileobj(source, out)


def _make_safe(path: Path):
    with closing(sqlite3.connect(path)) as c:
        _check(c)
        tables = _tables(c)
        if not {"users", "server_settings"} <= tables or not c.execute("SELECT 1 FROM users WHERE is_admin=1").fetchone():
            raise ValueError(BROKEN)
        if "sessions" in tables:
            c.execute("DELETE FROM sessions")
        if "tasks" in tables:
            c.execute("UPDATE tasks SET status='cancelled', finished=? WHERE status IN ('queued','running')", (time.time(),))
        c.commit()
        c.execute("PRAGMA journal_mode=DELETE")


def stage(path: Path, source: str):
    with _lock:
        work = _data() / "restore.part"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(mode=0o700)
        try:
            _extract(path, work)
            _make_safe(work / "app.db")
            (work / "info.json").write_text(json.dumps({"source": source, "created": time.time()}))
            shutil.rmtree(_staged(), ignore_errors=True)
            os.replace(work, _staged())
            errors["restore"] = None
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, sqlite3.DatabaseError) as e:
            raise ValueError(BROKEN) from e
        finally:
            shutil.rmtree(work, ignore_errors=True)


def stage_kept(name: str):
    path = _folder() / name
    if not NAME.fullmatch(name) or not path.is_file():
        raise ValueError("That backup no longer exists.")
    stage(path, name)


async def receive(chunks):
    handle, name = tempfile.mkstemp(dir=_folder(), prefix=".work-", suffix=".zip")
    path = Path(name)
    try:
        with os.fdopen(handle, "wb") as out:
            async for chunk in chunks:
                out.write(chunk)
        await asyncio.to_thread(stage, path, "uploaded file")
    finally:
        path.unlink(missing_ok=True)


def cancel_restore():
    with _lock:
        shutil.rmtree(_staged(), ignore_errors=True)
        errors["restore"] = None


def _database_files() -> list[Path]:
    return [p for p in (Path(f"{db.DB_PATH}{end}") for end in ("", "-wal", "-shm")) if p.exists()]


def _keep_current():
    stamp = f"{datetime.now():%Y-%m-%d-%H%M%S}"
    try:
        _create(f"before-restore-{stamp}.zip")
        _prune("before-restore")
    except sqlite3.OperationalError:
        raise
    except sqlite3.DatabaseError:
        aside = _folder() / f"damaged-{stamp}"
        aside.mkdir(mode=0o700)
        key = _data() / ".provider-key"
        if key.is_file():
            shutil.copy2(key, aside / key.name)
        for p in reversed(_database_files()):
            os.replace(p, aside / p.name)


def apply_pending() -> bool:
    if not _data().exists():
        return False
    try:
        _clean()
        staged = _staged()
        if not (staged / "app.db").is_file():
            return False
        if db.DB_PATH.exists():
            _keep_current()
        for p in (staged / "images").glob("*/*"):
            target = _data() / "images" / p.parent.name / p.name
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(p, target)
        if (staged / "provider-key").is_file():
            (staged / "provider-key").chmod(0o600)
            os.replace(staged / "provider-key", _data() / ".provider-key")
        for end in ("-wal", "-shm"):
            Path(f"{db.DB_PATH}{end}").unlink(missing_ok=True)
        os.replace(staged / "app.db", db.DB_PATH)
        shutil.rmtree(staged, ignore_errors=True)
        errors["restore"] = None
        print("[backups] restored the chosen backup", flush=True)
        return True
    except (OSError, sqlite3.Error) as e:
        errors["restore"] = str(e)[:300]
        print("[backups] could not restore:", e, flush=True)
        return False
