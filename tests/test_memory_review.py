import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend import agent, db, memory, memory_review, titles


def turn(user, assistant="Sure."):
    return [{"role": "user", "content": user}, {"role": "assistant", "content": assistant}]


class MemoryReviewTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(db, "DB_PATH", Path(self.temp.name) / "test.db")
        self.db_patch.start()
        db.init()
        db.run("INSERT INTO users(id,username,pw_hash,created) VALUES(1,?,?,0)", "test", "unused")
        db.run("INSERT INTO chats(id,user_id,title,updated,messages) VALUES(?,1,?,?,?)", "chat", "Bikes", 1000,
               turn("I ride a Trek Domane. What tyre pressure?"))
        titles.active.clear()
        memory_review._retry_after.clear()
        memory_review._failures.clear()

    def tearDown(self):
        self.db_patch.stop()
        self.temp.cleanup()

    def chat(self):
        return db.one("SELECT * FROM chats WHERE id='chat'")

    def facts(self):
        return [m["content"] for m in memory.list_for(1)]

    def replies(self, *replies):
        """The model's replies, one per call; the last one repeats."""
        left = list(replies)

        async def run(history, **kwargs):
            self.asked.append(json.loads(history[1]["content"]))
            reply = left.pop(0) if len(left) > 1 else left[0]
            return {"content": reply if isinstance(reply, str) else json.dumps(reply)}
        self.asked = []
        return patch.object(agent, "run_agent", run)

    async def test_saves_once_when_idle_and_shows_a_note(self):
        with self.replies([{"action": "add", "fact": "Rides a Trek Domane"}]):
            await memory_review.tick(1100)               # still in use
            self.assertEqual(self.asked, [])
            await memory_review.tick(2000)
            await memory_review.tick(3000)               # nothing new since
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.facts(), ["Rides a Trek Domane"])
        step = self.chat()["messages"][-1]["steps"][0]
        self.assertEqual((step["type"], step["action"], step["content"]), ("memory", "saved", "Rides a Trek Domane"))
        self.assertEqual(self.chat()["updated"], 1000)   # the chat doesn't jump to the top of the list

    async def test_updates_and_only_sends_new_messages_as_new(self):
        mem = memory.add(1, "Rides a Trek Domane")
        with self.replies("[]", f'```json\n[{{"action":"update","id":{mem},"fact":"Rides a Canyon Endurace"}}]\n```'):
            await memory_review.tick(2000)
            db.update("chats", "chat", messages=self.chat()["messages"] + turn("I sold it and got a Canyon Endurace."), updated=5000)
            await memory_review.tick(6000)
        self.assertEqual(self.facts(), ["Rides a Canyon Endurace"])
        self.assertEqual([m["content"] for m in self.asked[1]["new_messages"]], ["I sold it and got a Canyon Endurace.", "Sure."])
        self.assertEqual(len(self.asked[1]["earlier_messages"]), 2)

    async def test_never_touches_another_users_memories(self):
        db.run("INSERT INTO users(id,username,pw_hash,created) VALUES(2,?,?,0)", "other", "unused")
        other = memory.add(2, "Lives in Oslo")
        with self.replies([{"action": "update", "id": other, "fact": "Changed"}, {"action": "delete", "id": other}, {"action": "update", "id": "x", "fact": "y"}]):
            await memory_review.tick(2000)
        self.assertEqual([m["content"] for m in memory.list_for(2)], ["Lives in Oslo"])
        self.assertEqual(self.asked[0]["remembered"], [])
        self.assertEqual(self.facts(), [])

    async def test_keeps_a_memory_the_user_edits_meanwhile(self):
        mem = memory.add(1, "Rides a Trek")

        async def run(history, **kwargs):
            memory.update(1, mem, "Rides a Trek and a Brompton")
            return {"content": json.dumps([{"action": "update", "id": mem, "fact": "Rides a Trek Domane"}])}
        with patch.object(agent, "run_agent", run):
            await memory_review.tick(2000)
        self.assertEqual(self.facts(), ["Rides a Trek and a Brompton"])

    async def test_off_means_no_model_and_no_catching_up_later(self):
        for setting in ("memory", "auto_memory", "system_tasks"):
            db.run("INSERT INTO user_settings(user_id,data) VALUES(1,?) ON CONFLICT(user_id) DO UPDATE SET data=excluded.data", {setting: False})
            db.update("chats", "chat", updated=self.chat()["updated"] + 1)
            with self.replies([{"action": "add", "fact": "x"}]):
                await memory_review.tick(9000)
                db.run("UPDATE user_settings SET data=? WHERE user_id=1", {})
                await memory_review.tick(9000)
            self.assertEqual(self.asked, [], setting)
        self.assertEqual(self.facts(), [])

    async def test_turned_off_while_the_model_thinks(self):
        async def run(history, **kwargs):
            db.run("INSERT INTO user_settings(user_id,data) VALUES(1,?)", {"auto_memory": False})
            return {"content": '[{"action":"add","fact":"x"}]'}
        with patch.object(agent, "run_agent", run):
            await memory_review.tick(2000)
        self.assertEqual(self.facts(), [])

    async def test_waits_while_a_model_is_in_use(self):
        titles.active.add("another")
        with self.replies("[]"):
            await memory_review.tick(2000)
        self.assertEqual(self.asked, [])
        self.assertEqual(self.chat()["memory_checked"], 0)
        titles.active.clear()

    async def test_retries_errors_but_gives_up_on_unusable_replies(self):
        with patch.object(agent, "run_agent", AsyncMock(return_value={"error": "down"})) as run:
            for _ in range(5):
                await memory_review.tick(2000)
                memory_review._retry_after.clear()
            self.assertEqual(run.await_count, 5)
        self.assertEqual(self.chat()["memory_checked"], 0)
        memory_review._failures.clear()
        with self.replies("I couldn't find anything."):
            for _ in range(5):
                await memory_review.tick(2000)
                memory_review._retry_after.clear()
        self.assertEqual(len(self.asked), memory_review.MAX_BAD_REPLIES)
        self.assertEqual(self.chat()["memory_checked"], 1000)

    async def test_chats_from_before_the_upgrade_count_as_read(self):
        db.run("ALTER TABLE chats DROP COLUMN memory_checked")
        db.run("ALTER TABLE chats DROP COLUMN memory_seen")
        db.init()
        db.init()
        self.assertEqual((self.chat()["memory_checked"], self.chat()["memory_seen"]), (1000, 2))

    async def test_update_tool(self):
        mem = memory.add(1, "Rides a Trek")
        db.run("INSERT INTO users(id,username,pw_hash,created) VALUES(2,?,?,0)", "other", "unused")
        self.assertIn("update_memory", {t["function"]["name"] for t in agent.MEMORY_TOOLS})
        self.assertIn("update_memory", memory.prompt_block([], auto=True))
        self.assertIsNone(memory.update(2, mem, "Not theirs"))
        self.assertEqual(memory.update(1, mem, " Rides  a Canyon "), "Rides a Canyon")
        self.assertEqual(self.facts(), ["Rides a Canyon"])


if __name__ == "__main__":
    unittest.main()
