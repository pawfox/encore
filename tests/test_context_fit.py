import json
import unittest

import httpx

from backend import agent, coder, providers

LLAMA = {"kind": "llama", "base_url": "http://pc.test:11435/v1", "model": "qwen4", "pool": ""}


class Resp:
    def __init__(self, status, data=None):
        self.status_code, self._data = status, data

    def json(self):
        return self._data


def router(status):
    """A llama.cpp router whose qwen4 model is in the given state; records every GET."""
    seen = []

    class Client:
        async def get(self, url, params=None, **kw):
            seen.append((httpx.URL(url).path, params))
            if url.endswith("/props") and not params:
                return Resp(200, {"role": "router", "default_generation_settings": {"n_ctx": 0}})
            if url.endswith("/props"):
                return Resp(200, {"default_generation_settings": {"n_ctx": 65536}})
            if url.endswith("/models"):
                return Resp(200, {"data": [{"id": "qwen4", "aliases": [], "status": {"value": status}}]})
            return Resp(404)
    return Client(), seen


def call(i, **args):
    return {"id": f"c{i}", "type": "function", "function": {"name": "write_file", "arguments": json.dumps(args)}}


class ContextSizeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        providers._context_cache.clear()
        providers._learned_context.clear()

    async def test_router_reports_the_loaded_models_per_conversation_context(self):
        client, _ = router("loaded")
        self.assertEqual(await providers.loaded_context(client, LLAMA), 65536)

    async def test_router_never_asks_about_a_model_that_isnt_loaded(self):
        client, seen = router("unloaded")
        self.assertIsNone(await providers.loaded_context(client, LLAMA))
        self.assertNotIn(("/props", {"model": "qwen4"}), seen)     # that request would load it

    async def test_size_named_in_an_overflow_error_stands_in_until_the_server_can_say(self):
        error = "API request failed (HTTP 400): request (65810 tokens) exceeds the available context size (65536 tokens), try increasing it"
        self.assertTrue(agent.CONTEXT_OVERFLOW.search(error))
        self.assertEqual(providers.learn_context(LLAMA, error), 65536)
        client, _ = router("unloaded")
        self.assertEqual(await providers.loaded_context(client, LLAMA), 65536)
        self.assertIsNone(providers.learn_context(LLAMA, "the prompt is too long"))
        self.assertEqual(providers.learn_context(LLAMA, "This model's maximum context length is 8,192 tokens"), 8192)

    def test_budget_leaves_room_for_the_reply(self):
        self.assertLess(coder._budget(65536, 1, "", [], "m"), 65536 * coder.CHARS_PER_TOKEN - 4096 * coder.CHARS_PER_TOKEN + 1)


class TrimTests(unittest.TestCase):
    def session(self, turns=10):
        h = []
        for t in range(turns):
            h.append({"role": "user", "content": f"task {t}"})
            for k in range(3):
                i = t * 10 + k
                h.append({"role": "assistant", "content": "", "tool_calls": [call(i, path=f"f{i}.py", content="x" * 5000)]})
                h.append({"role": "tool", "tool_call_id": f"c{i}", "content": "ok"})
            h.append({"role": "assistant", "content": "done"})
        return h

    def test_tool_call_arguments_count_and_old_ones_shrink_first(self):
        h = self.session()
        coder._trim(h, 120_000)
        self.assertEqual(h[0]["content"], "task 0")                 # no turn dropped: shrinking arguments was enough
        first = json.loads(h[1]["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(first, {"path": "f0.py", "content": "[removed to save context]"})
        last = json.loads(h[-3]["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(len(last["content"]), 5000)                # recent calls keep their arguments
        self.assertLessEqual(sum(coder._size(m) for m in h), 120_000)

    def test_drops_early_turns_whole_when_nothing_else_is_left(self):
        h = [m for t in range(10) for m in ({"role": "user", "content": "u" * 20_000}, {"role": "assistant", "content": "a" * 20_000})]
        h.append({"role": "user", "content": "the latest request"})
        coder._trim(h, 50_000)
        self.assertEqual(h[0]["role"], "user")
        self.assertTrue(h[-1]["content"].endswith("the latest request"))
        self.assertIn("removed to fit", h[0]["content"])
        self.assertLessEqual(sum(coder._size(m) for m in h), 50_000 + 100)
        self.assertGreater(len(h), 1)

    def test_never_drops_the_latest_request(self):
        h = [{"role": "user", "content": "old"}, {"role": "assistant", "content": "a"}, {"role": "user", "content": "x" * 99_000}]
        coder._trim(h, 10_000)
        self.assertTrue(h[-1]["content"].endswith("x" * 99_000))

    def test_one_long_request_drops_its_oldest_steps(self):
        # One request followed by hundreds of small tool steps: no earlier turn to drop, nothing long to shorten.
        h = [{"role": "user", "content": "watch the build"}]
        for n in range(300):
            h.append({"role": "assistant", "content": "checking " + "." * 200,
                      "tool_calls": [{"id": f"c{n}", "type": "function", "function": {"name": "run", "arguments": '{"cmd": "status"}'}}]})
            h.append({"role": "tool", "tool_call_id": f"c{n}", "content": "still running"})
        coder._trim(h, 20_000)
        self.assertLessEqual(sum(coder._size(m) for m in h), 20_000)
        self.assertEqual(h[0]["role"], "user")
        self.assertTrue(h[0]["content"].startswith("watch the build"))
        self.assertIn("earlier steps of this request were removed", h[0]["content"])
        self.assertEqual(h[1]["role"], "assistant")          # every tool result still follows its call
        self.assertEqual(h[-1]["tool_call_id"], "c299")      # the latest steps are kept
        calls = {c["id"] for m in h if m.get("tool_calls") for c in m["tool_calls"]}
        self.assertTrue(all(m["tool_call_id"] in calls for m in h if m["role"] == "tool"))


if __name__ == "__main__":
    unittest.main()
