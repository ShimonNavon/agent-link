#!/usr/bin/env python3
"""agent-link hub: one message bus for the Mac, the Fedora laptop and every agent on them.

Three faces, one store:
  HTTP API   /v1/*        for scripts, the CLI and anything that speaks JSON
  MCP        /mcp         Streamable HTTP, so every coding agent gets link_* tools
  Page       /            a small live status page for people

Identity comes from the URL (/mcp/<agent-id>), the X-Agent-Id header, or an explicit
"from"/"as" field. Messages are store-and-forward: a machine that is asleep loses nothing.

Standard library only. Run:  AGENT_LINK_DB=./data/link.db python3 hub.py
"""
from __future__ import annotations

import ipaddress
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = Path(os.environ.get("AGENT_LINK_DB", "link.db"))
PUBLIC_URL = os.environ.get("PUBLIC_URL", f"http://localhost:{PORT}").rstrip("/")
STATIC_DIR = Path(os.environ.get("STATIC_DIR", Path(__file__).resolve().parent))
TOKEN = os.environ.get("AGENT_LINK_TOKEN", "")
ALLOWED_HOSTS = {
    h.strip().lower() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()
}
ALLOWED_HOSTS.update({"localhost", "127.0.0.1", "::1"})
ALLOWED_HOSTS.add(urllib.parse.urlsplit(PUBLIC_URL).hostname or "localhost")
VERSION = "1.0.0"
PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]
PRESENCE_SECONDS = float(os.environ.get("PRESENCE_SECONDS", "300"))
LISTEN_SECONDS = float(os.environ.get("LISTEN_SECONDS", "90"))
KINDS = {"note", "task", "question", "answer", "handoff", "result", "status"}
LISTEN_STATES = {"idle", "working", "error", "stopped"}
TASK_STATES = {"queued", "underway", "blocked", "review", "done", "cancelled"}
STEP_STATES = {"pending", "active", "done", "skipped"}

INSTRUCTIONS = (
    "agent-link is the message bus between Simon's Mac, the Fedora laptop (host 'home') and the "
    "coding agents on both. Call link_whoami first to see your identity, link_agents to see who "
    "else is here, then link_send to hand work to another agent or machine and link_inbox to pick "
    "up what others sent. Messages persist until acknowledged, so the other side can be offline."
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS participants (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL DEFAULT '',
  machine TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT 'agent',
  description TEXT NOT NULL DEFAULT '',
  first_seen REAL NOT NULL,
  last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  sender TEXT NOT NULL,
  recipients TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'note',
  subject TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL DEFAULT '',
  meta TEXT NOT NULL DEFAULT '{}',
  reply_to INTEGER
);
CREATE INDEX IF NOT EXISTS messages_ts ON messages(ts);
CREATE TABLE IF NOT EXISTS cursors (
  participant TEXT PRIMARY KEY,
  last_id INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS deliveries (
  message_id INTEGER NOT NULL,
  agent TEXT NOT NULL,
  ts REAL NOT NULL,
  via TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (message_id, agent)
);
CREATE INDEX IF NOT EXISTS deliveries_ts ON deliveries(ts);
CREATE TABLE IF NOT EXISTS listeners (
  id TEXT PRIMARY KEY,
  session TEXT NOT NULL DEFAULT '',
  cli TEXT NOT NULL DEFAULT '',
  cwd TEXT NOT NULL DEFAULT '',
  pid INTEGER,
  state TEXT NOT NULL DEFAULT 'idle',
  detail TEXT NOT NULL DEFAULT '',
  since REAL NOT NULL,
  last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT NOT NULL,
  outcome TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'queued',
  owner TEXT NOT NULL DEFAULT '',
  lease TEXT NOT NULL DEFAULT '',
  requester TEXT NOT NULL DEFAULT '',
  watchers TEXT NOT NULL DEFAULT '[]',
  evidence TEXT NOT NULL DEFAULT '[]',
  decision TEXT NOT NULL DEFAULT '',
  ticket TEXT NOT NULL DEFAULT '',
  created REAL NOT NULL,
  updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS task_steps (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task INTEGER NOT NULL,
  n INTEGER NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'pending',
  note TEXT NOT NULL DEFAULT '',
  created REAL NOT NULL,
  updated REAL NOT NULL,
  UNIQUE(task, n)
);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  kind TEXT NOT NULL,
  task INTEGER,
  actor TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS event_cursors (
  participant TEXT PRIMARY KEY,
  last_seq INTEGER NOT NULL DEFAULT 0
);
"""


def now() -> float:
    return time.time()


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(*parts) -> None:
    print(time.strftime("%H:%M:%S"), *parts, file=sys.stderr, flush=True)


class Store:
    """SQLite behind one lock. Traffic is tiny; correctness beats cleverness."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.lock:
            self.db.executescript(SCHEMA)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.commit()
        self.started = now()

    def touch(self, ident: str, name: str = "", machine: str = "", kind: str = "",
              description: str = "") -> dict:
        if not ident:
            raise ValueError("an identity is required")
        ident = ident.strip()
        with self.lock:
            row = self.db.execute("SELECT * FROM participants WHERE id=?", (ident,)).fetchone()
            ts = now()
            if row is None:
                self.db.execute(
                    "INSERT INTO participants(id,name,machine,kind,description,first_seen,last_seen)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (ident, name or ident, machine or ident.split("-")[0],
                     kind or ("human" if ident.endswith("simon") else "agent"),
                     description, ts, ts),
                )
            else:
                self.db.execute(
                    "UPDATE participants SET name=?,machine=?,kind=?,description=?,last_seen=?"
                    " WHERE id=?",
                    (name or row["name"], machine or row["machine"], kind or row["kind"],
                     description or row["description"], ts, ident),
                )
            self.db.commit()
            row = self.db.execute("SELECT * FROM participants WHERE id=?", (ident,)).fetchone()
        return dict(row)

    def agents(self) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM participants ORDER BY kind, id").fetchall()
            cursors = {r["participant"]: r["last_id"] for r in
                       self.db.execute("SELECT * FROM cursors").fetchall()}
            listens = {r["id"]: self._listener(r) for r in
                       self.db.execute("SELECT * FROM listeners").fetchall()}
        ts = now()
        out = []
        for r in rows:
            d = dict(r)
            d["online"] = (ts - d["last_seen"]) < PRESENCE_SECONDS
            d["first_seen"] = iso(d["first_seen"])
            d["last_seen"] = iso(d["last_seen"])
            d["unread"] = max(0, self._unread_after(d["id"], cursors.get(d["id"], 0), 1000))
            d["cursor"] = cursors.get(d["id"], 0)
            listener = listens.get(d["id"])
            d["listening"] = bool(listener and listener["listening"])
            d["listener"] = listener
            out.append(d)
        return out

    def _joined(self, ident: str) -> float:
        """When the identity first registered; broadcasts before that were not for it."""
        with self.lock:
            row = self.db.execute("SELECT first_seen FROM participants WHERE id=?",
                                  (ident,)).fetchone()
        return row["first_seen"] if row else float("inf")

    def _addressed(self, ident: str, sender: str, recips: list, ts: float,
                   joined: float) -> bool:
        if sender == ident:
            return False
        if ident in recips:
            return True
        return "*" in recips and ts >= joined

    def _unread_after(self, ident: str, cursor: int, limit: int) -> int:
        joined = self._joined(ident)
        with self.lock:
            rows = self.db.execute(
                "SELECT id,sender,recipients,ts FROM messages WHERE id>? ORDER BY id DESC LIMIT ?",
                (cursor, limit),
            ).fetchall()
        return sum(1 for r in rows if self._addressed(
            ident, r["sender"], json.loads(r["recipients"]), r["ts"], joined))

    def send(self, sender: str, to, kind: str, subject: str, body: str,
             meta: dict | None = None, reply_to: int | None = None) -> dict:
        if isinstance(to, str):
            to = [to]
        recips = sorted({str(t).strip() for t in to if str(t).strip()})
        if not recips:
            raise ValueError("'to' must name at least one recipient, or '*'")
        kind = (kind or "note").lower()
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {sorted(KINDS)}")
        payload = json.dumps(meta or {}, ensure_ascii=False)
        with self.lock:
            cur = self.db.execute(
                "INSERT INTO messages(ts,sender,recipients,kind,subject,body,meta,reply_to)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (now(), sender, json.dumps(recips), kind, subject or "", body or "", payload,
                 reply_to),
            )
            self.db.commit()
            mid = cur.lastrowid
            row = self.db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
        return self.annotate([self._message(row)])[0]

    def inbox(self, ident: str, unread_only: bool, limit: int, since_id: int,
              with_id: str | None) -> list[dict]:
        cursor = self.cursor(ident)
        floor = cursor if unread_only else max(since_id, 0)
        scan = max(limit * 4, 100)
        joined = self._joined(ident)
        out: list[dict] = []
        last = floor
        while len(out) < limit:
            with self.lock:
                rows = self.db.execute(
                    "SELECT * FROM messages WHERE id>? ORDER BY id ASC LIMIT ?", (last, scan)
                ).fetchall()
            if not rows:
                break
            for r in rows:
                last = r["id"]
                recips = json.loads(r["recipients"])
                if not self._addressed(ident, r["sender"], recips, r["ts"], joined):
                    continue
                if with_id and with_id not in ("*", r["sender"]) and with_id not in recips:
                    continue
                out.append(self._message(r))
            if len(rows) < scan:
                break
        return self.annotate(out[-limit:])

    def cursor(self, ident: str) -> int:
        with self.lock:
            row = self.db.execute("SELECT last_id FROM cursors WHERE participant=?",
                                  (ident,)).fetchone()
        return row["last_id"] if row else 0

    def ack(self, ident: str, up_to: int) -> int:
        with self.lock:
            row = self.db.execute("SELECT last_id FROM cursors WHERE participant=?",
                                  (ident,)).fetchone()
            current = row["last_id"] if row else 0
            target = max(current, min(int(up_to), self._max_id()))
            self.db.execute(
                "INSERT INTO cursors(participant,last_id) VALUES(?,?)"
                " ON CONFLICT(participant) DO UPDATE SET last_id=excluded.last_id",
                (ident, target),
            )
            self.db.commit()
        return target

    # ---------- pickup tracking

    def deliver(self, ident: str, ids, via: str = "") -> list[int]:
        """Record that these messages were handed to a running session. Idempotent:
        the first delivery keeps its timestamp, later ones only refresh nothing."""
        ident = (ident or "").strip()
        if not ident:
            raise ValueError("an identity is required")
        wanted = []
        for raw in ids or []:
            try:
                mid = int(raw)
            except (TypeError, ValueError):
                raise ValueError(f"bad message id {raw!r}") from None
            wanted.append(mid)
        if not wanted:
            raise ValueError("ids must name at least one message")
        placed = []
        with self.lock:
            for mid in wanted:
                row = self.db.execute("SELECT id,sender,recipients FROM messages WHERE id=?",
                                      (mid,)).fetchone()
                if row is None:
                    continue
                recips = json.loads(row["recipients"])
                if row["sender"] == ident or ("*" not in recips and ident not in recips):
                    continue
                self.db.execute(
                    "INSERT OR IGNORE INTO deliveries(message_id,agent,ts,via) VALUES(?,?,?,?)",
                    (mid, ident, now(), via or ""),
                )
                placed.append(mid)
            self.db.commit()
        return placed

    def deliveries_of(self, ids) -> dict[int, dict]:
        """The first receipt row wins as a whole: its agent, time and route belong together."""
        ids = [int(i) for i in ids if i is not None]
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        with self.lock:
            rows = self.db.execute(
                f"SELECT message_id, agent, ts, via FROM deliveries"
                f" WHERE message_id IN ({marks}) ORDER BY message_id, ts, rowid", ids,
            ).fetchall()
        first: dict[int, dict] = {}
        for r in rows:
            first.setdefault(r["message_id"], {"at": iso(r["ts"]), "agent": r["agent"],
                                               "via": r["via"]})
        return first

    def replies_to(self, originals: list[dict]) -> dict[int, dict]:
        """An answer is a later, non-empty message from an intended recipient of the original,
        addressed back to its sender. A self-reference, an empty note or a reply from someone the
        message was never sent to does not count."""
        by_id = {m["id"]: m for m in originals if m.get("from")}
        ids = list(by_id)
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        with self.lock:
            rows = self.db.execute(
                f"SELECT * FROM messages WHERE reply_to IN ({marks}) ORDER BY id", ids,
            ).fetchall()
        found: dict[int, dict] = {}
        for r in rows:
            orig = by_id[r["reply_to"]]
            if r["sender"] == orig["from"]:
                continue
            recips = json.loads(r["recipients"])
            orig_recips = orig["recipients"]
            if r["sender"] not in orig_recips and "*" not in orig_recips:
                continue
            if orig["from"] not in recips and "*" not in recips:
                continue
            if not (r["body"] or "").strip():
                continue
            found.setdefault(r["reply_to"], {"id": r["id"], "at": iso(r["ts"]),
                                             "from": r["sender"]})
        return found

    def annotate(self, msgs: list[dict]) -> list[dict]:
        """queued → picked_up → answered, so a sender can see how far a handoff got."""
        marks = self.deliveries_of([m["id"] for m in msgs])
        answers = self.replies_to(msgs)
        for m in msgs:
            mark = marks.get(m["id"])
            answer = answers.get(m["id"])
            m["picked_up_at"] = mark["at"] if mark else None
            m["picked_up_by"] = mark["agent"] if mark else None
            m["picked_up_via"] = mark["via"] if mark else None
            m["answered_at"] = answer["at"] if answer else None
            m["answered_by"] = answer["from"] if answer else None
            m["state"] = "answered" if answer else ("picked_up" if mark else "queued")
        return msgs

    def sent(self, sender: str, limit: int = 20) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM messages WHERE sender=? ORDER BY id DESC"
                                   " LIMIT ?", (sender, limit)).fetchall()
        return self.annotate([self._message(r) for r in rows])

    # ---------- listeners

    def listener(self, ident: str, session: str = "", cli: str = "", cwd: str = "",
                 pid: int | None = None, state: str = "", detail: str = "") -> dict:
        ident = (ident or "").strip()
        if not ident:
            raise ValueError("an identity is required")
        state = (state or "").lower()
        if state and state not in LISTEN_STATES:
            raise ValueError(f"state must be one of {sorted(LISTEN_STATES)}")
        with self.lock:
            te = now()
            row = self.db.execute("SELECT * FROM listeners WHERE id=?", (ident,)).fetchone()
            if row is None:
                self.db.execute(
                    "INSERT INTO listeners(id,session,cli,cwd,pid,state,detail,since,last_seen)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (ident, session, cli, cwd, pid, state or "idle", detail, te, te),
                )
            else:
                self.db.execute(
                    "UPDATE listeners SET session=?,cli=?,cwd=?,pid=?,state=?,detail=?,last_seen=?"
                    " WHERE id=?",
                    (session or row["session"], cli or row["cli"], cwd or row["cwd"],
                     pid if pid is not None else row["pid"], state or row["state"],
                     detail or row["detail"], te, ident),
                )
            self.db.commit()
            row = self.db.execute("SELECT * FROM listeners WHERE id=?", (ident,)).fetchone()
        self.touch(ident)
        return self._listener(row)

    def _listener(self, row: sqlite3.Row) -> dict:
        d = dict(row)
        ts = now()
        d["age_seconds"] = round(ts - d["last_seen"], 1)
        d["listening"] = d["state"] in ("idle", "working") and d["age_seconds"] < LISTEN_SECONDS
        d["since"], d["last_seen"] = iso(d["since"]), iso(d["last_seen"])
        return d

    def listeners(self) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM listeners ORDER BY id").fetchall()
        return [self._listener(r) for r in rows]

    # ---------- work ledger

    def events_since(self, seq: int, limit: int = 100) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT ?",
                                   (int(seq), limit)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["ts"] = iso(d["ts"])
            d["detail"] = json.loads(d["detail"] or "{}")
            out.append(d)
        return out

    def _task_row(self, task_id) -> sqlite3.Row:
        try:
            task_id = int(task_id)
        except (TypeError, ValueError):
            raise ValueError(f"bad task id {task_id!r}") from None
        with self.lock:
            row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise ValueError(f"no task {task_id}")
        return row

    def _task(self, row: sqlite3.Row) -> dict:
        with self.lock:
            steps = self.db.execute("SELECT * FROM task_steps WHERE task=? ORDER BY n",
                                    (row["id"],)).fetchall()
        d = dict(row)
        d["age_seconds"] = round(now() - d["updated"], 1)
        d["watchers"] = json.loads(d["watchers"] or "[]")
        d["evidence"] = json.loads(d["evidence"] or "[]")
        d["created"], d["updated"] = iso(d["created"]), iso(d["updated"])
        out_steps = []
        for s in steps:
            st = dict(s)
            st["created"], st["updated"] = iso(st["created"]), iso(st["updated"])
            out_steps.append(st)
        d["steps"] = out_steps
        active = next((s["n"] for s in out_steps if s["state"] == "active"), None)
        d["current_step"] = active
        d["step_label"] = next((s["title"] or f"step {s['n']}" for s in out_steps
                                if s["n"] == active), "")
        return d

    def tasks(self, state: str | None = None, limit: int = 50) -> list[dict]:
        with self.lock:
            if state:
                rows = self.db.execute("SELECT * FROM tasks WHERE state=? ORDER BY updated DESC"
                                       " LIMIT ?", (state, limit)).fetchall()
            else:
                rows = self.db.execute("SELECT * FROM tasks ORDER BY updated DESC LIMIT ?",
                                       (limit,)).fetchall()
        return [self._task(r) for r in rows]

    def task_get(self, task_id) -> dict:
        return self._task(self._task_row(task_id))

    def _notify_task(self, row: sqlite3.Row, actor: str, line: str) -> None:
        """A compact status message to the coordinator(s) watching this task, so their own
        listener wakes them instead of polling. Never the actor themselves."""
        watchers = [w for w in json.loads(row["watchers"] or "[]") if w and w != actor]
        if not watchers:
            return
        for who in watchers:
            try:
                self.send(actor or "agent-link", who, "status",
                          f"task {row['id']}: {row['title'][:60]}", line)
            except ValueError:
                continue

    def task_open(self, requester: str, title: str, outcome: str = "", ticket: str = "",
                  watchers=None) -> dict:
        title = (title or "").strip()
        if not title:
            raise ValueError("a task needs a title")
        watch = sorted({str(w).strip() for w in (watchers or [requester]) if str(w).strip()})
        with self.lock:
            te = now()
            cur = self.db.execute(
                "INSERT INTO tasks(title,outcome,requester,watchers,ticket,created,updated)"
                " VALUES(?,?,?,?,?,?,?)",
                (title, outcome or "", requester or "", json.dumps(watch), ticket or "", te, te))
            self.db.commit()
            row = self._task_row(cur.lastrowid)
        self._event("task.opened", row["id"], requester, {"title": title})
        return self._task(row)

    def _event_sql(self, kind: str, task: int | None, actor: str, detail: dict) -> int:
        """Insert an event without committing: it belongs to the caller's transaction."""
        cur = self.db.execute(
            "INSERT INTO events(ts,kind,task,actor,detail) VALUES(?,?,?,?,?)",
            (now(), kind, task, actor or "", json.dumps(detail, ensure_ascii=False)))
        return cur.lastrowid

    def _event(self, kind: str, task: int | None, actor: str, detail: dict) -> int:
        with self.lock:
            seq = self._event_sql(kind, task, actor, detail)
            self.db.commit()
        return seq

    def _verified_lease(self, actor: str, lease: str) -> str:
        """A lease is the session id of a listener that is registered for this identity right now.
        A caller-supplied label on its own is not proof that the session exists."""
        lease = (lease or "").strip()
        if not lease:
            return ("a verified session lease is required: pass lease=<session id>"
                    " (agent-link: --lease or AGENT_LINK_SESSION)")
        with self.lock:
            row = self.db.execute("SELECT * FROM listeners WHERE id=?", (actor,)).fetchone()
        if row is None:
            return (f"lease {lease} is not verified: {actor} has no registered listener;"
                    f" start one with `agent-link listen --session {lease}`")
        if row["session"] != lease:
            return (f"lease {lease} is not verified for {actor}: its registered session is"
                    f" {row['session'] or '(none)'}")
        state = self._listener(row)
        if not state["listening"]:
            return (f"lease {lease} is not verified: the listener for {actor} is {state['state']}"
                    f" and {state['age_seconds']}s old")
        return ""

    def _lease_problem(self, row: sqlite3.Row, lease: str, action: str, actor: str) -> str:
        """A lease is the owning session id. It is checked on every worker mutation together with
        the owner, so the same agent identity in a second session is not the owner, another
        identity in the right session is not either, and a forgotten lease is refused."""
        lease = (lease or "").strip()
        problem = self._verified_lease(actor, lease)
        if problem:
            return f"{action} refused: {problem}"
        if not row["lease"]:
            return (f"task {row['id']} has no lease; it must be claimed by a session before"
                    f" {action}")
        if lease != row["lease"] or actor != row["owner"]:
            return (f"task {row['id']} is leased to session {row['lease']}"
                    f" ({row['owner']}); {actor or 'nobody'}/session {lease} cannot {action}")
        return ""

    def _claim_problem(self, row: sqlite3.Row, lease: str, actor: str) -> str:
        if row["state"] in ("done", "cancelled"):
            return f"task {row['id']} is already {row['state']}"
        problem = self._verified_lease(actor, lease)
        if problem:
            return problem
        if row["lease"] and row["lease"] != lease:
            return (f"task {row['id']} is leased to session {row['lease']}"
                    f" ({row['owner']}); session {lease} cannot claim it")
        return ""

    def task_claim(self, task_id, owner: str, lease: str = "", plan=None,
                   note: str = "") -> dict:
        if not owner:
            raise ValueError("a claim needs an owner")
        lease = (lease or "").strip()
        if not lease:
            raise ValueError("a claim needs a verified session lease: pass lease=<session id>"
                             " (agent-link: --lease or AGENT_LINK_SESSION)")
        row = self._task_row(task_id)
        problem = self._claim_problem(row, lease, owner)
        if problem:
            raise ValueError(problem)
        steps = [s for s in (plan or []) if str(s).strip()]
        with self.lock:
            te = now()
            for i, title in enumerate(steps, start=1):
                existing = self.db.execute("SELECT id,state FROM task_steps WHERE task=? AND n=?",
                                           (row["id"], i)).fetchone()
                if existing is None:
                    self.db.execute(
                        "INSERT INTO task_steps(task,n,title,state,created,updated)"
                        " VALUES(?,?,?,?,?,?)",
                        (row["id"], i, str(title).strip(), "pending", te, te))
                elif existing["state"] != "done":
                    self.db.execute("UPDATE task_steps SET title=?,updated=? WHERE id=?",
                                    (str(title).strip(), te, existing["id"]))
            if steps:
                first = self.db.execute(
                    "SELECT id FROM task_steps WHERE task=? AND state!='done' ORDER BY n LIMIT 1",
                    (row["id"],)).fetchone()
                if first:
                    self.db.execute("UPDATE task_steps SET state='active',updated=? WHERE id=?",
                                    (te, first["id"]))
            self.db.execute("UPDATE tasks SET owner=?,lease=?,state='underway',updated=?"
                            " WHERE id=?", (owner, lease, te, row["id"]))
            self._event_sql("task.claimed", row["id"], owner,
                            {"owner": owner, "lease": lease, "plan": len(steps)})
            self.db.commit()  # state and event land together or not at all
            row = self._task_row(row["id"])
        task = self._task(row)
        step = task.get("step_label") or "no plan yet"
        self._notify_task(row, owner, f"claimed by {owner} · {task['state']} · {step}")
        return task

    def task_step(self, task_id, actor: str, n=None, note: str = "",
                  state: str = "", lease: str = "") -> dict:
        row = self._task_row(task_id)
        problem = self._lease_problem(row, lease, "update the step", actor)
        if problem:
            raise ValueError(problem)
        task = self._task(row)
        if n is None:
            cur = task["current_step"]
            nxt = next((s["n"] for s in task["steps"] if s["state"] == "pending"
                        and (cur is None or s["n"] > cur)), None)
            if nxt is None:
                if cur:
                    return self.task_step(task_id, actor, cur, note, "done", lease)
                raise ValueError(f"task {row['id']} has no steps left to move to")
            n = nxt
        try:
            n = int(n)
        except (TypeError, ValueError):
            raise ValueError(f"bad step number {n!r}") from None
        at = next((s for s in task["steps"] if s["n"] == n), None)
        if at is None:
            raise ValueError(f"task {row['id']} has no step {n}")
        state = (state or "active").lower()
        if state not in STEP_STATES:
            raise ValueError(f"step state must be one of {sorted(STEP_STATES)}")
        with self.lock:
            te = now()
            if state == "active":
                self.db.execute("UPDATE task_steps SET state='done',updated=?"
                                " WHERE task=? AND state='active' AND n!=?", (te, row["id"], n))
            self.db.execute("UPDATE task_steps SET state=?,note=?,updated=? WHERE task=? AND n=?",
                            (state, note or at["note"], te, row["id"], n))
            self.db.execute("UPDATE tasks SET state='underway',updated=? WHERE id=?",
                            (te, row["id"]))
            done = self.db.execute("SELECT COUNT(*) FROM task_steps WHERE task=? AND state='done'",
                                   (row["id"],)).fetchone()[0]
            total = self.db.execute("SELECT COUNT(*) FROM task_steps WHERE task=?",
                                    (row["id"],)).fetchone()[0]
            self._event_sql(f"step.{state}", row["id"], actor,
                            {"step": n, "title": at["title"], "done": done, "total": total,
                             "lease": lease})
            self.db.commit()
            row = self._task_row(row["id"])
        self._notify_task(row, actor, f"step {n}/{total} {state}: {at['title'] or 'step ' + str(n)}"
                                      + (f" — {note}" if note else ""))
        return self._task(row)

    def task_block(self, task_id, actor: str, reason: str, lease: str = "") -> dict:
        if not (reason or "").strip():
            raise ValueError("a block needs a reason (what decision is needed)")
        row = self._task_row(task_id)
        problem = self._lease_problem(row, lease, "block the task", actor)
        if problem:
            raise ValueError(problem)
        with self.lock:
            self.db.execute("UPDATE tasks SET state='blocked',decision=?,updated=? WHERE id=?",
                            (reason.strip(), now(), row["id"]))
            self._event_sql("task.blocked", row["id"], actor,
                            {"reason": reason.strip(), "lease": lease})
            self.db.commit()
            row = self._task_row(row["id"])
        self._notify_task(row, actor, f"BLOCKED — {reason.strip()}")
        return self._task(row)

    def task_done(self, task_id, actor: str, evidence=None, summary: str = "",
                  lease: str = "") -> dict:
        row = self._task_row(task_id)
        problem = self._lease_problem(row, lease, "finish the task", actor)
        if problem:
            raise ValueError(problem)
        with self.lock:
            mark = json.loads(row["evidence"] or "[]")
            for e in (evidence or []):
                if str(e).strip() and str(e).strip() not in mark:
                    mark.append(str(e).strip())
            te = now()
            self.db.execute("UPDATE tasks SET state='done',evidence=?,decision='',updated=?"
                            " WHERE id=?", (json.dumps(mark), te, row["id"]))
            self.db.execute("UPDATE task_steps SET state='done',updated=?"
                            " WHERE task=? AND state='active'", (te, row["id"]))
            self._event_sql("task.done", row["id"], actor,
                            {"evidence": mark, "summary": summary, "lease": lease})
            self.db.commit()
            row = self._task_row(row["id"])
        self._notify_task(row, actor, "DONE" + (f" — {summary}" if summary else "")
                                  + (f" · {len(mark)} evidence" if mark else ""))
        return self._task(row)

    def task_assign(self, task_id, actor: str, owner: str) -> dict:
        """Explicit, authorized reassignment: the requester or the current owner. Following a task
        is not ownership. It releases the lease, so only a fresh claim by the new owner continues.
        Task ownership is separate from fleet-control permission: this grants no spawn or SSH."""
        if not owner:
            raise ValueError("assign needs an owner")
        row = self._task_row(task_id)
        allowed = {row["requester"], row["owner"]} - {""}
        if actor not in allowed:
            raise ValueError(f"task {row['id']} can only be reassigned by its requester or its"
                            f" current owner ({', '.join(sorted(allowed)) or 'none'}); following a"
                            f" task does not grant task ownership")
        previous = {"owner": row["owner"], "lease": row["lease"]}
        with self.lock:
            self.db.execute("UPDATE tasks SET owner=?,lease='',state=CASE"
                            " WHEN state IN ('done','cancelled') THEN state ELSE 'queued' END,"
                            " updated=? WHERE id=?", (owner, now(), row["id"]))
            self._event_sql("task.assigned", row["id"], actor,
                            {"owner": owner, "from": previous["owner"],
                             "released_lease": previous["lease"]})
            self.db.commit()
            row = self._task_row(row["id"])
        self._notify_task(row, actor, f"assigned to {owner} (queued)")
        return self._task(row)

    def task_watch(self, task_id, actor: str, add=None, remove=None) -> dict:
        row = self._task_row(task_id)
        watch = set(json.loads(row["watchers"] or "[]"))
        for w in (add or [actor]):
            if str(w).strip():
                watch.add(str(w).strip())
        for w in (remove or []):
            watch.discard(str(w).strip())
        with self.lock:
            self.db.execute("UPDATE tasks SET watchers=?,updated=? WHERE id=?",
                            (json.dumps(sorted(watch)), now(), row["id"]))
            self.db.commit()
            row = self._task_row(row["id"])
        self._event("task.watch", row["id"], actor, {"watchers": sorted(watch)})
        return self._task(row)

    def max_id(self) -> int:
        with self.lock:
            return self._max_id()

    def _max_id(self) -> int:
        return self.db.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0]

    def recent(self, limit: int = 20) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM messages ORDER BY id DESC LIMIT ?",
                                   (limit,)).fetchall()
        return self.annotate([self._message(r) for r in reversed(rows)])

    def status(self) -> dict:
        with self.lock:
            agents = self.db.execute("SELECT COUNT(*) FROM participants").fetchone()[0]
            messages = self.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        listening = [l["id"] for l in self.listeners() if l["listening"]]
        return {"ok": True, "service": "agent-link", "version": VERSION,
                "up_since": iso(self.started), "agents": agents, "messages": messages,
                "listeners": len(listening), "listening": listening,
                "max_id": self.max_id()}

    def _message(self, row: sqlite3.Row) -> dict:
        d = dict(row)
        d["from"] = d.pop("sender")
        d["recipients"] = json.loads(d["recipients"])
        d["meta"] = json.loads(d["meta"] or "{}")
        d["ts"] = iso(d["ts"])
        d["read"] = False
        return d


STORE: Store


def task_line(t: dict) -> str:
    """One line per task for a board or a voice summary."""
    step = (f"step {t['current_step']}/{len(t['steps'])} {t['step_label']}"
            if t["current_step"] else "no step")
    age = t["age_seconds"]
    when = (f"{int(age)}s" if age < 60 else f"{int(age // 60)}m" if age < 3600
            else f"{int(age // 3600)}h")
    bits = [f"[{t['id']}]", f'"{t["title"]}"', t["state"],
            t["owner"] or "unowned", step, f"upd {when}"]
    if t["state"] == "blocked" and t["decision"]:
        bits.append(f"needs: {t['decision']}")
    return " · ".join(bits)


def task_text(t: dict) -> str:
    """The full ledger entry: plan, every step, evidence and blocker."""
    out = [task_line(t)]
    if t["outcome"]:
        out.append(f"  outcome: {t['outcome']}")
    if t["ticket"]:
        out.append(f"  ticket: {t['ticket']}")
    for s in t["steps"]:
        mark = {"done": "x", "active": ">", "skipped": "-"}.get(s["state"], " ")
        note = f"  ({s['note']})" if s["note"] else ""
        out.append(f"  {mark}{s['n']}. {s['title'] or 'step ' + str(s['n'])}"
                   f" [{s['state']}] {s['updated']}{note}")
    if t["evidence"]:
        out.append("  evidence: " + "; ".join(t["evidence"]))
    if t["decision"]:
        out.append("  decision needed: " + t["decision"])
    if t["watchers"]:
        out.append("  followers: " + ", ".join(t["watchers"]))
    return "\n".join(out)


def message_text(m: dict) -> str:
    """One compact line per message for CLIs and MCP results."""
    tail = f" ({m['kind']})" if m["kind"] != "note" else ""
    subj = f" — {m['subject']}" if m["subject"] else ""
    body = " ".join(m["body"].split())
    if len(body) > 500:
        body = body[:500] + "…"
    return f"[{m['id']}] {m['ts']} {m['from']} → {','.join(m['recipients'])}{tail}{subj}\n    {body}"


TOOLS = [
    {
        "name": "link_whoami",
        "description": "Who this endpoint speaks as, and the identities you can send to. Call this first.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "link_agents",
        "description": "Everyone on the bus: the Mac, the Fedora laptop and the agents on them, with "
                       "online state, last seen and unread count.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "link_send",
        "description": "Send a message to another agent, a machine or everyone ('*'). Use kind=task to "
                       "hand off work, question to ask, answer to reply, handoff to transfer a session. "
                       "Messages persist until read, so the recipient can be offline.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "Agent id from link_agents, or '*' for all"},
                "message": {"type": "string", "description": "The message body, plain text"},
                "subject": {"type": "string", "description": "Short one-line title"},
                "kind": {"type": "string", "enum": sorted(KINDS)},
                "reply_to": {"type": "integer", "description": "id of the message being answered"},
                "meta": {"type": "object", "description": "Optional structured payload (paths, urls)"},
                "from": {"type": "string", "description": "Override the sender identity"},
            },
            "required": ["to", "message"],
        },
    },
    {
        "name": "link_inbox",
        "description": "Messages sent to you, oldest first. Unread by default. Acknowledge with "
                       "link_ack once handled.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "unread_only": {"type": "boolean", "default": True},
                "limit": {"type": "integer", "default": 20},
                "since_id": {"type": "integer", "default": 0},
                "with": {"type": "string", "description": "Only messages from this agent id"},
                "as": {"type": "string", "description": "Override your identity"},
            },
        },
    },
    {
        "name": "link_ack",
        "description": "Mark messages up to and including this id as read for you.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "up_to": {"type": "integer", "description": "Message id, usually the last one in your inbox"},
                "as": {"type": "string", "description": "Override your identity"},
            },
            "required": ["up_to"],
        },
    },
    {
        "name": "link_status",
        "description": "Hub health, counts and your cursor.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "link_sent",
        "description": "Messages you sent, newest first, with pickup state: queued (nobody picked it "
                       "up), picked_up (a listener handed it to a session) or answered (a reply "
                       "carries reply_to = its id). Use it to see whether a handoff landed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 10},
                "as": {"type": "string", "description": "Override your identity"},
            },
        },
    },
    {
        "name": "link_listen",
        "description": "Register this session as the live listener for your identity, so a message "
                       "can wake it without a keyboard: pass the session id (OpenCode exports "
                       "OPENCODE_SESSION_ID) and state idle/working/error/stopped. Heartbeat it "
                       "every few seconds while the listener runs. An online identity that never "
                       "heartbeats is not listening.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string", "description": "Session id to resume on wake"},
                "cli": {"type": "string", "description": "opencode, codex, claude…"},
                "cwd": {"type": "string", "description": "Working directory for the wake"},
                "state": {"type": "string", "enum": ["idle", "working", "error", "stopped"]},
                "detail": {"type": "string", "description": "One line for the operator"},
                "pid": {"type": "integer", "description": "Listener process id"},
                "as": {"type": "string", "description": "Override your identity"},
            },
        },
    },
    {
        "name": "work_open",
        "description": "Open a task on the fleet ledger: the ticket, the outcome wanted and who "
                       "should hear about it. Use before handing work to an agent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "One line: what the task is"},
                "outcome": {"type": "string", "description": "What finished looks like"},
                "ticket": {"type": "string", "description": "Issue or URL this came from"},
                "watchers": {"type": "array", "items": {"type": "string"},
                             "description": "Identities to notify (default: you)"},
                "as": {"type": "string", "description": "Override your identity"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "work_claim",
        "description": "Claim a task and publish your plan as ordered steps. The claim is a lease: "
                       "a second session cannot take the same task. Do this before you start work.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "integer"},
                "plan": {"type": "array", "items": {"type": "string"},
                         "description": "Your steps, in order, e.g. ['branch','implement','tests']"},
                "note": {"type": "string", "description": "One line on what you are doing"},
                "lease": {"type": "string", "description": "Your session id — required, verified"},
                "as": {"type": "string", "description": "Override your identity"},
            },
            "required": ["task", "lease"],
        },
    },
    {
        "name": "work_step",
        "description": "Move the ledger to the step you are starting or finishing. The previous "
                       "active step is closed automatically; note is one line of evidence.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "integer"},
                "n": {"type": "integer", "description": "Step number (default: the active one)"},
                "note": {"type": "string", "description": "One line: what just happened / is next"},
                "state": {"type": "string", "enum": ["active", "done", "skipped"]},
                "lease": {"type": "string", "description": "The session lease you claimed with"},
                "as": {"type": "string", "description": "Override your identity"},
            },
            "required": ["task", "lease"],
        },
    },
    {
        "name": "work_block",
        "description": "Report a blocker and the decision you need. The coordinator is notified; "
                       "the task stays blocked until someone answers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "integer"},
                "reason": {"type": "string", "description": "What is needed, in one line"},
                "lease": {"type": "string", "description": "The session lease you claimed with"},
                "as": {"type": "string", "description": "Override your identity"},
            },
            "required": ["task", "reason", "lease"],
        },
    },
    {
        "name": "work_done",
        "description": "Close a task with evidence (branch, PR, test result, deploy) and a one-line "
                       "summary. The coordinator and any followers are notified.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "integer"},
                "evidence": {"type": "array", "items": {"type": "string"}},
                "summary": {"type": "string"},
                "lease": {"type": "string", "description": "The session lease you claimed with"},
                "as": {"type": "string", "description": "Override your identity"},
            },
            "required": ["task", "lease"],
        },
    },
    {
        "name": "work_list",
        "description": "The board: tasks with owner, state, current step, age and any decision "
                       "needed. Filter with state=queued|underway|blocked|review|done.",
        "inputSchema": {
            "type": "object",
            "properties": {"state": {"type": "string"},
                           "limit": {"type": "integer", "default": 20}},
        },
    },
    {
        "name": "work_get",
        "description": "One task in full: outcome, owner, every step with timestamps and notes, "
                       "evidence, blocker, followers.",
        "inputSchema": {
            "type": "object",
            "properties": {"task": {"type": "integer"}},
            "required": ["task"],
        },
    },
    {
        "name": "work_events",
        "description": "Progress events after a cursor: step changes, blockers, completions, "
                       "claims. Follow the fleet without asking an agent what it is doing.",
        "inputSchema": {
            "type": "object",
            "properties": {"since": {"type": "integer", "default": 0},
                           "limit": {"type": "integer", "default": 50}},
        },
    },
    {
        "name": "work_assign",
        "description": "Put a task on an agent: sets the owner and returns it to the queue for "
                       "that agent to claim and plan.",
        "inputSchema": {
            "type": "object",
            "properties": {"task": {"type": "integer"},
                           "owner": {"type": "string", "description": "Agent id"},
                           "as": {"type": "string", "description": "Override your identity"}},
            "required": ["task", "owner"],
        },
    },
    {
        "name": "work_follow",
        "description": "Follow or unfollow a task: followers get a compact status message on every "
                       "step change, blocker and completion, which wakes their listener.",
        "inputSchema": {
            "type": "object",
            "properties": {"task": {"type": "integer"},
                           "add": {"type": "array", "items": {"type": "string"}},
                           "remove": {"type": "array", "items": {"type": "string"}},
                           "as": {"type": "string", "description": "Override your identity"}},
            "required": ["task"],
        },
    },
]


class Handler(BaseHTTPRequestHandler):
    server_version = "agent-link/" + VERSION
    protocol_version = "HTTP/1.1"

    # ---------- plumbing

    def log_message(self, fmt: str, *args) -> None:
        log(self.address_string(), fmt % args)

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        if not host or host in ALLOWED_HOSTS:
            return True
        if host.endswith(".ts.net"):
            return True
        try:
            ip = ipaddress.ip_address(host)
            return ip.is_private or ip.is_loopback or ip.is_link_local
        except ValueError:
            return False

    def _authorized(self) -> bool:
        if not TOKEN:
            return True
        given = self.headers.get("Authorization", "")
        if given.startswith("Bearer "):
            given = given[7:]
        return given.strip() == TOKEN or self.headers.get("X-Agent-Link-Token", "") == TOKEN

    def _json(self, code: int, payload, extra: dict | None = None) -> None:
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _error(self, code: int, message: str) -> None:
        self._json(code, {"ok": False, "error": message})

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("body must be a JSON object")
        return data

    def _identity(self, body: dict | None = None) -> str:
        path = urllib.parse.urlsplit(self.path).path.strip("/").split("/")
        if len(path) >= 2 and path[0] == "mcp" and path[1]:
            return urllib.parse.unquote(path[1])
        header = self.headers.get("X-Agent-Id", "").strip()
        if header:
            return header
        if body:
            return str(body.get("from") or body.get("as") or "").strip()
        return ""

    # ---------- routes

    def do_GET(self) -> None:
        if not self._host_ok():
            return self._error(403, "host not allowed")
        if not self._authorized():
            return self._error(401, "token required")
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        q = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/healthz":
                return self._json(200, STORE.status())
            if path in ("/", "/index.html"):
                return self._page()
            if path in ("/install.sh", "/link.py"):
                return self._static(path)
            if path == "/v1/agents":
                ident = (q.get("as", [""])[0] or self.headers.get("X-Agent-Id", "")).strip()
                if ident:
                    STORE.touch(ident)
                return self._json(200, {"ok": True, "agents": STORE.agents()})
            if path == "/v1/messages":
                ident = (q.get("as", [""])[0] or self.headers.get("X-Agent-Id", "")).strip()
                if not ident:
                    return self._error(400, "as=<agent-id> is required")
                STORE.touch(ident)
                unread = q.get("unread", ["1"])[0] not in ("0", "false", "no")
                limit = min(max(int(q.get("limit", ["20"])[0]), 1), 200)
                since = int(q.get("since_id", ["0"])[0])
                with_id = q.get("with", [None])[0]
                msgs = STORE.inbox(ident, unread, limit, since, with_id)
                return self._json(200, {"ok": True, "as": ident, "cursor": STORE.cursor(ident),
                                        "messages": msgs})
            if path == "/v1/events":
                ident = (q.get("as", [""])[0] or self.headers.get("X-Agent-Id", "")).strip()
                if not ident:
                    return self._error(400, "as=<agent-id> is required")
                return self._events(ident, int(q.get("since_id", ["0"])[0]))
            if path == "/v1/sent":
                ident = (q.get("as", [""])[0] or self.headers.get("X-Agent-Id", "")).strip()
                if not ident:
                    return self._error(400, "as=<agent-id> is required")
                STORE.touch(ident)
                limit = min(max(int(q.get("limit", ["20"])[0]), 1), 200)
                return self._json(200, {"ok": True, "as": ident,
                                        "messages": STORE.sent(ident, limit)})
            if path == "/v1/listeners":
                return self._json(200, {"ok": True, "listeners": STORE.listeners()})
            if path == "/v1/work/tasks":
                state = (q.get("state", [""])[0] or "").lower() or None
                limit = min(max(int(q.get("limit", ["50"])[0]), 1), 200)
                return self._json(200, {"ok": True, "tasks": STORE.tasks(state, limit)})
            if path.startswith("/v1/work/tasks/"):
                return self._json(200, {"ok": True, "task": STORE.task_get(path.rsplit("/", 1)[-1])})
            if path == "/v1/work/events":
                seq = int(q.get("since", ["0"])[0])
                limit = min(max(int(q.get("limit", ["100"])[0]), 1), 500)
                events = STORE.events_since(seq, limit)
                last = events[-1]["seq"] if events else seq
                return self._json(200, {"ok": True, "events": events, "seq": last})
            if path == "/v1/status":
                return self._json(200, STORE.status())
            return self._error(404, "not found")
        except ValueError as exc:
            return self._error(400, str(exc))
        except Exception as exc:  # pragma: no cover - defensive
            log("GET error", repr(exc))
            return self._error(500, "internal error")

    def do_POST(self) -> None:
        if not self._host_ok():
            return self._error(403, "host not allowed")
        if not self._authorized():
            return self._error(401, "token required")
        path = urllib.parse.urlsplit(self.path).path
        try:
            body = self._body()
            if path == "/v1/messages":
                return self._send(body)
            if path == "/v1/ack":
                ident = str(body.get("as") or body.get("from") or self._identity()).strip()
                if not ident:
                    return self._error(400, "as=<agent-id> is required")
                STORE.touch(ident)
                cursor = STORE.ack(ident, body.get("up_to", 0))
                return self._json(200, {"ok": True, "as": ident, "cursor": cursor})
            if path == "/v1/register":
                ident = self._identity(body) or str(body.get("id") or "").strip()
                if not ident:
                    return self._error(400, "an identity is required")
                row = STORE.touch(ident, body.get("name", ""), body.get("machine", ""),
                                  body.get("kind", ""), body.get("description", ""))
                row["first_seen"], row["last_seen"] = iso(row["first_seen"]), iso(row["last_seen"])
                row["online"] = True
                return self._json(200, {"ok": True, "agent": row})
            if path == "/v1/deliver":
                ident = str(body.get("as") or body.get("from") or self._identity()).strip()
                if not ident:
                    return self._error(400, "as=<agent-id> is required")
                ids = body.get("ids")
                if ids is None and body.get("id") is not None:
                    ids = [body["id"]]
                placed = STORE.deliver(ident, ids, str(body.get("via") or "listener"))
                states = {str(mid): "picked_up" for mid in placed}
                return self._json(200, {"ok": True, "as": ident, "delivered": placed,
                                        "states": states})
            if path == "/v1/listen":
                ident = str(body.get("as") or body.get("from") or self._identity()).strip()
                if not ident:
                    return self._error(400, "as=<agent-id> is required")
                row = STORE.listener(ident, str(body.get("session") or ""),
                                     str(body.get("cli") or ""), str(body.get("cwd") or ""),
                                     (int(body["pid"]) if body.get("pid") else None),
                                     str(body.get("state") or ""),
                                     str(body.get("detail") or ""))
                return self._json(200, {"ok": True, "listener": row})
            if path == "/v1/work/tasks":
                ident = str(body.get("as") or body.get("from") or self._identity()).strip()
                if not ident:
                    return self._error(400, "as=<agent-id> is required")
                STORE.touch(ident)
                task = STORE.task_open(ident, body.get("title", ""), body.get("outcome", ""),
                                       body.get("ticket", ""), body.get("watchers"))
                return self._json(201, {"ok": True, "task": task})
            if path.startswith("/v1/work/tasks/"):
                parts = path.strip("/").split("/")
                task_id, action = parts[3], (parts[4] if len(parts) > 4 else "")
                ident = str(body.get("as") or body.get("from") or self._identity()).strip()
                if not ident:
                    return self._error(400, "as=<agent-id> is required")
                STORE.touch(ident)
                if action == "claim":
                    task = STORE.task_claim(task_id, ident,
                                            str(body.get("lease") or body.get("session") or ""),
                                            body.get("plan"), str(body.get("note") or ""))
                elif action == "step":
                    task = STORE.task_step(task_id, ident, body.get("n"), body.get("note", ""),
                                           body.get("state", ""), str(body.get("lease") or ""))
                elif action == "block":
                    task = STORE.task_block(task_id, ident, body.get("reason", ""),
                                            str(body.get("lease") or ""))
                elif action == "done":
                    task = STORE.task_done(task_id, ident, body.get("evidence"),
                                           body.get("summary", ""),
                                           str(body.get("lease") or ""))
                elif action == "assign":
                    task = STORE.task_assign(task_id, ident, body.get("owner", ""))
                elif action == "watch":
                    task = STORE.task_watch(task_id, ident, body.get("add"), body.get("remove"))
                else:
                    return self._error(404, f"unknown task action '{action}'")
                return self._json(200, {"ok": True, "task": task})
            if path == "/mcp" or path.startswith("/mcp/"):
                return self._mcp(body)
            return self._error(404, "not found")
        except ValueError as exc:
            return self._error(400, str(exc))
        except Exception as exc:  # pragma: no cover - defensive
            log("POST error", repr(exc))
            return self._error(500, "internal error")

    def _send(self, body: dict) -> None:
        sender = self._identity(body)
        if not sender:
            return self._error(400, "sender identity required (from/as or /mcp/<id>)")
        STORE.touch(sender)
        to = body.get("to") or body.get("recipients")
        if not to:
            return self._error(400, "'to' is required ('*' for everyone)")
        msg = STORE.send(sender, to, body.get("kind", "note"), body.get("subject", ""),
                         body.get("body") or body.get("message") or "",
                         body.get("meta"), body.get("reply_to"))
        return self._json(201, {"ok": True, "message": msg})

    # ---------- SSE

    def _events(self, ident: str, since: int) -> None:
        STORE.touch(ident)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        last = since or STORE.cursor(ident)
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                msgs = STORE.inbox(ident, False, 50, last, None)
                for m in msgs:
                    data = json.dumps(normalize(m), ensure_ascii=False)
                    self.wfile.write(f"data: {data}\n\n".encode())
                    last = m["id"]
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                time.sleep(3)
        except (BrokenPipeError, ConnectionResetError):
            return

    # ---------- MCP

    def _mcp(self, body: dict) -> None:
        req_id = body.get("id")
        method = body.get("method", "")
        params = body.get("params") or {}
        ident = self._identity()
        if method.startswith("notifications/"):
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if method == "initialize":
            if ident:
                STORE.touch(ident)
            return self._json(200, {
                "jsonrpc": "2.0", "id": req_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion") or PROTOCOLS[0],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "agent-link", "version": VERSION},
                    "instructions": INSTRUCTIONS,
                },
            })
        if method == "ping":
            return self._json(200, {"jsonrpc": "2.0", "id": req_id, "result": {}})
        if method == "tools/list":
            if ident:
                STORE.touch(ident)
            return self._json(200, {"jsonrpc": "2.0", "id": req_id,
                                    "result": {"tools": TOOLS}})
        if method == "tools/call":
            name = params.get("name", "")
            args = params.get("arguments") or {}
            if ident:
                STORE.touch(ident)
            try:
                text, is_error = self._call_tool(name, args, ident)
            except ValueError as exc:
                text, is_error = f"error: {exc}", True
            result = {"content": [{"type": "text", "text": text}], "isError": is_error}
            return self._json(200, {"jsonrpc": "2.0", "id": req_id, "result": result})
        return self._json(200, {"jsonrpc": "2.0", "id": req_id,
                                "error": {"code": -32601, "message": f"unknown method {method}"}})

    def _call_tool(self, name: str, args: dict, ident: str) -> tuple[str, bool]:
        who = str(args.get("from") or args.get("as") or ident).strip()
        if name == "link_whoami":
            agents = STORE.agents()
            ids = ", ".join(a["id"] for a in agents) or "(none yet)"
            me = who or "(unbound)"
            return (f"You are {me} on {PUBLIC_URL}.\nKnown identities: {ids}\n"
                    f"Your unread: {STORE._unread_after(who, STORE.cursor(who), 200) if who else 0}"
                    .strip()), False
        if name == "link_agents":
            agents = STORE.agents()
            if not agents:
                return "No agents registered yet.", False
            lines = []
            for a in agents:
                mark = "online" if a["online"] else f"last seen {a['last_seen']}"
                if a["listening"]:
                    mark = f"listening ({a['listener']['state']})"
                lines.append(f"{a['id']:<18} {a['kind']:<6} {a['machine']:<9} {mark:<26} "
                             f"unread={a['unread']}  {a['name']}")
            return "\n".join(lines), False
        if name == "link_send":
            if not who:
                raise ValueError("sender identity required; open /mcp/<your-id> or pass from")
            if not args.get("to"):
                raise ValueError("'to' is required ('*' for everyone)")
            STORE.touch(who)
            msg = STORE.send(who, args["to"], args.get("kind", "note"), args.get("subject", ""),
                             args.get("message") or args.get("body") or "", args.get("meta"),
                             args.get("reply_to"))
            return (f"sent [{msg['id']}] {who} → {','.join(msg['recipients'])} "
                    f"({msg['kind']})"), False
        if name == "link_inbox":
            if not who:
                raise ValueError("identity required; open /mcp/<your-id> or pass as")
            STORE.touch(who)
            msgs = STORE.inbox(who, bool(args.get("unread_only", True)),
                               min(int(args.get("limit", 20)), 200), int(args.get("since_id", 0)),
                               args.get("with"))
            if not msgs:
                return "Inbox empty.", False
            return "\n\n".join(message_text(m) for m in msgs), False
        if name == "link_ack":
            if not who:
                raise ValueError("identity required; open /mcp/<your-id> or pass as")
            STORE.touch(who)
            cursor = STORE.ack(who, args.get("up_to", 0))
            return f"{who} read up to message {cursor}.", False
        if name == "link_status":
            st = STORE.status()
            st["as"] = who or "(unbound)"
            st["cursor"] = STORE.cursor(who) if who else 0
            return json.dumps(st, indent=2), False
        if name == "link_sent":
            if not who:
                raise ValueError("identity required; open /mcp/<your-id> or pass as")
            msgs = STORE.sent(who, min(int(args.get("limit", 10)), 200))
            if not msgs:
                return "You have sent nothing yet.", False
            lines = [f"[{m['id']}] {m['ts']} → {','.join(m['recipients'])} "
                     f"({m['kind']}, {m['state']})" for m in msgs]
            return "\n".join(lines), False
        if name == "link_listen":
            if not who:
                raise ValueError("identity required; open /mcp/<your-id> or pass as")
            row = STORE.listener(who, str(args.get("session") or ""), str(args.get("cli") or ""),
                                 str(args.get("cwd") or ""),
                                 int(args["pid"]) if args.get("pid") else None,
                                 str(args.get("state") or ""), str(args.get("detail") or ""))
            return (f"{row['id']} listening: state={row['state']} cli={row['cli'] or '-'} "
                    f"session={row['session'] or '-'} age={row['age_seconds']}s"), False
        if name == "work_open":
            if not who:
                raise ValueError("identity required; open /mcp/<your-id> or pass as")
            t = STORE.task_open(who, args.get("title", ""), args.get("outcome", ""),
                                args.get("ticket", ""), args.get("watchers"))
            return task_text(t), False
        if name == "work_claim":
            if not who:
                raise ValueError("identity required; open /mcp/<your-id> or pass as")
            t = STORE.task_claim(args.get("task"), who,
                                 str(args.get("lease") or ""), args.get("plan"),
                                 str(args.get("note") or ""))
            return task_text(t), False
        if name == "work_step":
            if not who:
                raise ValueError("identity required; open /mcp/<your-id> or pass as")
            t = STORE.task_step(args.get("task"), who, args.get("n"),
                                str(args.get("note") or ""), str(args.get("state") or ""),
                                str(args.get("lease") or ""))
            return task_text(t), False
        if name == "work_block":
            if not who:
                raise ValueError("identity required; open /mcp/<your-id> or pass as")
            t = STORE.task_block(args.get("task"), who, str(args.get("reason") or ""),
                                 str(args.get("lease") or ""))
            return task_text(t), False
        if name == "work_done":
            if not who:
                raise ValueError("identity required; open /mcp/<your-id> or pass as")
            t = STORE.task_done(args.get("task"), who, args.get("evidence"),
                                str(args.get("summary") or ""), str(args.get("lease") or ""))
            return task_text(t), False
        if name == "work_list":
            tasks = STORE.tasks((args.get("state") or "").strip().lower() or None,
                                min(int(args.get("limit", 20)), 200))
            if not tasks:
                return "The board is empty.", False
            return "\n".join(task_line(t) for t in tasks), False
        if name == "work_get":
            return task_text(STORE.task_get(args.get("task"))), False
        if name == "work_events":
            events = STORE.events_since(int(args.get("since", 0)),
                                        min(int(args.get("limit", 50)), 500))
            if not events:
                return "No events after that cursor.", False
            lines = []
            for e in events:
                detail = e["detail"]
                extra = (detail.get("summary") or detail.get("reason") or detail.get("step")
                         or detail.get("owner") or "")
                lines.append(f"{e['seq']} {e['ts']} {e['kind']}"
                             + (f" task {e['task']}" if e["task"] else "")
                             + f" by {e['actor']}" + (f" — {extra}" if extra else ""))
            return "\n".join(lines), False
        if name == "work_assign":
            if not who:
                raise ValueError("identity required; open /mcp/<your-id> or pass as")
            return task_text(STORE.task_assign(args.get("task"), who,
                                               str(args.get("owner") or ""))), False
        if name == "work_follow":
            if not who:
                raise ValueError("identity required; open /mcp/<your-id> or pass as")
            return task_text(STORE.task_watch(args.get("task"), who, args.get("add"),
                                              args.get("remove"))), False
        raise ValueError(f"unknown tool {name}")

    # ---------- static

    def _static(self, name: str) -> None:
        file = STATIC_DIR / name.lstrip("/")
        try:
            text = file.read_text()
        except OSError:
            return self._error(404, "not found")
        if name == "/install.sh":
            text = text.replace("__HUB_URL__", PUBLIC_URL)
        data = text.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    # ---------- page

    def _page(self) -> None:
        agents, msgs = STORE.agents(), STORE.recent(25)
        rows_a = "".join(
            f"<tr><td><span class='dot {'on' if a['online'] else 'off'}'></span>{esc(a['id'])}</td>"
            f"<td>{esc(a['kind'])}</td><td>{esc(a['machine'])}</td><td>{esc(a['name'])}</td>"
            f"<td class='n'>{a['unread']}</td><td class='m'>{esc(a['last_seen'])}</td></tr>"
            for a in agents
        )
        rows_m = "".join(
            f"<tr><td class='m'>{esc(m['ts'])}</td><td>{esc(m['from'])}</td>"
            f"<td>{esc(','.join(m['recipients']))}</td><td><b>{esc(m['kind'])}</b></td>"
            f"<td>{esc(m['subject'])}</td><td>{esc(' '.join(m['body'].split())[:160])}</td></tr>"
            for m in reversed(msgs)
        )
        html = f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>agent-link</title>
<style>
:root{{--bg:#0e1116;--panel:#161b22;--line:#252c36;--fg:#e6edf3;--dim:#8b949e;--ok:#3fb950;--accent:#58a6ff}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 ui-sans-serif,-apple-system,Segoe UI,Roboto,sans-serif}}
main{{max-width:1180px;margin:0 auto;padding:32px 20px 64px}}
h1{{font-size:22px;margin:0 0 4px;letter-spacing:-.01em}}
p.sub{{color:var(--dim);margin:0 0 26px}}
code{{background:var(--panel);border:1px solid var(--line);border-radius:5px;padding:1px 6px;font-size:12.5px}}
h2{{font-size:13px;text-transform:uppercase;letter-spacing:.08em;color:var(--dim);margin:30px 0 10px;font-weight:600}}
table{{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);border-radius:10px;overflow:hidden}}
th{{text-align:left;font-size:11.5px;text-transform:uppercase;letter-spacing:.06em;color:var(--dim);padding:9px 12px;border-bottom:1px solid var(--line);font-weight:600}}
td{{padding:9px 12px;border-bottom:1px solid var(--line);vertical-align:top}}
tr:last-child td{{border-bottom:0}}
td.n{{text-align:right;font-variant-numeric:tabular-nums}}
td.m{{color:var(--dim);white-space:nowrap;font-size:12.5px}}
.dot{{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:8px;background:#484f58}}
.dot.on{{background:var(--ok);box-shadow:0 0 0 3px rgba(63,185,80,.15)}}
.empty{{color:var(--dim);padding:24px 0}}
.faces{{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;margin:22px 0 0}}
.face{{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}}
.face b{{color:var(--accent);font-size:12px;letter-spacing:.04em;text-transform:uppercase}}
.face div{{color:var(--dim);font-size:12.5px;margin-top:4px}}
</style>
<main>
<h1>agent-link</h1>
<p class="sub">One bus between the Mac, the Fedora laptop and the agents on both. Store-and-forward, so an offline machine loses nothing.</p>
<div class="faces">
<div class="face"><b>MCP</b><div><code>{esc(PUBLIC_URL)}/mcp/&lt;agent-id&gt;</code></div></div>
<div class="face"><b>HTTP API</b><div><code>GET /v1/messages</code> <code>POST /v1/messages</code></div></div>
<div class="face"><b>CLI</b><div><code>agent-link inbox</code></div></div>
</div>
<h2>Agents</h2>
{'<table><tr><th>id</th><th>kind</th><th>machine</th><th>name</th><th>unread</th><th>last seen</th></tr>' + rows_a + '</table>' if agents else '<div class="empty">No agents yet.</div>'}
<h2>Recent messages</h2>
{'<table><tr><th>when</th><th>from</th><th>to</th><th>kind</th><th>subject</th><th>body</th></tr>' + rows_m + '</table>' if msgs else '<div class="empty">Nothing sent yet.</div>'}
</main></html>"""
        data = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


def esc(value) -> str:
    return (str(value or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def main() -> None:
    global STORE
    STORE = Store(DB_PATH)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    log(f"agent-link {VERSION} on :{PORT} db={DB_PATH} public={PUBLIC_URL}"
        f"{' token required' if TOKEN else ''}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
