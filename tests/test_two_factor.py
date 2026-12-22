import base64
import contextlib
import hashlib
import io
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from backend import app as mod
from backend import auth, db, qr, twofactor

PASSWORD = "correct horse"


def request(token=None, ip="10.0.0.2"):
    return SimpleNamespace(client=SimpleNamespace(host=ip), cookies={auth.COOKIE: token} if token else {})


class CodeTest(unittest.TestCase):
    def test_codes_match_the_standard(self):
        secret = base64.b32encode(b"12345678901234567890").decode()
        for seconds, code in ((59, "287082"), (1111111109, "081804"), (2000000000, "279037")):
            self.assertEqual(twofactor._code(secret, seconds // 30), code)

    def test_qr_code_is_unchanged(self):
        rows = qr.rows("otpauth://totp/Encore:carter?secret=ABCDEFGH234567ZYABCDEFGH234567ZY&issuer=Encore")
        self.assertEqual((len(rows), {len(r) for r in rows}), (41, {41}))
        self.assertEqual(hashlib.sha256("".join(rows).encode()).hexdigest()[:16], "dae02a6928acd53e")
        with self.assertRaises(ValueError):
            qr.rows("x" * (qr.CAPACITY + 1))


class TwoFactorTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.clock = 1_800_000_000
        for p in (patch.object(db, "DB_PATH", Path(self.folder.name) / "app.db"),
                  patch.object(twofactor.provider_keys, "encrypt", lambda v: "x:" + v[::-1]),
                  patch.object(twofactor.provider_keys, "decrypt", lambda v: v[2:][::-1]),
                  patch.object(twofactor.time, "time", lambda: self.clock)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.folder.cleanup)
        auth._fails.clear()
        db.init()
        for uid, name in ((1, "carter"), (2, "sam")):
            db.run("INSERT INTO users(id,username,pw_hash,is_admin,created) VALUES(?,?,?,?,0)", uid, name, auth.hash_password(PASSWORD), int(uid == 1))
        self.user = {"id": 1, "username": "carter", "is_admin": 1}

    def code(self, secret):
        return twofactor._code(secret, self.clock // 30)

    def turn_on(self):
        self.token = auth.create_session(1)
        setup = mod.two_factor_start(mod.PasswordIn(password=PASSWORD), self.user)
        codes = mod.two_factor_enable(mod.CodeIn(code=self.code(setup["secret"])), request(self.token), self.user)["codes"]
        self.clock += 30
        return setup["secret"], codes

    def login(self, code="", password=PASSWORD, ip="10.0.0.2"):
        response = MagicMock()
        result = mod.login(mod.LoginIn(username="carter", password=password, code=code), request(ip=ip), response)
        return result, response.set_cookie.called

    def fails(self, status, action, *args, **kwargs):
        with self.assertRaises(HTTPException) as caught:
            action(*args, **kwargs)
        self.assertEqual(caught.exception.status_code, status)

    def test_login_is_unchanged_until_setup_is_finished(self):
        mod.two_factor_start(mod.PasswordIn(password=PASSWORD), self.user)
        self.assertEqual(self.login(), ({"ok": True}, True))
        self.fails(400, mod.two_factor_enable, mod.CodeIn(code="000000"), request(), self.user)
        self.assertFalse(twofactor.is_on(1))

    def test_login_needs_a_fresh_code(self):
        secret, _ = self.turn_on()
        self.assertEqual(self.login(), ({"ok": False, "needs_code": True}, False))
        self.fails(401, self.login, self.code(secret), password="wrong")
        self.assertEqual(self.login(self.code(secret)), ({"ok": True}, True))
        self.fails(401, self.login, self.code(secret))
        self.clock += 300
        self.fails(401, self.login, twofactor._code(secret, self.clock // 30 - 3))
        spaced = self.code(secret)
        self.assertEqual(self.login(f" {spaced[:3]} {spaced[3:]}")[1], True)

    def test_turning_it_on_logs_out_other_devices(self):
        other = auth.create_session(1)
        self.turn_on()
        left = [r["token"] for r in db.all("SELECT token FROM sessions WHERE user_id=1")]
        self.assertEqual((other in left, self.token in left), (False, True))

    def test_secrets_and_recovery_codes_are_not_stored_as_text(self):
        secret, codes = self.turn_on()
        stored = str(db.all("SELECT * FROM two_factor")) + str(db.all("SELECT * FROM recovery_codes"))
        for text in (secret, codes[0], codes[0].replace("-", "")):
            self.assertNotIn(text, stored)

    def test_recovery_codes_work_once(self):
        _, codes = self.turn_on()
        self.assertEqual(len(set(codes)), twofactor.RECOVERY_CODES)
        self.assertTrue(self.login(codes[0].upper())[1])
        self.fails(401, self.login, codes[0])
        self.assertEqual(twofactor.status(1), {"enabled": True, "codes_left": twofactor.RECOVERY_CODES - 1})

    def test_recovery_codes_work_when_the_key_is_lost(self):
        secret, codes = self.turn_on()
        with patch.object(twofactor.provider_keys, "decrypt", side_effect=ValueError("lost")):
            self.fails(401, self.login, self.code(secret))
            self.assertTrue(self.login(codes[0])[1])

    def test_guessing_codes_is_limited_across_addresses(self):
        secret, _ = self.turn_on()
        for n in range(8):
            self.fails(401, self.login, "abc", ip=f"10.1.0.{n}")
        self.fails(429, self.login, self.code(secret), ip="10.2.0.1")

    def test_turning_off_and_new_codes_need_password_and_code(self):
        secret, codes = self.turn_on()
        for action in (mod.two_factor_disable, mod.two_factor_codes):
            self.fails(400, action, mod.PasswordAndCode(password="wrong", code=self.code(secret)), self.user)
            self.fails(400, action, mod.PasswordAndCode(password=PASSWORD, code="000000"), self.user)
        fresh = mod.two_factor_codes(mod.PasswordAndCode(password=PASSWORD, code=self.code(secret)), self.user)["codes"]
        self.fails(401, self.login, codes[0])
        self.fails(400, mod.two_factor_start, mod.PasswordIn(password=PASSWORD), self.user)
        mod.two_factor_disable(mod.PasswordAndCode(password=PASSWORD, code=fresh[0]), self.user)
        self.assertEqual(self.login(), ({"ok": True}, True))
        self.assertEqual(twofactor.status(1), {"enabled": False, "codes_left": 0})

    def test_admins_and_the_command_line_can_turn_it_off(self):
        self.turn_on()
        self.fails(400, mod.reset_two_factor, 1, self.user)
        self.fails(404, mod.reset_two_factor, 9, self.user)
        self.assertEqual([u["two_factor"] for u in mod.list_users(self.user)], [1, 0])
        mod.reset_two_factor(1, {"id": 2, "username": "sam"})
        self.assertFalse(twofactor.is_on(1))
        self.turn_on()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual([twofactor.main(a) for a in ([], ["off", "nobody"], ["off", "carter"])], [2, 1, 0])
        self.assertFalse(twofactor.is_on(1))

    def test_long_names_still_fit_the_qr_code(self):
        for name in ("x" * 40, "é" * 40, "漢" * 40):
            self.assertEqual(len(twofactor.begin(2, name)["qr"]), 41)


if __name__ == "__main__":
    unittest.main()
