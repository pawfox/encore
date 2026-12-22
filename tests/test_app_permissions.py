import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from backend import agent, approvals, coder, db, permissions, tasks, toolbox
from backend import app as mod
from backend.mcp_manager import Manager
from backend.mcp_manager import manager as mcp

PARAMS = {"type": "object", "properties": {"id": {"type": "string"}}}


def tool(name, description="d", schema=None, **hints):
    return NS(name=name, description=description, inputSchema=schema or PARAMS, annotations=NS(**hints) if hints else None)


def connection(name, tools, called=None, **cfg):
    async def call_tool(tool_name, args, **kwargs):
        if called is not None:
            called.append((tool_name, args))
        return NS(content=[NS(type="text", text=f"{tool_name} done")])
    return NS(cfg={"name": name, **cfg}, tools=tools, status="connected", session=NS(call_tool=call_tool))


def scripted(replies, rounds):
    async def stream(client, connection, body, local, **kwargs):
        rounds.append(json.loads(json.dumps(body)))
        reply = replies[min(len(rounds), len(replies)) - 1]
        if isinstance(reply, str):
            yield {"choices": [{"delta": {"content": reply}, "finish_reason": "stop"}]}
            return
        yield {"choices": [{"delta": {"tool_calls": [{"index": n, "id": f"c{len(rounds)}_{n}", "function": {
            "name": name, "arguments": json.dumps(args)}} for n, (name, args) in enumerate(reply)]}, "finish_reason": "tool_calls"}]}
    return stream


async def run(replies, conns, *, budget=6, **kwargs):
    rounds = []
    with patch.object(mcp, "conns", conns), patch.object(agent.providers, "stream", scripted(replies, rounds)):
        msg = await agent.run_agent([{"role": "system", "content": "x"}, {"role": "user", "content": "go"}], settings={},
                                    web=False, think=False, use_mcp=True, budget=budget, **kwargs)
    return msg, rounds


def results(rounds):
    return [m["content"] for m in rounds[-1]["messages"] if m["role"] == "tool"]


class RiskTest(unittest.TestCase):
    def assertRisk(self, expected, name, args=None, **hints):
        self.assertEqual(permissions.risk(tool(name, **hints), args), expected, f"{name} {args}")

    def test_everyday_tools_run(self):
        for name in ("list_servers", "get_recent_logs", "read_file", "create_backup", "write_file", "start_server",
                     "unsuspend_server", "add_comment", "update_schedule", "trelloReadBoard", "list_deleted_items",
                     "get_password_policy", "resolve-library-id", "create_database"):
            self.assertRisk(None, name)

    def test_destructive_tools_ask(self):
        for name in ("delete_server", "deleteFile", "kill_server", "reinstall_server", "restore_backup", "stop_server",
                     "restart_server", "rotate_database_password", "suspend_server", "search_and_delete"):
            self.assertRisk("destructive", name)

    def test_outgoing_and_access_tools_ask(self):
        self.assertRisk("outgoing", "send_email")
        self.assertRisk("outgoing", "merge_pull_request")
        self.assertRisk("outgoing", "post_message")
        self.assertRisk("access", "create_subuser")
        self.assertRisk("access", "chmod_files")

    def test_arguments_can_make_a_tool_risky(self):
        self.assertRisk(None, "trelloWriteCard", {"action": "create", "name": "Delete old maps"})
        self.assertRisk("destructive", "trelloWriteCard", {"action": "delete"})
        self.assertRisk("destructive", "edit_items", {"batch": [{"action": "create"}, {"action": "delete"}]})
        self.assertRisk("destructive", "power", {"signal": "kill"})
        self.assertRisk("destructive", "http_request", {"method": "DELETE"})
        self.assertRisk("destructive", "push_branch", {"force": True})
        self.assertRisk(None, "push_branch", {"force": False})

    def test_commands_only_run_when_clearly_harmless(self):
        for command in ("list", "/tps", "plugins"):
            self.assertRisk(None, "send_command", {"command": command})
        for command in ("op someone", "stop", "ls; rm -rf /", "cat a > b", "ls\nrm b", "", "$(rm x)"):
            self.assertRisk("command", "send_command", {"command": command})
        self.assertRisk("command", "execute_schedule", {"id": "1"})
        self.assertRisk("command", "run_script", {"path": "x"})

    def test_sql(self):
        self.assertRisk(None, "query", {"sql": "SELECT name FROM players ORDER BY balance DESC;"})
        self.assertRisk(None, "execute_sql", {"query": "select 1"})
        for sql in ("DELETE FROM players", "select 1; drop table players", "/* x */ drop table players",
                    "with x as (select 1) delete from players", "UPDATE players SET balance = 0"):
            self.assertRisk("destructive", "query", {"sql": sql})
            self.assertRisk("destructive", "query", {"query": sql})
        for sql in ("CALL wipe_all()", "SELECT * INTO OUTFILE '/tmp/x' FROM players", "SELECT pg_terminate_backend(1)"):
            self.assertRisk("command", "query", {"sql": sql})
        self.assertRisk(None, "web_search", {"query": "how to delete a branch in git"})

    def test_server_hints(self):
        self.assertRisk("destructive", "tidy", destructiveHint=True)
        self.assertRisk(None, "tidy", readOnlyHint=True, destructiveHint=True)
        self.assertRisk("destructive", "delete_everything", readOnlyHint=True)

    def test_chosen_modes_win(self):
        conn = connection("Panel", [tool("delete_server"), tool("list_servers")],
                          permissions={"delete_server": "allow", "list_servers": "block"})
        self.assertEqual(permissions.decide(conn, "delete_server", {})[0], "allow")
        self.assertEqual(permissions.decide(conn, "list_servers", {})[0], "block")

    def test_blocked_tools_are_not_offered(self):
        manager = Manager()
        same = lambda: [tool("delete_server"), tool("list_servers")]
        manager.conns = {1: connection("panel-a", same(), permissions={"delete_server": "block"}), 2: connection("panel-b", same())}
        specs, _ = manager.tool_specs()
        servers = {s["function"]["name"]: s["function"]["parameters"]["properties"]["server"]["enum"] for s in specs}
        self.assertEqual(servers, {"panel__delete_server": ["panel-b"], "panel__list_servers": ["panel-a", "panel-b"]})
        manager.conns[2].cfg["permissions"] = {"delete_server": "block"}
        self.assertEqual([s["function"]["name"] for s in manager.tool_specs()[0]], ["panel__list_servers"])


class ChatApprovalTest(unittest.IsolatedAsyncioTestCase):
    replies = [[("panel__list_servers", {}), ("panel__delete_server", {"id": "7"})], "Done."]

    def conns(self, called, **cfg):
        return {1: connection("Panel", [tool("list_servers"), tool("delete_server")], called, **cfg)}

    async def test_only_the_risky_call_waits(self):
        called, asked, seen = [], [], []

        async def approve(step, conn, name):
            asked.append((name, step["args"], step["status"], list(called)))
            return {"approve": True}

        async def on_event(kind, payload):
            if kind == "steps":
                seen.append([s.get("status") for s in payload["steps"]])
        msg, rounds = await run(self.replies, self.conns(called), approve=approve, on_event=on_event)
        self.assertEqual(asked, [("delete_server", {"id": "7"}, "approval", [("list_servers", {})])])
        self.assertIn([None, "approval"], seen)
        self.assertEqual(called[-1], ("delete_server", {"id": "7"}))
        self.assertEqual(msg["steps"][1]["status"], "approved")
        self.assertEqual(results(rounds), ["list_servers done", "delete_server done"])

    async def test_declined_expired_blocked_and_unattended_calls_do_not_run(self):
        async def decline(step, conn, name):
            return {"approve": False, "note": "use the test server"}

        async def expire(step, conn, name):
            return {"approve": False, "expired": True}
        for approve, cfg, text in ((decline, {}, "use the test server"), (expire, {}, "nobody answered in time"), (None, {}, "needs the user's approval")):
            called = []
            _, rounds = await run(self.replies, self.conns(called, **cfg), approve=approve)
            self.assertEqual(called, [("list_servers", {})])
            self.assertIn(text, results(rounds)[1])
        called = []
        _, rounds = await run(self.replies, self.conns(called, permissions={"delete_server": "block"}), approve=decline)
        self.assertEqual(called, [("list_servers", {})])
        self.assertIn("unavailable", results(rounds)[1])

    async def test_helpers_ask_too(self):
        called, asked = [], []

        async def approve(step, conn, name):
            asked.append(name)
            return {"approve": False}
        rounds = []

        async def stream(client, connection, body, local, **kwargs):
            rounds.append(body)
            helper = "helper agent" in body["messages"][0]["content"]
            last = body["messages"][-1]["role"]
            if last == "tool":
                yield {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
                return
            call = ("panel__delete_server", {"id": "1"}) if helper else ("delegate", {"task": "clean up"})
            yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "x", "function": {"name": call[0], "arguments": json.dumps(call[1])}}]},
                                "finish_reason": "tool_calls"}]}
        with patch.object(mcp, "conns", self.conns(called)), patch.object(agent.providers, "stream", stream):
            msg = await agent.run_agent([{"role": "system", "content": "x"}, {"role": "user", "content": "go"}], settings={}, web=False,
                                        think=False, use_mcp=True, budget=6, helpers=True, approve=approve)
        self.assertEqual((asked, called), (["delete_server"], []))
        self.assertEqual(msg["steps"][0]["steps"][0]["status"], "denied")


class ToolboxTest(unittest.IsolatedAsyncioTestCase):
    def big(self, called=None, **cfg):
        needs = {"type": "object", "properties": {"server_id": {"type": "string", "description": "x" * 120}}, "required": ["server_id"]}
        names = ["get_recent_logs", "delete_server", "create_backup"] + [f"thing_{n}" for n in range(80)]
        return {1: connection("Panel", [tool(n, f"Handles {n.replace('_', ' ')}", needs) for n in names], called, **cfg)}

    async def test_small_sets_are_sent_whole(self):
        _, rounds = await run(["hi"], {1: connection("Panel", [tool("list_servers")])})
        self.assertEqual([t["function"]["name"] for t in rounds[0]["tools"]], ["panel__list_servers"])

    async def test_big_sets_are_looked_up_and_keep_the_tools_unchanged(self):
        called = []
        msg, rounds = await run([[("find_tools", {"query": "server logs"})],
                                 [("call_app_tool", {"name": "panel__get_recent_logs", "arguments": {"server_id": "a"}})], "Done."],
                                self.big(called), budget=1)
        self.assertEqual([t["function"]["name"] for t in rounds[0]["tools"]], ["find_tools", "call_app_tool"])
        self.assertEqual(rounds[0]["tools"], rounds[1]["tools"])
        self.assertLess(len(json.dumps(rounds[0]["tools"])), toolbox.DIRECT_CHARS)
        self.assertEqual(json.loads(results(rounds)[0].splitlines()[0])["name"], "panel__get_recent_logs")
        self.assertEqual(called, [("get_recent_logs", {"server_id": "a"})])
        self.assertEqual([s["type"] for s in msg["steps"]], ["tools", "mcp"])

    async def test_looked_up_tools_still_need_approval(self):
        called = []
        _, rounds = await run([[("call_app_tool", {"name": "panel__delete_server", "arguments": {"server_id": "a"}}),
                                ("panel__delete_server", {"server_id": "a"})], "Done."], self.big(called))
        self.assertEqual(called, [])
        self.assertTrue(all("needs the user's approval" in r for r in results(rounds)))

    async def test_blocked_tools_cannot_be_looked_up(self):
        called = []
        _, rounds = await run([[("find_tools", {"query": "delete_server"}),
                                ("call_app_tool", {"name": "panel__delete_server", "arguments": {"server_id": "a"}})], "Done."],
                              self.big(called, permissions={"delete_server": "block"}))
        self.assertNotIn("delete_server", results(rounds)[0])
        self.assertIn("there is no app tool", results(rounds)[1])
        self.assertEqual(called, [])

    async def test_endless_lookups_stop(self):
        _, rounds = await run([[("find_tools", {"query": "logs"})]] * 20 + ["x"], self.big(), budget=2)
        self.assertNotIn("tools", rounds[toolbox.FREE_FINDS + 2])

    def test_unwrap(self):
        specs = [{"type": "function", "function": {"name": "panel__stop", "parameters": {"type": "object", "required": ["id"]}}}]
        self.assertEqual(toolbox.unwrap({"name": "stop", "arguments": '{"id": 1}'}, specs), ("panel__stop", {"id": 1}, None))
        self.assertEqual(toolbox.unwrap({"name": "panel__stop", "id": 1}, specs), ("panel__stop", {"id": 1}, None))
        self.assertIn("missing id", toolbox.unwrap({"name": "panel__stop", "arguments": {}}, specs)[2])
        self.assertIn("JSON object", toolbox.unwrap({"name": "panel__stop", "arguments": "{"}, specs)[2])
        self.assertIn("no app tool", toolbox.unwrap({}, specs)[2])

    def test_too_small_a_context_drops_lookups_as_apps(self):
        tools = agent.WEB_TOOLS + toolbox.pack(self.packed())
        smaller, label = agent._drop_tools(tools, {})
        self.assertEqual((smaller, label), (agent.WEB_TOOLS, "Apps were"))

    def packed(self):
        manager = Manager()
        manager.conns = self.big()
        return manager.tool_specs()[0]


class StoredTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = patch.object(db, "DB_PATH", Path(self.folder.name) / "app.db")
        self.path.start()
        db.init()
        db.run("INSERT INTO users(id,username,pw_hash,is_admin,created) VALUES(1,'a','x',1,0)")
        db.run("INSERT INTO users(id,username,pw_hash,is_admin,created) VALUES(2,'b','x',0,0)")
        db.run("INSERT INTO mcp_servers(id,name,transport,command,created) VALUES(5,'Panel','stdio','x',0)")

    def tearDown(self):
        self.path.stop()
        self.folder.cleanup()

    def panel(self, called=None):
        return connection("Panel", [tool("delete_server"), tool("list_servers")], called, id=5)

    async def pending(self, conn, user_id=1, **kwargs):
        step = {"id": "s1", "args": {}}
        job = asyncio.create_task(approvals.request(user_id, step, conn, "delete_server", title="t", path="/#c/1", **kwargs))
        await asyncio.sleep(0)
        return job

    async def test_only_the_owner_can_answer(self):
        job = await self.pending(self.panel())
        with self.assertRaises(mod.HTTPException):
            await mod.decide_approval("s1", mod.ApprovalDecision(approve=True), {"id": 2, "is_admin": 0})
        self.assertEqual(approvals.list_for(2), [])
        self.assertEqual(len(approvals.list_for(1)), 1)
        await mod.decide_approval("s1", mod.ApprovalDecision(approve=False, note="no"), {"id": 1, "is_admin": 1})
        self.assertEqual(await job, {"approve": False, "note": "no", "expired": False})
        self.assertEqual(approvals.waiting, {})

    async def test_always_allow_is_saved_and_admin_only(self):
        conn = self.panel()
        with patch.object(mcp, "conns", {5: conn}):
            job = await self.pending(conn, user_id=2)
            with self.assertRaises(mod.HTTPException):
                await mod.decide_approval("s1", mod.ApprovalDecision(approve=True, always=True), {"id": 2, "is_admin": 0})
            self.assertFalse(job.done())
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
            job = await self.pending(conn)
            await mod.decide_approval("s1", mod.ApprovalDecision(approve=True, always=True), {"id": 1, "is_admin": 1})
            self.assertTrue((await job)["approve"])
            self.assertEqual(permissions.decide(conn, "delete_server", {})[0], "allow")
            self.assertEqual(db.one("SELECT permissions FROM mcp_servers WHERE id=5")["permissions"], {"delete_server": "allow"})
            await mod.set_mcp_permission(5, mod.McpPermission(tool="delete_server", mode="auto"), {"id": 1, "is_admin": 1})
            self.assertEqual(permissions.decide(conn, "delete_server", {})[0], "ask")

    async def test_notification_buttons_need_the_token(self):
        db.run("INSERT INTO notification_channels(user_id,data) VALUES(1,?)", {"enabled": True, "topic": "t", "base_url": "https://e.test"})
        send = AsyncMock()
        with patch.object(approvals.notifications, "send_devices", send):
            job = await self.pending(self.panel(), notify=True)
            await asyncio.sleep(0.05)
        url = send.await_args.kwargs["actions"][0]["url"]
        with self.assertRaises(mod.HTTPException):
            await mod.answer_approval("s1", "wrong", True)
        await mod.answer_approval("s1", url.split("token=")[1].split("&")[0], True)
        self.assertTrue((await job)["approve"])

    async def test_a_task_waits_once_then_skips(self):
        called, rounds = [], []
        replies = [[("panel__delete_server", {"id": "1"})], [("panel__delete_server", {"id": "2"})], "Report."]
        tid = db.run("INSERT INTO tasks(user_id,title,prompt,status,created) VALUES(1,'Tidy','go','queued',0)")
        request = AsyncMock(wraps=approvals.request)
        with patch.object(mcp, "conns", {5: self.panel(called)}), patch.object(agent.providers, "stream", scripted(replies, rounds)), \
                patch.object(approvals, "TASK_WAIT_SECONDS", 0.05), patch.object(approvals, "request", request), \
                patch.object(tasks.model_manager, "lease", lambda **k: Lease()):
            await tasks._run(tid)
        row = db.one("SELECT * FROM tasks WHERE id=?", tid)
        self.assertEqual((row["status"], row["result"]), ("done", "Report."))
        self.assertEqual([s["status"] for s in row["steps"]], ["expired", "expired"])
        self.assertEqual((request.await_count, called), (1, []))

    async def coding_run(self, mode, conn, args):
        s = {"id": "code1", "user_id": 1, "mode": mode, "status": "running", "title": "t", "cwd": "/w", "options": {"mcp": True},
             "messages": [{"role": "assistant", "parts": []}], "history": [], "device_id": None}
        run = coder.Run(s)
        coder.runs["code1"] = run
        self.addCleanup(coder.runs.pop, "code1", None)
        with patch.object(mcp, "conns", {5: conn}):
            apps = mcp.tool_specs()
        run.app_specs = coder.app_specs(mode, apps)
        allowed = coder.allowed_tools(coder.tool_specs(mode, False, apps), run.app_specs, apps[1])
        call = {"id": "k1", "function": {"name": args[0], "arguments": json.dumps(args[1])}}
        job = asyncio.create_task(coder._run_call(run, 0, call, allowed))
        await asyncio.sleep(0.02)
        return run, job

    async def test_autonomous_coding_sessions_still_ask_for_destructive_app_actions(self):
        called = []
        conn = self.panel(called)
        run, job = await self.coding_run("auto", conn, ("panel__list_servers", {}))
        self.assertEqual(await job, "list_servers done")
        run, job = await self.coding_run("auto", conn, ("panel__delete_server", {"id": "9"}))
        step = run.session["messages"][0]["parts"][0]
        self.assertEqual((step["status"], step["preview_args"]), ("approval", {"id": "9"}))
        with patch.object(mcp, "conns", {5: conn}):
            self.assertTrue(coder.decide("code1", "k1", True, always=True, admin=True))
        self.assertEqual(await job, "delete_server done")
        self.assertEqual(run.session["mode"], "auto")
        run, job = await self.coding_run("ask", conn, ("panel__delete_server", {"id": "9"}))
        self.assertEqual(await job, "delete_server done")


class Lease:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False
