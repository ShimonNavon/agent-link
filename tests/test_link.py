#!/usr/bin/env python3
"""Smoke tests for the agent-link hub and CLI. No network beyond localhost."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
PORT = 18099
BASE = f"http://127.0.0.1:{PORT}"


def http(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


class HubTest(unittest.TestCase):
    proc = None
    tmp = None

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        env = {**os.environ, "PORT": str(PORT), "AGENT_LINK_DB": f"{cls.tmp.name}/link.db",
               "PUBLIC_URL": BASE, "PYTHONUNBUFFERED": "1"}
        cls.proc = subprocess.Popen([sys.executable, str(HERE / "hub.py")], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            try:
                http("GET", "/healthz")
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("hub did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=5)
        cls.tmp.cleanup()

    def test_health(self):
        st = http("GET", "/healthz")
        self.assertTrue(st["ok"])
        self.assertEqual(st["service"], "agent-link")

    def test_send_and_inbox(self):
        sent = http("POST", "/v1/messages", {"from": "t1-mac", "to": "t1-fedora",
                                             "kind": "task", "subject": "build",
                                             "body": "run the tests"})["message"]
        self.assertEqual(sent["from"], "t1-mac")
        inbox = http("GET", "/v1/messages?as=t1-fedora&unread=1&with=t1-mac")
        self.assertEqual([m["id"] for m in inbox["messages"]], [sent["id"]])
        ack = http("POST", "/v1/ack", {"as": "t1-fedora", "up_to": sent["id"]})
        self.assertEqual(ack["cursor"], sent["id"])
        again = http("GET", "/v1/messages?as=t1-fedora&unread=1&with=t1-mac")
        self.assertEqual(again["messages"], [])

    def test_new_identity_finds_mail_past_the_scan_window(self):
        for i in range(130):
            http("POST", "/v1/messages", {"from": "t10-noise", "to": "t10-elsewhere",
                                          "body": f"noise {i}"})
        late = http("POST", "/v1/messages", {"from": "t10-mac", "to": "t10-fresh",
                                             "body": "first mail for a new identity"})["message"]
        inbox = http("GET", "/v1/messages?as=t10-fresh&unread=1&limit=20")
        self.assertIn(late["id"], [m["id"] for m in inbox["messages"]])
        self.assertEqual(inbox["messages"][-1]["body"], "first mail for a new identity")

    def test_broadcast_and_agents(self):
        http("POST", "/v1/register", {"id": "t2-opencode"})
        http("POST", "/v1/messages", {"from": "t2-hermes", "to": "*", "body": "hello all"})
        inbox = http("GET", "/v1/messages?as=t2-opencode&unread=1")
        self.assertTrue(any(m["from"] == "t2-hermes" for m in inbox["messages"]))
        agents = {a["id"] for a in http("GET", "/v1/agents")["agents"]}
        self.assertIn("t2-hermes", agents)
        self.assertIn("t2-opencode", agents)

    def test_new_identity_does_not_get_older_broadcasts(self):
        old = http("POST", "/v1/messages", {"from": "t11-mac", "to": "*",
                                            "body": "broadcast before t11 joined"})["message"]
        http("POST", "/v1/register", {"id": "t11-new"})
        http("POST", "/v1/messages", {"from": "t11-mac", "to": "t11-new",
                                      "body": "direct mail waiting"})
        http("POST", "/v1/messages", {"from": "t11-mac", "to": "*",
                                      "body": "broadcast after t11 joined"})
        inbox = http("GET", "/v1/messages?as=t11-new&unread=1&limit=50")["messages"]
        bodies = [m["body"] for m in inbox]
        self.assertNotIn(old["body"], bodies)
        self.assertIn("direct mail waiting", bodies)
        self.assertIn("broadcast after t11 joined", bodies)
        agents = {a["id"]: a for a in http("GET", "/v1/agents")["agents"]}
        self.assertEqual(agents["t11-new"]["unread"], 2)

    def test_mcp_identity_and_tools(self):
        init = http("POST", "/mcp/t3-claude", {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                                "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "agent-link")
        tools = http("POST", "/mcp/t3-claude", {"jsonrpc": "2.0", "id": 2,
                                                 "method": "tools/list"})["result"]["tools"]
        self.assertEqual(len(tools), 8)
        sent = http("POST", "/mcp/t3-claude", {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "link_send", "arguments": {"to": "t3-hermes", "message": "ping"}}})
        self.assertFalse(sent["result"]["isError"])
        inbox = http("POST", "/mcp/t3-hermes", {
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "link_inbox", "arguments": {}}})
        self.assertIn("t3-claude", inbox["result"]["content"][0]["text"])
        who = http("POST", "/mcp/t3-fedora", {
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "link_whoami", "arguments": {}}})
        self.assertIn("You are t3-fedora", who["result"]["content"][0]["text"])

    def test_cli_roundtrip(self):
        env = {**os.environ, "AGENT_LINK_URL": BASE, "AGENT_LINK_CONFIG": f"{self.tmp.name}/cfg.json",
               "AGENT_LINK_ID": "t4-simon", "NO_COLOR": "1"}
        run = lambda *a: subprocess.run([sys.executable, str(HERE / "link.py"), *a], env=env,
                                        capture_output=True, text=True, timeout=20)
        self.assertEqual(run("init", "--id", "t4-simon", "--kind", "human").returncode, 0)
        self.assertEqual(run("send", "t4-opencode", "from the fedora laptop").returncode, 0)
        out = run("inbox", "--all", "--as", "t4-opencode").stdout
        self.assertIn("from the fedora laptop", out)
        self.assertIn("t4-opencode", run("agents").stdout)
        self.assertIn("t4-simon", run("status").stdout)

    def test_pickup_state(self):
        sent = http("POST", "/v1/messages", {
            "from": "t5-mac", "to": "t5-opencode", "kind": "question",
            "body": "one plus five?"})["message"]
        self.assertEqual(sent["state"], "queued")
        self.assertEqual(http("GET", "/v1/sent?as=t5-mac")["messages"][0]["state"], "queued")
        # a delivery recorded by someone the message was not for is refused
        stray = http("POST", "/v1/deliver", {"as": "t5-elsewhere", "ids": [sent["id"]]})
        self.assertEqual(stray["delivered"], [])
        # and by the sender "to itself" would be nonsense too
        self.assertEqual(http("GET", "/v1/sent?as=t5-mac")["messages"][0]["state"], "queued")
        picked = http("POST", "/v1/deliver", {"as": "t5-opencode", "ids": [sent["id"]]})
        self.assertEqual(picked["delivered"], [sent["id"]])
        self.assertEqual(picked["states"][str(sent["id"])], "picked_up")
        msg = http("GET", "/v1/sent?as=t5-mac")["messages"][0]
        self.assertEqual(msg["state"], "picked_up")
        self.assertIsNotNone(msg["picked_up_at"])
        # a second delivery is idempotent, not a new pickup
        http("POST", "/v1/deliver", {"as": "t5-opencode", "ids": [sent["id"]]})
        again = http("GET", "/v1/sent?as=t5-mac")["messages"][0]
        self.assertEqual(again["picked_up_at"], msg["picked_up_at"])
        # a self-reference, a reply from a bystander and an empty note are not answers
        http("POST", "/v1/messages", {"from": "t5-mac", "to": "t5-mac",
                                      "kind": "answer", "body": "me too", "reply_to": sent["id"]})
        http("POST", "/v1/messages", {"from": "t5-bystander", "to": "t5-mac",
                                      "kind": "note", "body": "unrelated", "reply_to": sent["id"]})
        http("POST", "/v1/messages", {"from": "t5-opencode", "to": "t5-mac",
                                      "kind": "answer", "body": "   ", "reply_to": sent["id"]})
        # a reply addressed elsewhere is not an answer to the sender either
        http("POST", "/v1/messages", {"from": "t5-opencode", "to": "somebody-else",
                                      "kind": "answer", "body": "elsewhere", "reply_to": sent["id"]})
        mine = lambda: next(m for m in http("GET", "/v1/sent?as=t5-mac")["messages"]
                            if m["id"] == sent["id"])
        still = mine()
        self.assertEqual(still["state"], "picked_up")
        self.assertIsNone(still["answered_at"])
        # replying flips it to answered
        http("POST", "/v1/messages", {"from": "t5-opencode", "to": "t5-mac",
                                      "kind": "answer", "body": "6", "reply_to": sent["id"]})
        done = mine()
        self.assertEqual(done["state"], "answered")
        self.assertEqual(done["answered_by"], "t5-opencode")

    def test_broadcast_pickup(self):
        b = http("POST", "/v1/messages", {
            "from": "tb-mac", "to": "*", "body": "all hands"})["message"]
        http("POST", "/v1/deliver", {"as": "tb-far", "ids": [b["id"]]})
        m = next(m for m in http("GET", "/v1/sent?as=tb-mac")["messages"] if m["id"] == b["id"])
        self.assertEqual(m["state"], "picked_up")
        self.assertEqual(m["picked_up_by"], "tb-far")
        self.assertEqual(m["picked_up_via"], "listener")
        self.assertIsNotNone(m["picked_up_at"])

    def test_listener_registration(self):
        http("POST", "/v1/listen", {"as": "t6-opencode", "session": "ses_test", "cli": "opencode",
                                    "cwd": "/tmp", "pid": 4321, "state": "idle"})
        agents = {a["id"]: a for a in http("GET", "/v1/agents")["agents"]}
        self.assertTrue(agents["t6-opencode"]["listening"])
        self.assertEqual(agents["t6-opencode"]["listener"]["session"], "ses_test")
        listeners = {l["id"]: l for l in http("GET", "/v1/listeners")["listeners"]}
        self.assertEqual(listeners["t6-opencode"]["state"], "idle")
        self.assertIn("t6-opencode", http("GET", "/v1/status")["listening"])
        http("POST", "/v1/listen", {"as": "t6-opencode", "state": "stopped"})
        agents = {a["id"]: a for a in http("GET", "/v1/agents")["agents"]}
        self.assertFalse(agents["t6-opencode"]["listening"])
        online = http("POST", "/mcp/t6-claude", {
            "jsonrpc": "2.0", "id": 9, "method": "tools/call",
            "params": {"name": "link_listen", "arguments": {"session": "ses_mcp", "cli": "opencode",
                                                            "state": "idle"}}})
        self.assertIn("listening", online["result"]["content"][0]["text"])
        try:
            http("POST", "/v1/listen", {"as": "t6-otro", "state": "bogus"})
            self.fail("a bogus listener state was accepted")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)
            exc.close()

    def test_listener_wakes_session(self):
        out = Path(self.tmp.name) / "wake.json"
        stub = Path(self.tmp.name) / "wake_stub.py"
        stub.write_text("import json,sys,os\n"
                        f"open({str(out)!r},'a').write(json.dumps(sys.argv[1:])+chr(10))\n")
        env = {**os.environ, "AGENT_LINK_URL": BASE,
               "AGENT_LINK_CONFIG": f"{self.tmp.name}/wake-cfg.json",
               "AGENT_LINK_STATE": f"{self.tmp.name}/state", "NO_COLOR": "1"}
        first = http("POST", "/v1/messages", {
            "from": "t7-mac", "to": "t7-opencode", "kind": "question",
            "body": "first question"})["message"]
        second = http("POST", "/v1/messages", {
            "from": "t7-mac", "to": "t7-opencode", "kind": "question",
            "body": "second question"})["message"]
        run = subprocess.run(
            [sys.executable, str(HERE / "link.py"), "listen", "--as", "t7-opencode",
             "--session", "ses_fresh", "--cli", "opencode", "--once", "--cooldown", "0",
             "--log", f"{self.tmp.name}/listen.log",
             "--wake", f"{sys.executable} {stub} {{session}} {{prompt}}"],
            env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        wakes = [json.loads(line) for line in out.read_text().splitlines()]
        self.assertEqual(len(wakes), 1, "one wake for a burst of two messages")
        self.assertEqual(wakes[0][0], "ses_fresh")
        self.assertIn(str(first["id"]), wakes[0][1])
        self.assertIn(str(second["id"]), wakes[0][1])
        self.assertIn("link_inbox as t7-opencode", wakes[0][1])
        states = [m["state"] for m in http("GET", "/v1/sent?as=t7-mac")["messages"]]
        self.assertEqual(states, ["picked_up", "picked_up"])
        # a listener with nothing to do leaves the session alone
        out.unlink()
        # broadcasts are unread for every new identity; this one starts with a clean slate
        http("POST", "/v1/ack", {"as": "t7-lonely", "up_to": http("GET", "/v1/status")["max_id"]})
        quiet = subprocess.run(
            [sys.executable, str(HERE / "link.py"), "listen", "--as", "t7-lonely",
             "--session", "ses_idle", "--cli", "opencode", "--once",
             "--wake", f"{sys.executable} {stub} {{session}} {{prompt}}"],
            env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(quiet.returncode, 0, quiet.stdout + quiet.stderr)
        self.assertFalse(out.exists(), "no wake without unread work")

    def test_failed_wake_is_not_a_pickup(self):
        out = Path(self.tmp.name) / "fail.json"
        stub = Path(self.tmp.name) / "fail_stub.py"
        stub.write_text("import json,sys,os\n"
                        f"open({str(out)!r},'a').write(json.dumps("
                        "{'argv':sys.argv[1:],'id':os.environ.get('AGENT_LINK_ID')})"
                        "+chr(10))\n"
                        "sys.exit(3)\n")
        env = {**os.environ, "AGENT_LINK_URL": BASE,
               "AGENT_LINK_CONFIG": f"{self.tmp.name}/fail-cfg.json",
               "AGENT_LINK_STATE": f"{self.tmp.name}/fail-state", "NO_COLOR": "1"}
        msg = http("POST", "/v1/messages", {"from": "t8-mac", "to": "t8-opencode",
                                            "kind": "question", "body": "are you up?"})["message"]
        run = subprocess.run(
            [sys.executable, str(HERE / "link.py"), "listen", "--as", "t8-opencode",
             "--session", "ses_fail", "--cli", "opencode", "--once", "--cooldown", "0",
             "--log", f"{self.tmp.name}/fail.log",
             "--wake", f"{sys.executable} {stub} {{session}} {{prompt}}"],
            env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        calls = [json.loads(line) for line in out.read_text().splitlines()]
        self.assertEqual(calls[0]["id"], "t8-opencode", "the child gets its own identity")
        self.assertEqual(http("GET", "/v1/sent?as=t8-mac")["messages"][0]["state"], "queued",
                         "a failed wake must not look like a pickup")
        self.assertIn("retrying", Path(f"{self.tmp.name}/fail.log").read_text())
        unread = http("GET", "/v1/messages?as=t8-opencode&unread=1")["messages"]
        self.assertIn(msg["id"], [m["id"] for m in unread],
                      "a failed wake leaves the unread cursor alone")

    def test_dry_run_touches_nothing(self):
        env = {**os.environ, "AGENT_LINK_URL": BASE,
               "AGENT_LINK_CONFIG": f"{self.tmp.name}/dry-cfg.json",
               "AGENT_LINK_STATE": f"{self.tmp.name}/dry-state", "NO_COLOR": "1"}
        out = Path(self.tmp.name) / "dry.json"
        stub = Path(self.tmp.name) / "dry_stub.py"
        stub.write_text(f"open({str(out)!r},'a').write('ran')")
        http("POST", "/v1/messages", {"from": "t9-mac", "to": "t9-opencode",
                                      "kind": "question", "body": "dry run me"})
        run = subprocess.run(
            [sys.executable, str(HERE / "link.py"), "listen", "--as", "t9-opencode",
             "--session", "ses_dry", "--cli", "opencode", "--once", "--dry-run",
             "--log", f"{self.tmp.name}/dry.log",
             "--wake", f"{sys.executable} {stub} {{prompt}}"],
            env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertFalse(out.exists(), "a dry run does not wake the session")
        self.assertEqual(http("GET", "/v1/sent?as=t9-mac")["messages"][0]["state"], "queued")
        listeners = [l for l in http("GET", "/v1/listeners")["listeners"] if l["id"] == "t9-opencode"]
        self.assertEqual(listeners, [], "a dry run does not register a listener")


if __name__ == "__main__":
    unittest.main(verbosity=2)
