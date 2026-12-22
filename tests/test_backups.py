import contextlib
import io
import os
import sqlite3
import tempfile
import time
import unittest
import zipfile
from collections import namedtuple
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from backend import app as mod
from backend import auth, backups, db

Usage = namedtuple("Usage", "total used free")
NIGHT = datetime(2026, 12, 21, 3, 5)


class BackupTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.data = Path(self.folder.name) / "data"
        path = patch.object(db, "DB_PATH", self.data / "app.db")
        path.start()
        self.addCleanup(self.folder.cleanup)
        self.addCleanup(path.stop)
        backups.errors.update(backup=None, restore=None)
        auth._fails.clear()
        db.init()
        db.run("INSERT INTO users(id,username,pw_hash,is_admin,created) VALUES(1,'a',?,1,0)", auth.hash_password("password"))
        self.token = auth.create_session(1)
        self.title("Old")
        (self.data / ".provider-key").write_text("old key")
        self.image = self.data / "images" / "1" / "abcdefgh.png"
        self.image.parent.mkdir(parents=True)
        self.image.write_bytes(b"picture")

    def title(self, text):
        db.run("DELETE FROM tasks")
        db.run("INSERT INTO tasks(user_id,title,prompt,status,created) VALUES(1,?,'p','running',0)", text)

    def titles(self):
        return [t["title"] for t in db.all("SELECT title FROM tasks")]

    def restart(self):
        with contextlib.redirect_stdout(io.StringIO()):
            done = backups.apply_pending()
        return done

    def read(self, path, sql):
        with tempfile.TemporaryDirectory() as folder, zipfile.ZipFile(path) as z:
            z.extract("app.db", folder)
            with contextlib.closing(sqlite3.connect(Path(folder) / "app.db")) as c:
                return c.execute(sql).fetchall()

    def nightly(self):
        backups.nightly(NIGHT)
        return self.data / "backups" / "nightly-2026-12-21.zip"

    def test_nightly_copy_leaves_out_logins_and_images(self):
        path = self.nightly()
        with zipfile.ZipFile(path) as z:
            self.assertEqual(sorted(z.namelist()), ["app.db", "provider-key"])
        self.assertEqual(self.read(path, "SELECT title FROM tasks"), [("Old",)])
        self.assertEqual(self.read(path, "SELECT * FROM sessions"), [])
        self.assertEqual(len(db.all("SELECT * FROM sessions")), 1)
        self.assertNotIn(self.token.encode(), zipfile.ZipFile(path).read("app.db"))
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.assertEqual([p.name for p in path.parent.iterdir()], [path.name])

    def test_runs_once_a_night_and_keeps_seven(self):
        self.assertFalse(backups.due(NIGHT.replace(hour=2)))
        self.assertTrue(backups.due(NIGHT))
        self.assertTrue(backups.due(NIGHT.replace(hour=20)))
        for day in range(10, 22):
            backups.nightly(NIGHT.replace(day=day))
        self.assertFalse(backups.due(NIGHT))
        names = [b["name"] for b in backups.status()["backups"]]
        self.assertEqual(sorted(names), [f"nightly-2026-12-{d}.zip" for d in range(15, 22)])

    def test_a_damaged_database_never_replaces_good_copies(self):
        good = self.nightly()
        db.DB_PATH.write_bytes(b"garbage" * 1000)
        with self.assertRaises(sqlite3.DatabaseError):
            backups.nightly(NIGHT.replace(day=22))
        self.assertEqual([p.name for p in good.parent.iterdir()], [good.name])

    def test_restore_waits_for_a_restart_and_saves_current_data(self):
        path = self.nightly()
        self.title("New")
        (self.data / ".provider-key").write_text("new key")
        backups.stage_kept(path.name)
        self.assertEqual(self.titles(), ["New"])
        self.assertEqual(backups.status()["pending"]["source"], path.name)

        self.assertTrue(self.restart())
        db.init()
        self.assertEqual(self.titles(), ["Old"])
        self.assertEqual(db.one("SELECT status FROM tasks")["status"], "cancelled")
        self.assertEqual(db.all("SELECT * FROM sessions"), [])
        self.assertEqual((self.data / ".provider-key").read_text(), "old key")
        self.assertTrue(self.image.is_file())
        self.assertIsNone(backups.status()["pending"])
        self.assertFalse(self.restart())

        saved = next(b["name"] for b in backups.status()["backups"] if b["kind"] == "before-restore")
        backups.stage_kept(saved)
        self.assertTrue(self.restart())
        self.assertEqual(self.titles(), ["New"])
        self.assertEqual((self.data / ".provider-key").read_text(), "new key")

    async def test_download_restores_on_an_empty_server(self):
        backups.prepare_download(1)
        content = backups.download_path(1).read_bytes()
        self.title("New")
        self.image.unlink()

        async def chunks():
            for i in range(0, len(content), 1000):
                yield content[i:i + 1000]
        await backups.receive(chunks())
        for p in self.data.glob("app.db*"):
            p.unlink()
        self.assertTrue(self.restart())
        self.assertEqual(self.titles(), ["Old"])
        self.assertEqual(self.image.read_bytes(), b"picture")
        self.assertIsNone(backups.download_path(1))

    def test_restores_over_a_damaged_database(self):
        backups.stage_kept(self.nightly().name)
        db.DB_PATH.write_bytes(b"garbage" * 1000)
        self.assertTrue(self.restart())
        self.assertEqual(self.titles(), ["Old"])
        aside = next((self.data / "backups").glob("damaged-*"))
        self.assertTrue((aside / "app.db").read_bytes().startswith(b"garbage"))

    def test_nothing_changes_when_current_data_cannot_be_saved(self):
        backups.stage_kept(self.nightly().name)
        self.title("New")
        with patch.object(backups.shutil, "disk_usage", return_value=Usage(1, 1, 0)):
            self.assertFalse(self.restart())
        self.assertEqual(self.titles(), ["New"])
        self.assertIn("disk space", backups.status()["errors"]["restore"])
        backups.cancel_restore()
        self.assertFalse(self.restart())
        self.assertEqual((self.titles(), backups.status()["pending"]), (["New"], None))

    def test_bad_files_are_refused(self):
        good = zipfile.ZipFile(self.nightly()).read("app.db")
        no_admin = Path(self.folder.name) / "other.db"
        with contextlib.closing(sqlite3.connect(no_admin)) as c:
            c.executescript("CREATE TABLE users(is_admin); CREATE TABLE server_settings(key); INSERT INTO users VALUES(0);")
        target = Path(self.folder.name) / "bad.zip"
        for entries in (None, {"notes.txt": b"x"}, {"app.db": b"garbage" * 1000}, {"app.db": b""}, {"app.db": good[:len(good) // 2]},
                        {"app.db": good[:-4096] + b"\xff" * 4096},
                        {"app.db": no_admin.read_bytes()}):
            if entries is None:
                target.write_bytes(b"not a zip")
            else:
                with zipfile.ZipFile(target, "w") as z:
                    for name, content in entries.items():
                        z.writestr(name, content)
            with self.assertRaises(ValueError):
                backups.stage(target, "file")
            self.assertIsNone(backups.status()["pending"])
            self.assertFalse((self.data / "restore.part").exists())
        for name in ("../app.db", "nightly-2020-01-01.zip", "nightly-../../x.zip"):
            with self.assertRaises(ValueError):
                backups.stage_kept(name)

    def test_unexpected_paths_in_a_file_are_ignored(self):
        path = self.nightly()
        with zipfile.ZipFile(path, "a") as z:
            for name in ("../../escaped", "images/../../escaped", "images/1/../escaped", "/tmp/escaped", "browser/1.json", "images/1/ok.png"):
                z.writestr(name, "x")
        backups.stage_kept(path.name)
        staged = self.data / "restore"
        self.assertEqual(sorted(str(p.relative_to(staged)) for p in staged.rglob("*") if p.is_file()),
                         ["app.db", "images/1/ok.png", "info.json", "provider-key"])
        self.assertEqual([p for p in Path(self.folder.name).rglob("*escaped*")], [])

    def test_leftovers_are_removed_at_startup(self):
        backups.prepare_download(1)
        (self.data / "backups" / ".work-x").mkdir()
        (self.data / "restore.part").mkdir()
        later = time.time() + 5
        with patch.object(backups.time, "time", return_value=later):
            self.assertFalse(self.restart())
        self.assertEqual(os.listdir(self.data / "backups"), [])
        self.assertFalse((self.data / "restore.part").exists())

    def test_downloads_and_restores_need_the_password_again(self):
        request = SimpleNamespace(cookies={auth.COOKIE: self.token}, client=None)
        user = auth.admin_user(request)

        def refused(status, action, *args):
            with self.assertRaises(HTTPException) as caught:
                action(*args)
            self.assertEqual(caught.exception.status_code, status)
        refused(403, auth.confirmed_admin, request)
        refused(400, mod.confirm_backups, mod.PasswordIn(password="wrong"), request, user)
        refused(403, auth.confirmed_admin, request)
        mod.confirm_backups(mod.PasswordIn(password="password"), request, user)
        self.assertEqual(auth.confirmed_admin(request)["id"], 1)
        self.assertTrue(mod.list_backups(request, user)["confirmed"])
        with patch.object(auth.time, "time", return_value=time.time() + auth.CONFIRM_SECONDS + 1):
            refused(403, auth.confirmed_admin, request)
        db.run("UPDATE users SET is_admin=0")
        refused(403, auth.confirmed_admin, request)


if __name__ == "__main__":
    unittest.main()
