"""Replies that get stuck or hit the output limit are retried, and never reported as finished."""
import json
import random
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend import agent, coder, cutoff, db, devices, providers

LOOP = "I should check the file again. Let me look at it once more.\n"


def scripted(replies, rounds, sent=None):
    """Each reply: (text, finish) or ("think", text, finish); text arrives in small pieces."""
    async def stream(client, connection, body, local, **kwargs):
        rounds.append(body)
        reply = replies[min(len(rounds), len(replies)) - 1]
        kind = "reasoning_content" if len(reply) == 3 else "content"
        text, finish = reply[-2:]
        for i in range(0, len(text), 50):
            if sent is not None:
                sent.append(50)
            yield {"choices": [{"delta": {kind: text[i:i + 50]}}]}
        yield {"choices": [{"delta": {}, "finish_reason": finish}]}
    return stream


async def run(replies, must_finish=True, sent=None):
    rounds = []
    with patch.object(agent.providers, "stream", scripted(replies, rounds, sent)):
        msg = await agent.run_agent([{"role": "system", "content": "x"}, {"role": "user", "content": "go"}], settings={},
                                    web=False, think=False, use_mcp=False, budget=6, must_finish=must_finish)
    return msg, rounds


class DetectTest(unittest.TestCase):
    def test_finds_loops_and_keeps_one_copy(self):
        for unit in ("a", "ha ", LOOP, "".join(random.Random(1).choices("abcdef \n", k=900))):
            text = "Intro, once. " + unit * (6000 // len(unit) + 7)
            for cut in (0, 1, 7):       # wherever in the block it's stopped
                kept = cutoff.trim(text[:len(text) - cut])
                self.assertTrue(kept.startswith("Intro, once. "))
                self.assertLess(len(kept), len("Intro, once. ") + 2 * len(unit) + 5)

    def test_leaves_normal_text_alone(self):
        rows = "".join(f"| row {n} | value | ok |\n" for n in range(500))
        for text in (rows, LOOP * 5, "", "-" * 200, open(cutoff.__file__).read(), open(coder.__file__).read()):
            self.assertIsNone(cutoff.loop_start(text))
            self.assertEqual(cutoff.trim(text), text)

    def test_is_quick_enough_to_run_while_streaming(self):
        watch, code = cutoff.Watch(), open(coder.__file__).read()
        start = time.perf_counter()
        for i in range(0, len(code), 4):
            self.assertFalse(watch.feed({"content": code[i:i + 4]}))
        self.assertLess(time.perf_counter() - start, 3)

    def test_identical_lines_in_a_file_get_more_room(self):
        watch, line = cutoff.Watch(), "0, 0, 0, 0, 0, 0, 0, 0,\n"
        call = lambda text: {"tool_calls": [{"index": 0, "function": {"arguments": text}}]}
        self.assertFalse(any(watch.feed(call(line)) for _ in range(200)))
        self.assertTrue(any(watch.feed(call(line)) for _ in range(400)))


class TaskTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_stuck_reply_is_stopped_early_and_retried(self):
        for first in ((LOOP * 2000, "length"), ("think", LOOP * 2000, "length")):
            sent = []
            msg, rounds = await run([first, ("Your briefing.", "stop")], sent=sent)
            self.assertEqual(msg["content"], "Your briefing.")
            self.assertLess(sum(sent), 6000)
            self.assertLess(len(msg["reasoning"]), 200)
            self.assertIn("over and over", rounds[1]["messages"][-1]["content"])
            self.assertNotIn("check the file again", json.dumps(rounds[1]["messages"]))
            self.assertGreaterEqual(rounds[1]["temperature"], cutoff.RETRY_TEMPERATURE)

    async def test_a_job_that_never_finishes_fails(self):
        for reply, why in (((LOOP * 2000, "length"), "repeating itself"), (("Half a rep", "length"), "output limit")):
            rounds = []
            with patch.object(agent.providers, "stream", scripted([reply], rounds)), self.assertRaisesRegex(RuntimeError, why):
                await agent.run_agent([{"role": "system", "content": "x"}, {"role": "user", "content": "go"}], settings={},
                                      web=False, think=False, use_mcp=False, budget=6, must_finish=True)
            self.assertEqual(len(rounds), cutoff.MAX_RETRIES + 1)

    async def test_a_long_job_can_recover_any_number_of_times(self):
        n = [0]

        async def stream(client, connection, body, local, **kwargs):
            n[0] += 1
            if n[0] > 12:
                yield {"choices": [{"delta": {"content": "Done."}, "finish_reason": "stop"}]}
            elif n[0] % 3:      # two cut-off replies before each step that works
                yield {"choices": [{"delta": {"content": "Half"}, "finish_reason": "length"}]}
            else:
                yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": f"c{n[0]}", "function": {"name": "note", "arguments": "{}"}}]},
                                    "finish_reason": "tool_calls"}]}

        async def note(args, step):
            step.update(type="mcp", server="x", tool="note")
            return "ok"
        spec = {"type": "function", "function": {"name": "note", "parameters": {"type": "object", "properties": {}}}}
        with patch.object(agent.providers, "stream", stream):
            msg = await agent.run_agent([{"role": "system", "content": "x"}, {"role": "user", "content": "go"}], settings={}, web=False,
                                        think=False, use_mcp=False, budget=20, must_finish=True, extra_tools={"note": (spec, note)})
        self.assertEqual((msg["content"], n[0]), ("Done.", 13))

    async def test_the_backup_model_takes_over(self):
        used = []

        async def stream(client, connection, body, local, **kwargs):
            used.append(connection["model"])
            bad = connection["model"] == "a"
            yield {"choices": [{"delta": {"content": "Half" if bad else "Done."}, "finish_reason": "length" if bad else "stop"}]}
        conn = lambda m: {"id": 1, "model": m, "kind": "openai", "base_url": f"http://{m}/v1", "max_tokens": 100, "reasoning_mode": "none"}
        with patch.object(agent.providers, "stream", stream), patch.object(agent.providers, "model_loaded", AsyncMock(return_value=True)), \
                patch.object(agent.providers, "loaded_context", AsyncMock(return_value=None)), \
                patch.object(agent, "exact_prompt_tokens", AsyncMock(return_value=None)), patch.object(agent, "safe_parts", AsyncMock(return_value=None)):
            msg = await agent.run_agent([{"role": "system", "content": "x"}, {"role": "user", "content": "go"}], settings={}, web=False,
                                        think=False, use_mcp=False, budget=6, must_finish=True, connection=conn("a"), backup=conn("b"))
        self.assertEqual((msg["content"], used), ("Done.", ["a"] * (cutoff.MAX_RETRIES + 1) + ["b"]))
        self.assertIn("kept hitting its output limit", json.dumps(msg["steps"]))

    async def test_a_chat_keeps_its_partial_reply(self):
        msg, rounds = await run([("Half a rep", "length")], must_finish=False)
        self.assertEqual((msg["content"], len(rounds)), ("Half a rep", 1))
        msg, rounds = await run([("Sure. " + LOOP * 2000, "length")], must_finish=False)
        self.assertEqual(len(rounds), 1)
        self.assertLess(len(msg["content"]), 200)
        self.assertIn("stuck", msg["steps"][-1]["text"])


class CodingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dbpatch = patch.object(db, "DB_PATH", Path(self.tmp.name) / "test.db")
        self.dbpatch.start()
        db.init()
        db.run("INSERT INTO users(id,username,pw_hash,created) VALUES(1,'u','x',0)")
        coder.runs.clear()

    def tearDown(self):
        self.dbpatch.stop()
        self.tmp.cleanup()

    async def turn(self, replies):
        did = devices.pair(devices.create_pairing(1)["code"], "d", {"shell": "bash"})["device_id"]
        cid = db.run("INSERT INTO model_connections(user_id,name,kind,base_url,model) VALUES(1,'fake','openai','http://x/v1','m')")
        rounds = []
        with patch.object(providers, "stream", scripted(replies, rounds)), patch.object(providers, "loaded_context", return_value=None), \
                patch.object(coder, "_notify", AsyncMock()) as notify:
            s = coder.create(1, did, "/w", "auto", {"connection_id": cid, "model": "m", "snapshot": {"cwd": "/w", "listing": "x"}})
            await coder.start_turn(s, "fix the bug").task
        return s, rounds, notify.call_args.args

    async def test_retried_then_finished(self):
        s, rounds, sent = await self.turn([(LOOP * 2000, "length"), ("Fixed.", "stop")])
        self.assertEqual((len(rounds), s["status"], sent[1]), (2, "idle", "Coding task finished"))
        self.assertEqual(rounds[1]["temperature"], coder.REPEAT_TEMPERATURE)
        self.assertEqual(s["history"][-1]["content"], "Fixed.")
        self.assertNotIn("check the file again", json.dumps(s["history"]))

    async def test_reported_as_failed_when_it_never_ends(self):
        for reply, why in ((("think", LOOP * 2000, "length"), "repeating itself"), (("Half", "length"), "output limit")):
            s, rounds, sent = await self.turn([reply])
            self.assertEqual((len(rounds), s["status"], sent[1]), (cutoff.MAX_RETRIES + 1, "error", "Coding task failed"))
            self.assertIn(why, sent[2])
            self.assertIn(why, s["messages"][-1]["error"])


if __name__ == "__main__":
    unittest.main()
