from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import host_display as display
import chat


class Reconcile(unittest.TestCase):
    def test_exact_completed_assistant_message_only(self):
        marker = "聊天室回执 0123456789abcdef"
        for who, status, text, expected in [
            ("agentMessage","completed","reply\n"+marker,True),
            ("userMessage","completed",marker,False),
            ("commandExecution","completed",marker,False),
            ("agentMessage","inProgress",marker,False),
            ("agentMessage","completed","> "+marker,False)]:
            thread={"id":"a","turns":[{"status":status,"items":[{"type":who,"text":text}]}]}
            self.assertEqual(display.contains(thread,"a",marker),expected)
            self.assertFalse(display.contains(thread,"b",marker))

    def test_lookup_only_on_redelivery(self):
        with closing(sqlite3.connect(":memory:")) as con, patch.object(display,"read_history") as read:
            con.execute("CREATE TABLE state(k TEXT PRIMARY KEY,v TEXT)")
            with con:
                chat.put(con,"wake_session","a")
                chat.put(con,"wake_endpoint","ws://127.0.0.1:12345")
            profile={"member_id":"m","room_id":"r"}
            reply={"id":1,"delivery_token":"1"}
            item=display.reconcile(con,profile,reply,"a")
            marker=item["display_marker"]
            self.assertFalse(item["already_shown"])
            display.reconcile(con,profile,reply,"a")
            read.assert_not_called()
            read.return_value={"id":"a","turns":[{"status":"completed","items":[{"type":"agentMessage","text":marker}]}]}
            reply["delivery_token"]="2"
            with con:
                chat.put(con,"wake_endpoint","ws://127.0.0.1:12346")
            self.assertTrue(display.reconcile(con,profile,reply,"a")["already_shown"])
            read.assert_called_once_with("ws://127.0.0.1:12346", "a", marker)
