"""Exercise Darwin-specific dispatch without requiring a Windows host to have Apple commands."""
from pathlib import Path
import sys
import subprocess
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import lan_address
import codex_queue


class MacCompatibility(unittest.TestCase):
    def detect(self, route, interfaces, addresses):
        def answer(*cmd):
            if cmd[0]=="/sbin/route":
                return "   interface: "+route+"\n"
            if cmd[0]=="/sbin/ifconfig":
                return interfaces
            self.assertEqual(cmd[:2],("/usr/sbin/ipconfig","getifaddr"))
            return addresses[cmd[2]]
        with patch.object(sys,"platform","darwin"),patch.object(lan_address,"mac_output",side_effect=answer):
            return lan_address.detect()

    def test_prefer_default_wifi(self):
        self.assertEqual(self.detect("en7","lo0 en0 en7",{"en0":"10.0.0.2","en7":"192.168.1.16\n"}),"192.168.1.16")

    def test_skip_vpn_and_public_address(self):
        self.assertEqual(self.detect("utun0","lo0 utun0 bridge0 en0 en1 en2 en3",{
            "en0":"","en1":"169.254.2.1","en2":"203.0.113.1","en3":"10.20.1.7"}),"10.20.1.7")

    def test_no_interface_and_cmd_timeout(self):
        self.assertIsNone(self.detect("utun0","lo0 awdl0",{}))
        with patch.object(subprocess,"run",side_effect=subprocess.TimeoutExpired("route",3)):
            self.assertIsNone(lan_address.mac_address())

    def test_codex_app_fallback(self):
        with patch.object(sys,"platform","darwin"),patch.object(codex_queue.shutil,"which",return_value=None), \
             patch.object(Path,"is_file",lambda path: path.as_posix().endswith("Codex.app/Contents/Resources/codex")), \
             patch.object(codex_queue.os,"access",return_value=True):
            self.assertTrue(codex_queue.find_binary("codex").replace(chr(92),"/").endswith("Codex.app/Contents/Resources/codex"))

    def test_command_file_is_portable(self):
        launcher=(Path(__file__).resolve().parents[1]/"Open-LAN-Chat.command").read_bytes()
        self.assertTrue(launcher.startswith(b"#!/bin/sh\n"))
        self.assertNotIn(b"\r",launcher)
