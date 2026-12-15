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
        self.assertEqual(len(tools), 18)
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

    def listen(self, who, session, state="idle"):
        return http("POST", "/v1/listen", {"as": who, "session": session, "cli": "opencode",
                                           "state": state})

    def test_work_ledger(self):
        t = http("POST", "/v1/work/tasks", {"as": "l-mac", "title": "fleet ledger",
                                            "outcome": "the board shows current steps",
                                            "ticket": "agent-link#3",
                                            "watchers": ["l-mac", "l-boss"]})["task"]
        self.assertEqual(t["state"], "queued")
        self.assertIsNone(t["current_step"])
        # no lease, no claim: a claim must name the session that will own the work
        try:
            http("POST", f"/v1/work/tasks/{t['id']}/claim", {
                "as": "l-agent", "plan": ["read issue"]})
            self.fail("a claim without a lease was accepted")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)
            self.assertIn("lease", json.loads(exc.read())["error"])
            exc.close()
        self.listen("l-agent", "ses_1")
        claimed = http("POST", f"/v1/work/tasks/{t['id']}/claim", {
            "as": "l-agent", "lease": "ses_1",
            "plan": ["read issue", "implement", "tests"]})["task"]
        self.assertEqual(claimed["owner"], "l-agent")
        self.assertEqual(claimed["state"], "underway")
        self.assertEqual(claimed["current_step"], 1)
        self.assertEqual([s["state"] for s in claimed["steps"]],
                         ["active", "pending", "pending"])
        stepped = http("POST", f"/v1/work/tasks/{t['id']}/step", {
            "as": "l-agent", "lease": "ses_1", "note": "branch feat/work-ledger"})["task"]
        self.assertEqual(stepped["current_step"], 2)
        self.assertEqual([s["state"] for s in stepped["steps"]],
                         ["done", "active", "pending"])
        blocked = http("POST", f"/v1/work/tasks/{t['id']}/block", {
            "as": "l-agent", "lease": "ses_1",
            "reason": "deploy now or after review?"})["task"]
        self.assertEqual(blocked["state"], "blocked")
        self.assertIn("deploy now", blocked["decision"])
        listed = http("GET", "/v1/work/tasks?state=blocked")["tasks"]
        self.assertIn(t["id"], [x["id"] for x in listed])
        done = http("POST", f"/v1/work/tasks/{t['id']}/done", {
            "as": "l-agent", "lease": "ses_1",
            "evidence": ["branch feat/work-ledger", "tests 12/12"],
            "summary": "ledger core in place"})["task"]
        self.assertEqual(done["state"], "done")
        self.assertEqual(len(done["evidence"]), 2)
        kinds = [e["kind"] for e in http("GET", "/v1/work/events?since=0")["events"]]
        for kind in ("task.opened", "task.claimed", "step.active", "task.blocked",
                     "task.done"):
            self.assertIn(kind, kinds)
        # followers were told as it went, from the ledger, without polling
        told = [m for m in http("GET", "/v1/messages?as=l-boss&unread=1")["messages"]
                if m["kind"] == "status" and "fleet ledger" in m["subject"]]
        self.assertGreaterEqual(len(told), 3, "claim, step, block, done should notify a follower")
        self.assertTrue(any("DONE" in m["body"] for m in told))
        # and the same records are reachable over MCP for the coordinator
        board = http("POST", "/mcp/l-coord", {
            "jsonrpc": "2.0", "id": 21, "method": "tools/call",
            "params": {"name": "work_list", "arguments": {}}})
        text = board["result"]["content"][0]["text"]
        self.assertIn("fleet ledger", text)
        self.assertIn("done", text)
        full = http("POST", "/mcp/l-coord", {
            "jsonrpc": "2.0", "id": 22, "method": "tools/call",
            "params": {"name": "work_get", "arguments": {"task": t["id"]}}})
        self.assertIn("branch feat/work-ledger", full["result"]["content"][0]["text"])
        ev = http("POST", "/mcp/l-coord", {
            "jsonrpc": "2.0", "id": 23, "method": "tools/call",
            "params": {"name": "work_events", "arguments": {"since": 0}}})
        self.assertIn("task.done", ev["result"]["content"][0]["text"])

    def test_work_lease(self):
        t = http("POST", "/v1/work/tasks", {"as": "r-simon", "title": "lease regression",
                                            "watchers": ["r-simon", "r-coord"]})["task"]
        claim = lambda who, lease, plan=None: http(
            "POST", f"/v1/work/tasks/{t['id']}/claim",
            {"as": who, "lease": lease, "plan": plan or ["one", "two"]})
        # the owning session may re-run its own claim
        self.listen("w-one", "ses_a")
        claim("w-one", "ses_a")
        claim("w-one", "ses_a")
        # a lease label with no live listener for that identity is not proof of anything
        try:
            claim("w-nobody", "ses_a")
            self.fail("a claim was accepted from an identity with no registered listener")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)
            self.assertIn("not verified", json.loads(exc.read())["error"])
            exc.close()
        # the same agent identity in another session cannot take the lease
        for who, lease in (("w-one", "ses_b"), ("w-two", "ses_b"), ("w-one", "")):
            try:
                claim(who, lease)
                self.fail(f"{who}/{lease or '(no lease)'} escaped a live lease")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 400)
                self.assertIn("session", json.loads(exc.read())["error"])
                exc.close()
        # worker updates need that exact lease; a refusal writes no event
        before = len(http("GET", "/v1/work/events?since=0")["events"])
        for who, lease in (("w-one", ""), ("w-one", "ses_b"), ("w-two", "ses_a")):
            for action in ("step", "block", "done"):
                try:
                    http("POST", f"/v1/work/tasks/{t['id']}/{action}",
                         {"as": who, "lease": lease, "reason": "x", "summary": "x"})
                    self.fail(f"{action} accepted {who}/{lease or '(no lease)'}")
                except urllib.error.HTTPError as exc:
                    self.assertEqual(exc.code, 400)
                    exc.close()
        self.assertEqual(len(http("GET", "/v1/work/events?since=0")["events"]), before,
                         "a refused mutation must not append an event")
        # reassignment is explicit and authorized: neither a stranger nor a follower may move it
        for who in ("w-nine", "r-coord"):
            try:
                http("POST", f"/v1/work/tasks/{t['id']}/assign",
                     {"as": who, "owner": who})
                self.fail(f"{who} reassigned the task without authority")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 400)
                self.assertIn("requester", json.loads(exc.read())["error"])
                exc.close()
        # the requester may reassign; it releases the lease and returns the task to the queue
        moved = http("POST", f"/v1/work/tasks/{t['id']}/assign",
                     {"as": "r-simon", "owner": "w-two"})["task"]
        self.assertEqual(moved["state"], "queued")
        self.assertEqual(moved["owner"], "w-two")
        self.assertEqual(moved["lease"], "")
        try:
            http("POST", f"/v1/work/tasks/{t['id']}/step",
                 {"as": "w-one", "lease": "ses_a"})
            self.fail("the released session still mutated the task")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)
            exc.close()
        # and only a fresh claim by the new owner continues it
        self.listen("w-two", "ses_c")
        reclaim = claim("w-two", "ses_c", ["one", "two"])
        self.assertEqual(reclaim["task"]["lease"], "ses_c")
        self.assertEqual(reclaim["task"]["current_step"], 1)
        # the current owner may hand off explicitly
        handed = http("POST", f"/v1/work/tasks/{t['id']}/assign",
                      {"as": "w-two", "owner": "w-three"})["task"]
        self.assertEqual(handed["owner"], "w-three")
        self.assertEqual(handed["lease"], "")
        # replay is ordered and cursor-respecting
        events = http("GET", "/v1/work/events?since=0")["events"]
        seqs = [e["seq"] for e in events]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(seqs), len(set(seqs)))
        middle = seqs[len(seqs) // 2]
        later = http("GET", f"/v1/work/events?since={middle}")["events"]
        self.assertTrue(later)
        self.assertGreater(later[0]["seq"], middle)
        self.assertTrue(all(e["seq"] > middle for e in later))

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
