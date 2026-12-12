import asyncio
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent"))
import encore_agent  # noqa: E402
from backend import coder, db, devices, providers  # noqa: E402


class AgentToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)
        self.tools = encore_agent.Tools({"roots": [self.root]})
        Path(self.root, "src").mkdir()
        Path(self.root, "src", "app.py").write_text("def greet(name):\n    return 'hi ' + name\n\nprint(greet('x'))\n")
        Path(self.root, "node_modules").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_paths_are_confined_to_roots(self):
        with self.assertRaises(encore_agent.ToolError):
            self.tools.read_file({"path": "/etc/hostname"}, self.root)
        with self.assertRaises(encore_agent.ToolError):
            self.tools.read_file({"path": "../../etc/passwd"}, self.root)
        os.symlink("/etc", os.path.join(self.root, "escape"))
        with self.assertRaises(encore_agent.ToolError):
            self.tools.list_dir({"path": "escape"}, self.root)

    def test_read_list_search_find(self):
        out, d = self.tools.read_file({"path": "src/app.py"}, self.root)
        self.assertIn("1| def greet(name):", out)
        self.assertEqual(d["total"], 4)
        out, _ = self.tools.read_file({"path": "src/app.py", "offset": 2, "limit": 1}, self.root)
        self.assertIn("2|     return", out)
        self.assertIn("offset=3", out)
        out, _ = self.tools.list_dir({}, self.root)
        self.assertIn("src/", out)
        self.assertIn("node_modules/  (skipped)", out)
        self.tools.rg = None   # exercise the pure-Python search
        out, d = self.tools.search({"pattern": "greet"}, self.root)
        self.assertEqual(d["count"], 2)
        self.assertIn("src/app.py:1:", out)
        out, d = self.tools.find_files({"pattern": "*.py"}, self.root)
        self.assertEqual(out.strip(), "src/app.py")

    def test_edit_and_write_with_diffs(self):
        out, d = self.tools.edit_file({"path": "src/app.py", "old_text": "'hi '", "new_text": "'hello '"}, self.root)
        self.assertEqual((d["added"], d["removed"]), (1, 1))
        self.assertIn("hello", Path(self.root, "src/app.py").read_text())
        with self.assertRaises(encore_agent.ToolError):
            self.tools.edit_file({"path": "src/app.py", "old_text": "missing", "new_text": "x"}, self.root)
        Path(self.root, "dup.txt").write_text("a\na\n")
        with self.assertRaisesRegex(encore_agent.ToolError, "lines 1, 2"):
            self.tools.edit_file({"path": "dup.txt", "old_text": "a", "new_text": "b"}, self.root)
        self.tools.edit_file({"path": "dup.txt", "old_text": "a", "new_text": "b", "replace_all": True}, self.root)
        self.assertEqual(Path(self.root, "dup.txt").read_text(), "b\nb\n")
        Path(self.root, "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
        self.tools.edit_file({"path": "crlf.txt", "old_text": "one\ntwo", "new_text": "1\n2"}, self.root)
        self.assertEqual(Path(self.root, "crlf.txt").read_bytes(), b"1\r\n2\r\n")
        out, d = self.tools.write_file({"path": "new/dir/file.txt", "content": "x\n"}, self.root)
        self.assertTrue(d["created"])
        self.assertTrue(Path(self.root, "new/dir/file.txt").is_file())

    @unittest.skipIf(os.name == "nt", "POSIX shell")
    def test_run_command_streams_and_times_out(self):
        chunks = []
        out, d = self.tools.run_command({"command": "echo one; echo two >&2; exit 3"}, self.root, progress=chunks.append, cancel=[])
        self.assertEqual(d["exit_code"], 3)
        self.assertIn("one", out)
        self.assertIn("two", out)
        out, d = self.tools.run_command({"command": "sleep 5", "timeout": 1}, self.root, cancel=[])
        self.assertTrue(d["timed_out"])
        cancel = []
        t = threading.Timer(0.5, lambda: cancel[0]())
        t.start()
        out, d = self.tools.run_command({"command": "sleep 10"}, self.root, cancel=cancel)
        self.assertLess(d["secs"], 5)

    def test_read_only_blocks_changes(self):
        tools = encore_agent.Tools({"roots": [self.root], "read_only": True})
        for name, args in (("write_file", {"path": "a", "content": ""}), ("run_command", {"command": "true"}),
                           ("edit_file", {"path": "src/app.py", "old_text": "hi", "new_text": "yo"})):
            with self.assertRaises(encore_agent.ToolError):
                getattr(tools, name)(args, self.root)


class BusAndSessionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dbpatch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.dbpatch.start()
        db.init()
        db.run("INSERT INTO users(id,username,pw_hash,created) VALUES(1,'u','x',0)")
        devices.links.clear()
        coder.runs.clear()

    def tearDown(self):
        self.dbpatch.stop()
        self.tmp.cleanup()

    async def test_pairing_is_single_use(self):
        code = devices.create_pairing(1)["code"]
        res = devices.pair(code.lower().replace("-", " "), "", {"hostname": "box", "roots": ["/x"], "junk": "y" * 10})
        self.assertTrue(res["token"].startswith("enc_"))
        self.assertEqual(res["name"], "box")
        with self.assertRaises(ValueError):
            devices.pair(code, "", {})
        self.assertNotIn("junk", db.one("SELECT info FROM devices")["info"])

    async def test_call_roundtrip_and_redelivery(self):
        did = devices.pair(devices.create_pairing(1)["code"], "d", {})["device_id"]
        device = db.one("SELECT * FROM devices WHERE id=?", did)
        devices.link(did).seen = __import__("time").time()
        task = asyncio.create_task(devices.call(did, "read_file", {"path": "a"}, cwd="/w", timeout=10))
        cmds = await devices.poll(device, [], {"version": "1"})
        self.assertEqual(cmds[0]["tool"], "read_file")
        self.assertEqual(cmds[0]["cwd"], "/w")
        devices.link(did).pending[cmds[0]["id"]].delivered -= 60   # pretend the delivery was lost
        again = await devices.poll(device, [], None)
        self.assertEqual(again[0]["id"], cmds[0]["id"])
        self.assertTrue(devices.deliver_result(device, {"id": cmds[0]["id"], "ok": True, "output": "hi", "display": {}}))
        self.assertEqual((await task)["output"], "hi")

    async def test_session_turn_with_tool_call_and_approval(self):
        did = devices.pair(devices.create_pairing(1)["code"], "d", {"shell": "bash"})["device_id"]
        device = db.one("SELECT * FROM devices WHERE id=?", did)
        cid = db.run("INSERT INTO model_connections(user_id,name,kind,base_url,model) VALUES(1,'fake','openai','http://x/v1','m')")
        rounds = []

        async def fake_stream(client, connection, body, local, **kwargs):
            rounds.append(body)
            if len(rounds) == 1:
                yield {"choices": [{"delta": {"content": "Running it."}}]}
                yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "run_command", "arguments": '{"command": "make test"}'}}]}, "finish_reason": "tool_calls"}]}
            else:
                yield {"choices": [{"delta": {"content": "All tests pass."}, "finish_reason": "stop"}]}

        async def agent_loop():
            while True:
                for cmd in await devices.poll(device, [], None):
                    out = {"_context": ("{}", {"context": {"cwd": "/w", "listing": "x"}})}.get(cmd["tool"], ("ok\n[exit code 0]", {"exit_code": 0, "output": "ok", "secs": 0.1}))
                    devices.deliver_result(device, {"id": cmd["id"], "ok": True, "output": out[0], "display": out[1]})

        bot = asyncio.create_task(agent_loop())
        await asyncio.sleep(0)
        with patch.object(providers, "stream", fake_stream), patch.object(providers, "loaded_context", return_value=None):
            s = coder.create(1, did, "/w", "edits", {"connection_id": cid, "model": "m"})
            q, snap = coder.subscribe(s["id"], 1)
            run = coder.start_turn(s, "run the tests")
            for _ in range(200):
                await asyncio.sleep(0.01)
                if s["status"] == "waiting":
                    break
            self.assertEqual(s["status"], "waiting")
            step = next(p for p in s["messages"][-1]["parts"] if p["type"] == "tool")
            self.assertTrue(coder.decide(s["id"], step["id"], True))
            await asyncio.wait_for(run.task, 5)
        bot.cancel()
        saved = db.one("SELECT * FROM code_sessions WHERE id=?", s["id"])
        self.assertEqual(saved["status"], "idle")
        parts = saved["messages"][-1]["parts"]
        self.assertEqual([p["type"] for p in parts], ["text", "tool", "text"])
        self.assertEqual(parts[1]["status"], "done")
        self.assertEqual(parts[1]["output"], "ok")
        self.assertEqual(saved["history"][-1]["role"], "tool")
        self.assertIn("make test", json.dumps(rounds[1]["messages"]))
        self.assertIn("Working directory: /w", rounds[0]["messages"][0]["content"])
        events = [json.loads(q.get_nowait()[6:]) for _ in range(q.qsize())]
        text = {}
        for ev in events:   # replay the stream the way the dashboard does
            if ev["t"] == "part" and ev["part"]["type"] == "text":
                text[(ev["i"], ev["p"])] = ev["part"]["text"]
            elif ev["t"] == "delta":
                text[(ev["i"], ev["p"])] += ev["d"]
        self.assertEqual(sorted(text.values()), ["All tests pass.", "Running it."])

    async def test_session_uses_connected_apps(self):
        """With Apps on, MCP tools are offered to the agent and run through the MCP connection."""
        from types import SimpleNamespace
        from mcp import types as mt
        from backend.mcp_manager import manager as mcp
        did = devices.pair(devices.create_pairing(1)["code"], "d", {"shell": "bash"})["device_id"]
        cid = db.run("INSERT INTO model_connections(user_id,name,kind,base_url,model) VALUES(1,'fake','openai','http://x/v1','m')")
        called = []

        async def call_tool(name, args, **kw):
            called.append((name, args))
            return mt.CallToolResult(content=[mt.TextContent(type="text", text=f"{name} done")])
        conn = SimpleNamespace(cfg={"name": "Tracker"}, status="connected", session=SimpleNamespace(call_tool=call_tool), tools=[
            mt.Tool(name="list_issues", inputSchema={"type": "object"}, annotations=mt.ToolAnnotations(readOnlyHint=True)),
            mt.Tool(name="close_issue", inputSchema={"type": "object"})])
        rounds = []

        async def fake_stream(client, connection, body, local, **kwargs):
            rounds.append(body)
            if len(rounds) == 1:
                yield {"choices": [{"delta": {"tool_calls": [
                    {"index": 0, "id": "c1", "function": {"name": "tracker__list_issues", "arguments": "{}"}},
                    {"index": 1, "id": "c2", "function": {"name": "tracker__close_issue", "arguments": '{"id": 7}'}}]}, "finish_reason": "tool_calls"}]}
            else:
                yield {"choices": [{"delta": {"content": "Done."}, "finish_reason": "stop"}]}

        with patch.dict(mcp.conns, {99: conn}), patch.object(providers, "stream", fake_stream), \
                patch.object(providers, "loaded_context", return_value=None):
            opts = {"connection_id": cid, "model": "m", "mcp": True, "snapshot": {"cwd": "/w", "listing": "x"}}
            s = coder.create(1, did, "/w", "edits", opts)
            run = coder.start_turn(s, "close issue 7")
            for _ in range(200):
                await asyncio.sleep(0.01)
                if s["status"] == "waiting":
                    break
            self.assertEqual(s["status"], "waiting")    # the read-only tool ran; the other one waits for approval
            self.assertEqual(called, [("list_issues", {})])
            step = [p for p in s["messages"][-1]["parts"] if p["type"] == "tool"][1]
            self.assertEqual((step["server"], step["app_tool"], step["status"]), ("Tracker", "close_issue", "approval"))
            self.assertTrue(coder.decide(s["id"], step["id"], True))
            await asyncio.wait_for(run.task, 5)
            self.assertEqual(called[-1], ("close_issue", {"id": 7}))
            names = [t["function"]["name"] for t in rounds[0]["tools"]]
            self.assertIn("tracker__list_issues", names)
            self.assertIn("connected apps", rounds[0]["messages"][0]["content"])
            self.assertIn("close_issue done", json.dumps(rounds[1]["messages"]))
            # Read-only sessions only get the tools that say they only read; sessions with Apps off get none.
            ro = [t["function"]["name"] for t in coder.tool_specs("read_only", False, coder.app_tools({"mcp": True}))]
            self.assertIn("tracker__list_issues", ro)
            self.assertNotIn("tracker__close_issue", ro)
            self.assertFalse([n for n in (t["function"]["name"] for t in coder.tool_specs("auto", False, coder.app_tools({}))) if "__" in n])

    async def test_repeating_the_same_call_is_warned_then_stopped(self):
        did = devices.pair(devices.create_pairing(1)["code"], "d", {"shell": "bash"})["device_id"]
        device = db.one("SELECT * FROM devices WHERE id=?", did)
        cid = db.run("INSERT INTO model_connections(user_id,name,kind,base_url,model) VALUES(1,'fake','openai','http://x/v1','m')")
        rounds = []

        async def fake_stream(client, connection, body, local, **kwargs):
            rounds.append(body)
            if "tools" in body:     # a model stuck checking the same thing forever
                yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": f"c{len(rounds)}", "function": {
                    "name": "run_command", "arguments": '{"command": "systemctl status app"}'}}]}, "finish_reason": "tool_calls"}]}
            else:
                yield {"choices": [{"delta": {"content": "It never came up; here's what I found."}, "finish_reason": "stop"}]}

        async def agent_loop():
            while True:
                for cmd in await devices.poll(device, [], None):
                    out = {"_context": ("{}", {"context": {"cwd": "/w", "listing": "x"}})}.get(cmd["tool"], ("inactive\n[exit code 3]", {"exit_code": 3, "output": "inactive", "secs": 0.1}))
                    devices.deliver_result(device, {"id": cmd["id"], "ok": True, "output": out[0], "display": out[1]})

        bot = asyncio.create_task(agent_loop())
        await asyncio.sleep(0)
        with patch.object(providers, "stream", fake_stream), patch.object(providers, "loaded_context", return_value=None):
            s = coder.create(1, did, "/w", "auto", {"connection_id": cid, "model": "m"})
            run = coder.start_turn(s, "start the app")
            await asyncio.wait_for(run.task, 10)
        bot.cancel()
        self.assertEqual(len(rounds), coder.REPEAT_STOP + 1)     # five calls, then one round with no tools
        self.assertNotIn("tools", rounds[-1])
        results = [m["content"] for m in s["history"] if m["role"] == "tool"]
        self.assertIn("exact call 3 times", results[2])
        self.assertNotIn("exact call", results[1])
        self.assertIn("tools are switched off", results[-1])
        self.assertTrue(any(p["type"] == "notice" and "repeating" in p["text"] for p in s["messages"][-1]["parts"]))

    def test_rerunning_a_call_whose_result_changed_is_not_a_repeat(self):
        repeats, call = {}, {"function": {"name": "run_command", "arguments": '{"command": "make test"}'}}
        self.assertEqual([coder._count_repeat(repeats, call, f"{n} failing") for n in (3, 2, 1, 0)], [1, 1, 1, 1])
        same = {"function": {"name": "run_command", "arguments": '{ "command":"make test" }'}}   # spacing doesn't matter
        self.assertEqual(coder._count_repeat(repeats, same, "0 failing"), 2)

    async def test_repair_history_after_stop(self):
        h = [{"role": "user", "content": "x"}, {"role": "assistant", "content": "", "tool_calls": [{"id": "a"}, {"id": "b"}]},
             {"role": "tool", "tool_call_id": "a", "content": "ok"}]
        coder._repair_history(h)
        self.assertEqual([m.get("tool_call_id") for m in h if m["role"] == "tool"], ["a", "b"])

    def test_runtime_endpoints_run_on_the_event_loop(self):
        """Sync endpoints run in a thread pool, where futures, tasks and SSE queues can't be touched safely."""
        import inspect
        from backend import app as app_module
        for name in ("agent_poll", "agent_result", "agent_progress", "new_code_session", "code_message", "patch_code_session",
                     "stop_code_session", "decide_code_step", "delete_code_session", "delete_device", "browse_device", "code_events"):
            self.assertTrue(inspect.iscoroutinefunction(getattr(app_module, name)), name)

    def test_modes(self):
        self.assertTrue(coder.needs_approval("ask", "edit_file"))
        self.assertFalse(coder.needs_approval("edits", "edit_file"))
        self.assertTrue(coder.needs_approval("edits", "run_command"))
        self.assertFalse(coder.needs_approval("auto", "run_command"))
        names = {t["function"]["name"] for t in coder.tool_specs("read_only", False)}
        self.assertFalse(names & {"write_file", "edit_file", "run_command"})


if __name__ == "__main__":
    unittest.main()
