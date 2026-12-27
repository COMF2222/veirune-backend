import sqlite3
import unittest

import chat
import community
import personal
import studio


class TestStudio(unittest.TestCase):
    def setUp(self):
        db = self.db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT, status TEXT, updated_at INTEGER)")
        db.executemany("INSERT INTO users VALUES(?,?,'approved',0)", [(1,'One'),(2,'Two'),(3,'Three')])
        for module in (personal, chat, community, studio):
            module.initialize(db)
        self.now = 1800000000
        community.save_track(db, dict(id=14,sharing="public",title="Test",duration=100000), self.now)

    def call(self, uid, op, **args):
        return studio.handle(self.db, uid, 1, dict(op=op, **args), self.now)

    def test_reject_request_from_previous_account(self):
        for op in ("presence", "finish", "chat", "case", "privacy"):
            with self.assertRaises(PermissionError):
                self.call(2, op, owner=3, trackId=14, listened=99999, visible=True)
        self.assertFalse(self.call(2,"profile",owner=2)["visible"])

    def test_inventory_and_moderation(self):
        for _ in range(25):
            state = self.call(2, "case")
        self.assertEqual(len(state["inventory"]), len(set(studio.TAGS)))
        self.assertEqual(set(state["inventory"]), set(studio.TAGS))
        self.call(2, "submit", label="Winter", style=studio.DEFAULT)
        self.assertFalse(self.call(3,"profile")["requests"])
        self.assertNotIn("2", self.call(1,"profile")["people"])
        request = self.call(1,"profile")["requests"][0]["request"]
        with self.assertRaises(PermissionError):
            self.call(2,"moderate",target=2,request=request,approve=True)
        with self.assertRaises(ValueError):
            self.call(2,"save", style=dict(studio.DEFAULT,tag="custom"))
        self.call(1,"moderate",target=2,request=request,approve=True)
        self.call(2,"save",style=dict(studio.DEFAULT, tag="custom"))
        self.assertEqual(self.call(3,"profile")["people"]["2"]["custom"]["label"], "Winter")
        with self.assertRaises(ValueError):
            self.call(3,"save",style={**studio.DEFAULT,"from":"url(x)"})

    def test_privacy_expiry_and_blocks(self):
        self.call(2,"presence",trackId=14)
        self.assertEqual(self.call(3,"live"),[])
        self.call(2,"privacy",visible=True)
        self.call(2,"presence",trackId=14)
        self.assertEqual(self.call(3,"live")[0]["id"],2)
        self.db.execute("INSERT INTO chat_blocks VALUES (2,3)")
        self.assertEqual(self.call(3,"live"),[])
        self.assertTrue(self.call(1,"live"))
        self.now += 66
        self.assertEqual(self.call(1,"live"),[])
        self.call(2,"presence",trackId=14)
        self.call(2,"privacy",visible=False)
        self.assertEqual(self.call(1,"live"),[])

    def test_periods_replay_and_new(self):
        self.call(2,"finish",trackId=14,listened=34000)
        self.assertFalse(self.call(1,"chart",days=1))
        for uid in (2,2,3):
            self.call(uid,"finish",trackId=14,listened=99000)
        self.assertTrue(self.call(1,"chart",days=1)[0]["isNew"])
        self.now+=120
        self.call(2,"finish",trackId=14,listened=99000)
        row = self.call(1,"chart",days=7)[0]
        self.assertEqual((row["plays"],row["listeners"]),(3,2))
        self.now += 86401
        self.assertFalse(self.call(1,"chart",days=1))
        self.now+=10
        community.save_track(self.db,dict(id=14,sharing="public",title="Test",duration=100000),self.now)
        self.call(2,"finish",trackId=14,listened=99000)
        self.assertFalse(self.call(1,"chart",days=1)[0]["isNew"])
        self.assertEqual(self.call(1,"chart",days=30)[0]["plays"],4)
        self.db.execute("UPDATE users SET status='denied' WHERE id=2")
        self.assertEqual(self.call(1,"chart",days=30)[0]["plays"],1)

    def test_chat_cursor_and_visibility(self):
        for i in range(108):
            self.now+=4
            self.call(2,"chat",text=str(i),nonce=f"nonce-{i:04}")
        self.call(2,"chat",text="107",nonce="nonce-0107")
        rows=self.call(1,"chat")["messages"]
        self.assertEqual([row["id"] for row in rows],list(range(59,109)))
        self.assertTrue(self.call(1,"chat",after=1)["more"])
        self.assertEqual(self.call(1,"chat",after=51)["messages"][0]["id"],52)
        self.db.execute("INSERT INTO chat_blocks VALUES(3,2)")
        self.assertFalse(self.call(3,"chat")["messages"])
