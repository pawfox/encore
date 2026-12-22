import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from backend import app as mod
from backend import auth, db


def request(token=None, agent="Firefox/1", ip="10.0.0.2"):
    return SimpleNamespace(client=SimpleNamespace(host=ip), headers={"user-agent": agent}, cookies={auth.COOKIE: token} if token else {})


class SessionTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        path = patch.object(db, "DB_PATH", Path(folder.name) / "app.db")
        path.start()
        self.addCleanup(folder.cleanup)
        self.addCleanup(path.stop)
        db.init()
        for uid in (1, 2):
            db.run("INSERT INTO users(id,username,pw_hash,is_admin,created) VALUES(?,?,'x',0,0)", uid, f"u{uid}")
        self.user = {"id": 1}

    def test_lists_only_your_own_logins_without_their_tokens(self):
        mine, phone, theirs = auth.create_session(1, request()), auth.create_session(1, request(agent="iPhone", ip="10.0.0.9")), auth.create_session(2)
        rows = mod.list_sessions(request(mine), self.user)
        self.assertEqual([(r["agent"], r["ip"], r["current"]) for r in rows], [("Firefox/1", "10.0.0.2", True), ("iPhone", "10.0.0.9", False)])
        for token in (mine, phone, theirs):
            self.assertNotIn(token, str(rows))

    def test_logging_out_one_device(self):
        mine, phone, theirs = auth.create_session(1), auth.create_session(1), auth.create_session(2)
        for sid in (auth.session_id(theirs), phone, "é"):
            with self.assertRaises(HTTPException) as caught:
                mod.end_session(sid, self.user)
            self.assertEqual(caught.exception.status_code, 404)
        mod.end_session(auth.session_id(phone), self.user)
        self.assertEqual([bool(auth.user_from_request(request(t))) for t in (mine, phone, theirs)], [True, False, True])

    def test_logging_out_all_others(self):
        mine, phone, theirs = auth.create_session(1), auth.create_session(1), auth.create_session(2)
        mod.end_other_sessions(request(mine), self.user)
        self.assertEqual([bool(auth.user_from_request(request(t))) for t in (mine, phone, theirs)], [True, False, True])

    def test_last_use_is_saved_now_and_then(self):
        token = auth.create_session(1, request())
        start = db.one("SELECT last_seen FROM sessions")["last_seen"]
        self.assertEqual(set(auth.user_from_request(request(token, ip="10.0.0.5"))), {"id", "username", "is_admin"})
        self.assertEqual(db.one("SELECT ip FROM sessions")["ip"], "10.0.0.2")
        with patch.object(auth.time, "time", return_value=start + auth.SEEN_SECONDS + 1):
            auth.user_from_request(request(token, ip="10.0.0.5"))
        row = db.one("SELECT ip,last_seen FROM sessions")
        self.assertEqual((row["ip"], row["last_seen"] > start), ("10.0.0.5", True))

    def test_logins_from_before_the_update_still_work(self):
        db.run("DROP TABLE sessions")
        db.run("CREATE TABLE sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created REAL NOT NULL, expires REAL NOT NULL)")
        db.run("INSERT INTO sessions VALUES('old',1,5,?)", time.time() + 99)
        db.init()
        self.assertEqual(mod.list_sessions(request("old"), self.user)[0]["last_seen"], 5)
        self.assertEqual(auth.user_from_request(request("old"))["id"], 1)


if __name__ == "__main__":
    unittest.main()
