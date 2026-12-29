import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import lifecycle


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        self.con.execute("CREATE TABLE state(k TEXT PRIMARY KEY,v TEXT)")

    def test_start_stop_and_error(self):
        with lifecycle.track(self.con, "listener") as run:
            live = lifecycle.snapshot(self.con, True, False)["listener"]
            self.assertEqual((live["outcome"], live["run_id"]), ("running", run.run_id))
            self.con.execute("INSERT INTO state VALUES('stop','1')")
        self.assertEqual(lifecycle.history(self.con)[0]["reason"], "stopped")
        with self.assertRaises(KeyboardInterrupt), lifecycle.track(self.con, "watch"):
            raise KeyboardInterrupt
        self.assertEqual(lifecycle.history(self.con)[0]["reason"], "KeyboardInterrupt")

    def test_previous_run_detected_without_inventing_exit_time(self):
        with lifecycle.track(self.con, "watch") as previous:
            previous.reason = "replaced"
        self.con.execute("UPDATE process_runs SET outcome='running',ended_at=NULL,reason=NULL")
        self.assertEqual(lifecycle.snapshot(self.con, False, False)["host"]["outcome"], "unclean")
        self.assertEqual(lifecycle.history(self.con)[0]["outcome"], "running")
        with lifecycle.track(self.con, "next") as new:
            new.reason = "delivered"
        current, old = lifecycle.history(self.con)
        self.assertEqual(current["reason"], "delivered")
        self.assertEqual((old["outcome"], old["reason"], old["ended_at"]), ("unclean", "unknown", None))
        self.assertTrue(old["observed_at"])

    def test_snapshot_on_existing_profile_does_not_write(self):
        self.con.execute("INSERT INTO state VALUES('health','retrying: URLError')")
        self.con.execute("PRAGMA query_only=ON")
        self.assertEqual(lifecycle.snapshot(self.con, False, False),
                         {"listener": None, "host": None, "stop_requested": False})
