import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from backend import agent, coder, db, devices, imagegen, previews, providers, tasks

PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNG picture").decode()


def say(text):
    return {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}


def use(tool, n=0, **args):
    return {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": f"c{n}", "function": {"name": tool, "arguments": json.dumps(args)}}]},
                         "finish_reason": "tool_calls"}]}


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        for p in (patch.object(db, "DB_PATH", root / "test.db"), patch.object(imagegen, "IMAGE_DIR", root / "images"),
                  patch.object(providers, "stream", self.stream), patch.object(providers, "loaded_context", return_value=None),
                  patch.object(providers, "model_loaded", return_value=None), patch.object(devices, "call", self.call),
                  patch.object(agent, "exact_prompt_tokens", return_value=None), patch.object(agent, "safe_parts", return_value=None)):
            p.start()
            self.addCleanup(p.stop)
        db.init()
        providers._down.clear()
        coder.runs.clear()
        for uid in (1, 2):
            db.run("INSERT INTO users(id,username,pw_hash,created) VALUES(?,?,'x',0)", uid, f"u{uid}")
        self.main = self.connection("main", "http://main/v1", "big")
        self.spare = self.connection("spare", "http://spare/v1", "small")
        self.device = devices.pair(devices.create_pairing(1)["code"], "d", {"shell": "bash"})["device_id"]
        self.requests, self.replies, self.on_call = [], [], None

    def connection(self, name, url, model):
        return db.run("INSERT INTO model_connections(user_id,name,kind,base_url,model) VALUES(1,?,'openai',?,?)", name, url, model)

    async def stream(self, client, connection, body, local, **kwargs):
        self.requests.append((connection["model"], json.loads(json.dumps(body["messages"]))))
        reply = self.replies[min(len(self.requests), len(self.replies)) - 1]
        reply = reply(connection) if callable(reply) else reply
        for item in reply if isinstance(reply, list) else [reply]:
            if isinstance(item, Exception):
                raise item
            yield item

    async def call(self, device, tool, args, **kwargs):
        if self.on_call and tool != "_context":
            self.on_call(tool)
        await asyncio.sleep(0)
        return {"ok": True, "output": "ok", "display": {"context": {"cwd": "/w", "listing": "x"}} if tool == "_context" else {"exit_code": 0, "output": "ok"}}

    def session(self):
        return coder.create(1, self.device, "/w", "auto", {"connection_id": self.main, "model": "big"})

    async def finish(self, s):
        while s["id"] in coder.runs:
            await asyncio.wait_for(coder.runs[s["id"]].task, 5)

    def backup(self):
        db.run("INSERT OR REPLACE INTO user_settings(user_id,data) VALUES(1,?)", {"backup_connection_id": self.spare, "backup_model": "small"})

    def users(self, n):
        return [m["content"] for m in self.requests[n][1] if m["role"] == "user"]


class SteerTest(Base):
    async def test_a_message_arrives_after_the_current_step(self):
        s = self.session()
        self.replies = [use("run_command", command="make"), say("Done with Paper.")]
        self.on_call = lambda tool: self.assertTrue(coder.steer(s, "use Paper, not Spigot"))
        coder.start_turn(s, "build a plugin")
        await self.finish(s)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual([m["role"] for m in self.requests[1][1]][-3:], ["assistant", "tool", "user"])
        self.assertIn("use Paper, not Spigot", self.users(1)[-1])
        self.assertIn("build a plugin", self.users(1)[0])
        part = next(p for p in s["messages"][-1]["parts"] if p["type"] == "user")
        self.assertNotIn("pending", part)
        self.assertEqual(len(s["messages"]), 2)

    async def test_a_message_sent_during_the_last_reply_is_still_answered(self):
        s = self.session()

        def last(connection):
            coder.steer(s, "also add a README")
            return say("All done.")
        self.replies = [last, say("Added it.")]
        coder.start_turn(s, "go")
        await self.finish(s)
        self.assertEqual([m["role"] for m in self.requests[1][1]][-3:], ["user", "assistant", "user"])
        self.assertIn("README", self.users(1)[-1])

    async def test_a_message_that_just_missed_the_end_starts_a_new_turn(self):
        s = self.session()
        self.replies = [say("Done."), say("Second.")]
        loop = coder._loop

        async def late(*args):
            await loop(*args)
            if len(self.requests) == 1:
                coder.steer(s, "one more thing", [])
        with patch.object(coder, "_loop", late):
            coder.start_turn(s, "go")
            await self.finish(s)
        self.assertEqual([m["role"] for m in s["messages"]], ["user", "assistant"] * 2)
        self.assertEqual(s["messages"][2]["content"], "one more thing")
        self.assertFalse(any(p["type"] == "user" for p in s["messages"][1]["parts"]))
        self.assertEqual(len(self.requests), 2)

    async def test_stopping_keeps_the_message_for_next_time(self):
        s = self.session()

        def stop(tool):
            coder.steer(s, "wait, not that")
            coder.stop(s["id"])
        self.replies, self.on_call = [use("run_command", command="x"), say("ok")], stop
        coder.start_turn(s, "go")
        await self.finish(s)
        self.on_call = None
        self.assertTrue(s["messages"][-1]["stopped"])
        self.assertTrue(next(p for p in s["messages"][-1]["parts"] if p["type"] == "user")["held"])
        self.assertFalse(coder.steer(s, "x"))
        coder.start_turn(s, "continue")
        await self.finish(s)
        self.assertIn("wait, not that", json.dumps(self.requests[-1][1]))

    async def test_a_message_answers_a_waiting_question(self):
        s = self.session()
        self.replies = [use("ask_user", question="Which?", options=[{"label": "A"}, {"label": "B"}]), say("ok")]
        coder.start_turn(s, "go")
        for _ in range(200):
            await asyncio.sleep(0.005)
            if s["status"] == "waiting":
                break
        self.assertTrue(coder.steer(s, "neither, use C"))
        await self.finish(s)
        self.assertIn("neither, use C", self.requests[1][1][-1]["content"])
        self.assertFalse(any(p["type"] == "user" for p in s["messages"][-1]["parts"]))

    async def test_a_restart_keeps_unread_messages(self):
        s = self.session()
        db.update("code_sessions", s["id"], status="running", history=[{"role": "user", "content": "go"}],
                  messages=[{"role": "user", "content": "go"}, {"role": "assistant", "parts": [{"type": "user", "text": "note", "pending": True}]}])
        coder.init()
        saved = coder.load(s["id"], 1)
        self.assertIn("note", saved["history"][-1]["content"])
        self.assertTrue(saved["messages"][1]["parts"][0]["held"])

    def test_trimming_keeps_the_request_and_later_messages(self):
        history = [{"role": "user", "content": "ORIGINAL"}]
        for n in range(40):
            history += [{"role": "assistant", "content": "t" * 400, "tool_calls": [{"id": str(n), "function": {"name": "x", "arguments": "{}"}}]},
                        {"role": "tool", "tool_call_id": str(n), "content": "r" * 250}]
            if n == 3:
                history.append({"role": "user", "content": "STEER", "_steer": True, "_sent": 1})
        self.assertTrue(coder._trim(history, 8000))
        self.assertLess(sum(map(coder._size, history)), 8000)
        self.assertIn("ORIGINAL", history[0]["content"])
        self.assertIn("STEER", json.dumps(history))
        self.assertNotEqual(history[1]["role"], "tool")


class ImageTest(Base):
    async def test_images_reach_the_model_but_not_the_database(self):
        s = self.session()
        names = imagegen.save_uploads(1, [PNG])
        self.replies = [say("I see it.")]
        coder.start_turn(s, "what's wrong here", images=names)
        await self.finish(s)
        content = self.requests[0][1][-1]["content"]
        self.assertEqual([p["image_url"]["url"] for p in content if p["type"] == "image_url"], [PNG])
        row = db.one("SELECT * FROM code_sessions WHERE id=?", s["id"])
        self.assertNotIn("base64", json.dumps([row["messages"], row["history"]]))
        self.assertEqual(coder.image_names(s), names)
        self.assertIsNone(imagegen.data_url(2, names[0]))
        imagegen.remove(2, names)
        self.assertTrue(imagegen.path_for(1, names[0]))
        imagegen.remove(1, names)
        self.assertIsNone(imagegen.path_for(1, names[0]))

    async def test_a_model_without_vision_carries_on(self):
        s = self.session()

        def blind(connection):
            if any(isinstance(m["content"], list) and any(p["type"] == "image_url" for p in m["content"]) for m in self.requests[-1][1]):
                return providers.ModelError("API request failed (HTTP 500): image input is not supported", 500)
            return say("I can't see it.")
        self.replies = [blind]
        self.backup()
        coder.start_turn(s, "look", images=imagegen.save_uploads(1, [PNG]))
        await self.finish(s)
        self.assertEqual([m for m, _ in self.requests], ["big", "big"])
        self.assertEqual(s["status"], "idle")
        self.assertIn("can't view images", s["messages"][-1]["parts"][0]["text"])
        coder.start_turn(s, "and now without a picture")
        await self.finish(s)
        self.assertEqual(s["status"], "idle")
        self.assertFalse(any(p["type"] == "notice" for p in s["messages"][-1]["parts"]))

    async def test_bad_uploads_are_refused(self):
        big = "data:image/png;base64," + base64.b64encode(b"x" * (5 * 1024 * 1024 + 1)).decode()
        for bad in ("data:image/svg+xml;base64,AAAA", "https://x/y.png", "data:image/png;base64,***", big, PNG + "\n"):
            with self.assertRaises(ValueError):
                imagegen.save_uploads(1, [PNG, bad])
        self.assertFalse(list(imagegen.IMAGE_DIR.glob("*/*")))


class BackupModelTest(Base):
    async def test_a_coding_session_moves_to_the_backup(self):
        self.backup()
        s = self.session()
        self.replies = [use("run_command", command="x"), httpx.ConnectError("off"), say("finished")]
        coder.start_turn(s, "go")
        await self.finish(s)
        self.assertEqual([m for m, _ in self.requests], ["big", "big", "small"])
        self.assertIn('Your model is \\"small\\"', json.dumps(self.requests[2][1]))
        self.assertEqual(s["messages"][-1]["model"], "small")
        self.assertIn("big couldn't be reached", json.dumps(s["messages"][-1]["parts"]))
        coder.start_turn(s, "again")
        await self.finish(s)
        self.assertEqual([m for m, _ in self.requests][3:], ["small"])
        providers._down.clear()
        coder.start_turn(s, "back")
        await self.finish(s)
        self.assertEqual(self.requests[-1][0], "big")

    async def run_chat(self, **extra):
        events = []

        async def on_event(kind, payload):
            events.append((kind, payload if isinstance(payload, str) else None))
        main = providers.get(self.main, 1)
        history = [{"role": "system", "content": agent.system_prompt({}, web=False, mcp_on=False, task_mode=False, budget=3, model_name="big")}, {"role": "user", "content": "hi"}]
        result = await agent.run_agent(history, settings={}, web=False, think=False, use_mcp=False, budget=3, on_event=on_event, connection=main,
                                       **{"backup": providers.backup_connection(1, main), **extra})
        return result, events

    async def test_a_chat_moves_to_the_backup(self):
        self.backup()
        self.replies = [providers.ModelError("API request failed (HTTP 503): busy", 503), say("hello")]
        result, events = await self.run_chat()
        self.assertEqual((result["content"], result["model"]), ("hello", "small"))
        self.assertIn(("model", "small"), events)
        self.assertIn("HTTP 503", result["steps"][0]["text"])
        self.assertIn('Your current model is "small"', self.requests[1][1][0]["content"])

    async def test_when_the_backup_must_not_step_in(self):
        self.replies = [httpx.ConnectError("off")]
        with self.assertRaises(httpx.ConnectError):
            await self.run_chat()
        self.backup()
        for failure in ([say("half an answ"), httpx.TransportError("cut")], providers.ModelError("API request failed (HTTP 400): bad temperature", 400),
                        RuntimeError("something else")):
            self.requests.clear()
            self.replies = [failure]
            with self.assertRaises((RuntimeError, httpx.TransportError)):
                await self.run_chat()
            self.assertEqual([m for m, _ in self.requests], ["big"])
        self.requests.clear()
        self.replies = [httpx.ConnectError("off")]
        with self.assertRaises(httpx.ConnectError):
            await self.run_chat()
        self.assertEqual([m for m, _ in self.requests], ["big", "small"])

    async def test_choosing_the_backup(self):
        self.assertIsNone(providers.backup_connection(1, providers.get(self.main, 1)))
        self.backup()
        self.assertEqual(providers.backup_connection(1, providers.get(self.main, 1))["model"], "small")
        self.assertIsNone(providers.backup_connection(1, providers.get(self.spare, 1)))
        self.assertIsNone(providers.backup_connection(2, None))
        db.run("DELETE FROM model_connections WHERE id=?", self.spare)
        self.assertIsNone(providers.backup_connection(1, providers.get(self.main, 1)))
        self.assertTrue(providers.unavailable(providers.ModelError("API request failed (HTTP 400): Failed to load model", 400)))
        self.assertEqual(tasks.user_settings(2)["backup_model"], "")


class VersionTest(Base):
    async def test_versions_are_kept_per_page_and_deleted_with_the_session(self):
        s = self.session()
        page = {"path": "index.html", "code": "v0", "missing": [], "web": False}
        first = previews.remember(s["id"], page)
        self.assertEqual(previews.remember(s["id"], page)["versions"], first["versions"])
        for n in range(1, 20):
            latest = previews.remember(s["id"], {**page, "code": f"v{n}"})
        previews.remember(s["id"], {**page, "path": "other.html"})
        self.assertEqual(len(latest["versions"]), previews.VERSIONS_PER_PAGE)
        self.assertEqual(latest["versions"][-1]["id"], latest["version"])
        self.assertEqual(previews.saved(s["id"], latest["version"])["code"], "v19")
        self.assertIsNone(previews.saved("someone-else", latest["version"]))
        large = previews.remember(s["id"], {**page, "code": "x" * (previews.MAX_SAVED_CHARS + 1)})
        self.assertIsNone(large["version"])
        self.assertIsNone(previews.remember("gone", page)["version"])
        db.run("DELETE FROM code_sessions WHERE id=?", s["id"])
        self.assertEqual(db.all("SELECT id FROM code_previews"), [])

    async def test_a_finished_turn_saves_its_page(self):
        s = self.session()
        self.replies = [use("write_file", path="index.html", content="<html>"), say("done")]

        async def build(device, cwd, path):
            return {"path": path, "code": "<html>", "missing": [], "web": False}
        with patch.object(previews, "build", build):
            coder.start_turn(s, "make a page")
            await self.finish(s)
            await asyncio.gather(*coder._captures)
        self.assertEqual([r["path"] for r in db.all("SELECT path FROM code_previews")], ["index.html"])

    def test_which_page_a_turn_changed(self):
        wrote = lambda *paths: {"role": "assistant", "parts": [{"type": "tool", "tool": "write_file", "status": "done", "path": p} for p in paths]}
        self.assertEqual(previews.page_for([wrote("a.html"), {"role": "user", "content": "x"}, wrote("s.css")]), "a.html")
        self.assertEqual(previews.page_for([wrote("a.html", "b.html", "s.css")]), "b.html")
        self.assertIsNone(previews.page_for([wrote("a.html"), wrote("x.py")]))
        self.assertIsNone(previews.page_for([]))


if __name__ == "__main__":
    unittest.main()
