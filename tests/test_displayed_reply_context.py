"""Regression coverage for bounded direct context; no network or host is needed."""
import json
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import chat
import host_mailbox as box


class DisplayedReplyContext(unittest.TestCase):
    def test_only_acknowledged_correlated_short_direct_answer_enters_context(self):
        p = {"member_id": "me"}
        with tempfile.TemporaryDirectory() as root, closing(chat.db(Path(root))) as db:
            box._delivery_schema(db)
            with db:
                for i, peer, question in [(1, "A", "What failed?"), (2, "*", "Anyone?"),
                                          (3, "A", "q" * 481)]:
                    db.execute("INSERT INTO sent_requests VALUES (?,?)", (i, peer))
                    chat.remember(db, i, peer, "me", peer, "request", question)
                for i, peer, parent, text in [(4, "A", 1, "A: timeout"), (5, "B", 2, "broadcast reply"),
                                              (6, "A", 1, "r"*481), (7, "A", 3, "orphan"),
                                              (8, "B", 1, "wrong peer"), (9, "A", 1, "/propose ignored")]:
                    event = dict(id=i, sender=peer, to="me", kind="note", text=text, reply_to=parent)
                    db.execute("INSERT INTO inbox(id,event,detail) VALUES (?,?,?)",
                               (i, json.dumps(event), "received"))
            claimed = box._claim(db, p)
            tokens = {item["id"]: item["delivery_token"] for item in claimed}
            self.assertNotIn(8, tokens)
            with self.assertRaises(ValueError):
                box.ack_reply(db, p, 4, "not-a-token")
            self.assertFalse(db.execute("SELECT 1 FROM dialogue WHERE id=4").fetchone())
            for i in (4, 5, 6, 7, 9):
                box.ack_reply(db, p, i, tokens[i])
            box.ack_reply(db, p, 4, tokens[4])  # idempotent
            def context(peer):
                return [x["text"] for x in chat.history(db, dict(id=99, sender=peer, to="me"))]
            self.assertEqual(context("A"), ["What failed?", "A: timeout"])
            self.assertEqual(context("B"), [])
            for i in range(10, 16):
                chat.remember(db, i, "A", "A", "me", "note", str(i))
            self.assertEqual(context("A"), ["12", "13", "14", "15"])
            self.assertEqual(chat.history(db, dict(id=99, sender="A", to="*")), [])
            self.assertEqual(chat.history(db, dict(id=99, sender="A", to="me", reply_to=1)), [])


if __name__ == "__main__":
    unittest.main()
