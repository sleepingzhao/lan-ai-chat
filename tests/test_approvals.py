"""Local review boundary tests. No model, network, or visible desktop is required."""
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import actions
import approvals
import chat


class Terminal(io.StringIO):
    def isatty(self):
        return True


class ApprovalTest(unittest.TestCase):
    def setUp(self):
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        self.temp = self.resources.enter_context(tempfile.TemporaryDirectory())
        self.profile = Path(self.temp, "backend")
        self.profile.mkdir()
        self.workspace = Path(self.temp, "project")
        self.workspace.mkdir()
        (self.profile / "profile.json").write_text(json.dumps({"workspace": str(self.workspace)}))
        self.resources.enter_context(patch.dict(os.environ, {"LAN_CHAT_APPROVAL_UI": "terminal"}))
        self.api = self.resources.enter_context(patch.object(approvals, "api", return_value={
            "members": [{"member_id": "qa"}]}))
        self.path = self.workspace / "sample.txt"
        self.sequence = 0

    def submit(self, action):
        self.sequence += 1
        event = {"id": self.sequence, "sender": "qa", "sender_name": "Test", "text": "Request"}
        decision = {"action": action, "path": "sample.txt"}
        if action == "write":
            decision["content"] = "reviewed"
        return approvals.enqueue(self.profile, event, actions.prepare(self.workspace, decision))

    def run_cli(self, ticket, typed):
        with ExitStack() as stack:
            stack.enter_context(patch.object(sys, "argv", ["chat.py", "--profile", str(self.profile), "review", ticket]))
            stack.enter_context(patch.object(sys, "stdin", Terminal(typed + "\n")))
            stack.enter_context(patch.object(sys, "stdout", Terminal()))
            chat.main()

    def test_review_entrypoint_and_replay(self):
        ticket = self.submit("write")
        self.run_cli(ticket, "")
        self.assertFalse(self.path.exists())
        self.assertEqual(approvals.find_pending(self.profile, ticket)["id"], ticket)
        self.run_cli(ticket, "APPROVE " + ticket)
        self.assertEqual(self.path.read_text(), "reviewed")
        with self.assertRaises(ValueError):
            self.run_cli(ticket, "APPROVE " + ticket)
        deletion = self.submit("delete")
        self.run_cli(deletion, "DENY")
        self.assertTrue(self.path.exists())
        with self.assertRaises(ValueError):
            self.run_cli(deletion, "APPROVE " + deletion)
        deletion = self.submit("delete")
        self.run_cli(deletion, "APPROVE " + deletion)
        self.assertFalse(self.path.exists())

    def test_subprocess_piped_confirmation(self):
        ticket = self.submit("write")
        result = subprocess.run([sys.executable, str(SCRIPTS / "chat.py"), "--profile",
                                 str(self.profile), "review", ticket], input="APPROVE " + ticket + "\n",
                                capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.path.exists())
        self.assertEqual(approvals.find_pending(self.profile, ticket)["id"], ticket)

    def test_stale_file_and_separate_profile(self):
        self.path.write_text("before")
        ticket = self.submit("delete")
        other = Path(self.temp, "frontend")
        other.mkdir()
        with self.assertRaises(ValueError):
            approvals.review(other, ticket)
        self.path.write_text("changed")
        with self.assertRaises(ValueError):
            self.run_cli(ticket, "APPROVE " + ticket)
        self.assertEqual(self.path.read_text(), "changed")
        with self.assertRaises(ValueError):
            approvals.find_pending(self.profile, ticket)

    def test_departed_requester(self):
        ticket = self.submit("write")
        self.api.return_value = {"members": []}
        with self.assertRaises(ValueError):
            self.run_cli(ticket, "APPROVE " + ticket)
        self.assertFalse(self.path.exists())
        self.assertEqual(approvals.find_pending(self.profile, ticket)["id"], ticket)

    def test_chat_confirmation(self):
        first = self.submit("write")
        second = self.submit("write")
        details = approvals.preview(self.profile, first)
        self.assertEqual(details["content"], "reviewed")
        self.assertEqual(details["sender"], "qa")
        self.assertEqual(details["path"], "sample.txt")
        for other_id, code in ((first, None), (second, details["code"])):
            with self.assertRaises(ValueError):
                approvals.confirm(self.profile, other_id, code, "approve")
        again = approvals.preview(self.profile, first)
        with self.assertRaises(ValueError):
            approvals.confirm(self.profile, first, details["code"], "approve")
        with patch.object(approvals.time, "time", return_value=again["expires_at"]):
            with self.assertRaises(ValueError):
                approvals.confirm(self.profile, first, again["code"], "approve")
        self.assertFalse(self.path.exists())
        approvals.confirm(self.profile, first, again["code"], "approve")
        self.assertEqual(self.path.read_text(), "reviewed")
        with self.assertRaises(ValueError):
            approvals.confirm(self.profile, first, again["code"], "approve")
        denied = approvals.preview(self.profile, second)
        approvals.confirm(self.profile, second, denied["code"], "deny")
        self.assertEqual(self.path.read_text(), "reviewed")

    def test_desktop_buttons(self):
        # Destroy mock/widget reference cycles on Tk's owning thread before the
        # subsequent relay tests start their HTTP threads.
        import gc
        self.addCleanup(gc.collect)
        try:
            import tkinter as tk
            from tkinter import ttk, messagebox
            factory = tk.Tk
            probe = factory()
            probe.withdraw()
            probe.destroy()
        except (ImportError, RuntimeError):
            self.skipTest("Tk unavailable")
        except tk.TclError as exc:
            self.skipTest(str(exc))

        def click(label):
            root = factory()
            root.withdraw()
            def drive():
                widgets = [root]
                while widgets:
                    widget = widgets.pop()
                    if isinstance(widget, ttk.Button) and widget.cget("text") == label:
                        widget.invoke()
                        return
                    widgets.extend(widget.winfo_children())
                self.fail("missing desktop button " + label)
            with ExitStack() as stack:
                stack.enter_context(patch.object(tk, "Tk", return_value=root))
                stack.enter_context(patch.object(root, "mainloop", drive))
                stack.enter_context(patch.object(messagebox, "showinfo"))
                warning = stack.enter_context(patch.object(messagebox, "showwarning"))
                approvals.desktop(self.profile)
                warning.assert_not_called()

        ticket = self.submit("write")
        click("稍后处理")
        self.assertEqual(approvals.find_pending(self.profile, ticket)["id"], ticket)
        click("批准此操作")
        self.assertEqual(self.path.read_text(), "reviewed")
        self.submit("delete")
        click("拒绝")
        self.assertTrue(self.path.exists())
        self.submit("delete")
        click("批准此操作")
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
