#!/usr/bin/env python3
"""agent-link CLI: talk to other machines and agents on the tailnet from any shell.

  agent-link init --id mac-opencode --name "OpenCode on the Mac"
  agent-link agents
  agent-link send mac-hermes "Please rerun the ledger build" -k task -s "ledger"
  agent-link inbox            # unread, oldest first
  agent-link read 42          # acknowledge up to id 42
  agent-link watch --notify   # follow new messages in a terminal
  agent-link mcp              # stdio MCP server for agents without remote MCP

The hub URL and identity live in ~/.config/agent-link/config.json.
Environment overrides: AGENT_LINK_URL, AGENT_LINK_ID.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

DEFAULT_URL = "http://ubuntu03:30110"
CONFIG = Path(os.environ.get("AGENT_LINK_CONFIG", Path.home() / ".config/agent-link/config.json"))
STATE_DIR = Path(os.environ.get("AGENT_LINK_STATE", Path.home() / ".config/agent-link"))
LISTENERS = STATE_DIR / "listeners.json"
VERSION = "1.0.0"
TIMEOUT = 15


def config() -> dict:
    try:
        return json.loads(CONFIG.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def save_config(cfg: dict) -> None:
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n")
    os.replace(tmp, CONFIG)


def hub_url() -> str:
    return (os.environ.get("AGENT_LINK_URL") or config().get("url") or DEFAULT_URL).rstrip("/")


def default_id() -> str:
    machine = (config().get("machine") or socket.gethostname().split(".")[0]).lower()
    return f"{machine}-{os.environ.get('USER', 'agent')}"


def identity(args) -> str:
    return (getattr(args, "as_id", None) or os.environ.get("AGENT_LINK_ID")
            or config().get("id") or default_id())


def call(method: str, path: str, payload: dict | None = None, token: str | None = None,
         timeout: float = TIMEOUT, ident: str | None = None):
    url = hub_url() + path
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    tok = token or os.environ.get("AGENT_LINK_TOKEN") or config().get("token")
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    if ident:
        headers["X-Agent-Id"] = ident
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            err = json.loads(raw).get("error")
        except json.JSONDecodeError:
            err = raw.strip() or exc.reason
        raise SystemExit(f"agent-link: {exc.code} {err}  ({url})") from None
    except urllib.error.URLError as exc:
        raise SystemExit(f"agent-link: cannot reach {url}: {exc.reason}") from None


def tty() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def paint(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if tty() else text


def rel(ts: str) -> str:
    try:
        then = time.mktime(time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
    except ValueError:
        return ts
    delta = time.time() - then
    if delta < 60:
        return "now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


# ---------------------------------------------------------------- commands

def cmd_init(args) -> int:
    cfg = config()
    cfg["url"] = (args.url or cfg.get("url") or DEFAULT_URL).rstrip("/")
    cfg["id"] = args.id or cfg.get("id") or default_id()
    cfg["machine"] = args.machine or cfg.get("machine") or socket.gethostname().split(".")[0]
    if args.name:
        cfg["name"] = args.name
    cfg.setdefault("name", cfg["id"])
    save_config(cfg)
    row = call("POST", "/v1/register", {
        "name": cfg["name"], "machine": cfg["machine"],
        "kind": args.kind or ("human" if cfg["id"].endswith("simon") else "agent"),
        "description": args.description or "",
    }, token=cfg.get("token"), ident=cfg["id"])
    print(f"{CONFIG}  id={cfg['id']}  hub={cfg['url']}  kind={row['agent']['kind']}")
    return 0


def cmd_id(args) -> int:
    cfg = config()
    print(f"id      {identity(args)}")
    print(f"hub     {hub_url()}")
    print(f"name    {cfg.get('name', '-')}")
    print(f"machine {cfg.get('machine', socket.gethostname())}")
    return 0


def cmd_agents(args) -> int:
    data = call("GET", "/v1/agents?as=" + urllib.parse.quote(identity(args)))
    agents = data["agents"]
    if args.json:
        print(json.dumps(agents, indent=2))
        return 0
    if not agents:
        print("No agents registered yet.")
        return 0
    print(paint("2", f"{'ID':<18} {'KIND':<6} {'MACHINE':<10} {'STATE':<12} {'UNREAD':>6}  NAME"))
    for a in agents:
        state = paint("32", "online") if a["online"] else paint("2", rel(a["last_seen"]))
        unread = paint("33;1", str(a["unread"])) if a["unread"] else "0"
        print(f"{a['id']:<18} {a['kind']:<6} {a['machine']:<10} {state:<12} "
              f"{unread:>6}  {a['name']}")
    return 0


def cmd_send(args) -> int:
    body = " ".join(args.message) if args.message else ""
    if args.file:
        body = Path(args.file).expanduser().read_text()
    elif not body and not sys.stdin.isatty():
        body = sys.stdin.read()
    if not body.strip():
        raise SystemExit("agent-link send: nothing to send (give a message, --file or stdin)")
    payload = {"to": args.to, "body": body, "kind": args.kind, "subject": args.subject,
               "message": body}
    if args.reply:
        payload["reply_to"] = args.reply
    if args.meta:
        try:
            payload["meta"] = json.loads(args.meta)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"agent-link send: --meta is not JSON: {exc}") from None
    res = call("POST", "/v1/messages", payload, timeout=TIMEOUT, ident=identity(args))
    m = res["message"]
    if not args.json:
        print(f"sent [{m['id']}] → {','.join(m['recipients'])} ({m['kind']})")
    else:
        print(json.dumps(m, indent=2))
    return 0


def cmd_inbox(args) -> int:
    ident = identity(args)
    query = {"as": ident, "limit": str(args.limit), "unread": "0" if args.all else "1"}
    if args.since:
        query["since_id"] = str(args.since)
    if args.with_id:
        query["with"] = args.with_id
    data = call("GET", "/v1/messages?" + urllib.parse.urlencode(query))
    msgs = data["messages"]
    if args.json:
        print(json.dumps(msgs, indent=2))
        return 0
    if not msgs:
        print(paint("2", "Inbox empty." if not args.all else "No messages yet."))
        return 0
    for m in msgs:
        head = (f"{paint('1;36', '[' + str(m['id']) + ']')} "
                f"{paint('1', m['from'])} → {','.join(m['recipients'])}  "
                f"{paint('2', rel(m['ts']))}")
        kind = "" if m["kind"] == "note" else paint("35", f"  {m['kind']}")
        subj = f"\n  {paint('1', m['subject'])}" if m["subject"] else ""
        body = "\n".join("  " + line for line in m["body"].splitlines() or [""])
        print(head + kind + subj)
        print(body)
        if m.get("meta"):
            print(paint("2", "  meta " + json.dumps(m["meta"], ensure_ascii=False)))
        print()
    if not args.all:
        print(paint("2", f"{len(msgs)} unread · acknowledge with: agent-link read {msgs[-1]['id']}"))
    return 0


def cmd_read(args) -> int:
    ident = identity(args)
    up_to = args.up_to
    if up_to is None:
        data = call("GET", f"/v1/messages?as={urllib.parse.quote(ident)}&limit=1&unread=1")
        if not data["messages"]:
            print("Nothing unread.")
            return 0
        up_to = data["messages"][-1]["id"]
    res = call("POST", "/v1/ack", {"as": ident, "up_to": int(up_to)}, ident=ident)
    print(f"{ident} read up to {res['cursor']}.")
    return 0
def cmd_status(args) -> int:
    ident = identity(args)
    st = call("GET", "/v1/status")
    me = next((a for a in call("GET", "/v1/agents?as=" + urllib.parse.quote(ident))["agents"]
               if a["id"] == ident), {})
    st.update({"as": ident, "cursor": me.get("cursor", 0), "unread": me.get("unread", 0)})
    if args.json:
        print(json.dumps(st, indent=2))
        return 0
    print(f"{st['service']} {st['version']}  {hub_url()}")
    print(f"up since {st['up_since']}  agents {st['agents']}  messages {st['messages']}")
    print(f"you {ident}  unread {st['unread']}  cursor {st['cursor']}")
    return 0


def notify(title: str, text: str) -> None:
    try:
        if platform.system() == "Darwin":
            script = ('display notification ' + json.dumps(text) +
                      ' with title ' + json.dumps(title))
            subprocess.run(["osascript", "-e", script], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif shutil.which("notify-send"):
            subprocess.run(["notify-send", title, text], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def cmd_watch(args) -> int:
    ident = identity(args)
    last = args.since or 0
    print(paint("2", f"watching as {ident} on {hub_url()} · ctrl-c to stop"))
    try:
        while True:
            data = call("GET", "/v1/messages?" + urllib.parse.urlencode(
                {"as": ident, "unread": "0", "since_id": str(last), "limit": "50"}))
            if data["messages"]:
                for m in data["messages"]:
                    last = max(last, m["id"])
                    subj = f" · {m['subject']}" if m["subject"] else ""
                    label = f"{m['from']} [{m['kind']}]{subj}"
                    print(f"\n{paint('1;36', '[' + str(m['id']) + ']')} {label}\n"
                          + "\n".join("  " + line for line in m["body"].splitlines()))
                    if args.notify:
                        notify(f"agent-link · {m['from']}", f"[{m['kind']}] {subj or m['body'][:120]}")
            elif last == 0:
                last = data["cursor"]
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print()
        return 0


# ---------------------------------------------------------------- pickup and listening

def say_state(state: str) -> str:
    return {"queued": paint("33", "queued"), "picked_up": paint("36", "picked up"),
            "answered": paint("32", "answered")}.get(state, state)


def cmd_sent(args) -> int:
    ident = identity(args)
    data = call("GET", "/v1/sent?" + urllib.parse.urlencode({"as": ident,
                                                             "limit": str(args.limit)}))
    msgs = data["messages"]
    if args.json:
        print(json.dumps(msgs, indent=2))
        return 0
    if not msgs:
        print(paint("2", "You have sent nothing yet."))
        return 0
    print(paint("2", f"{'ID':>5} {'TO':<22} {'KIND':<9} {'STATE':<11} {'WHEN':<10} SUBJECT"))
    for m in msgs:
        print(f"{m['id']:>5} {','.join(m['recipients'])[:22]:<22} {m['kind']:<9} "
              f"{say_state(m['state']):<11} {rel(m['ts']):<10} {m['subject']}")
    stuck = [m for m in msgs if m["state"] == "queued"]
    if stuck:
        print(paint("2", f"{len(stuck)} still queued: no listener has picked them up."))
    return 0


def load_listeners() -> dict:
    try:
        data = json.loads(LISTENERS.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_listeners(data: dict) -> None:
    LISTENERS.parent.mkdir(parents=True, exist_ok=True)
    tmp = LISTENERS.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, LISTENERS)


def cmd_listeners(args) -> int:
    local = load_listeners()
    try:
        hub = call("GET", "/v1/listeners")["listeners"]
    except SystemExit:
        hub = []
    if args.json:
        print(json.dumps({"hub": hub, "local": local}, indent=2))
        return 0
    if not hub and not local:
        print(paint("2", "No listeners. Start one in a session with: agent-link listen"))
        return 0
    print(paint("2", f"{'ID':<20} {'STATE':<9} {'HUB':<9} {'PID':<7} SESSION"))
    seen = set()
    for row in hub:
        seen.add(row["id"])
        state = paint("32", row["state"]) if row["listening"] else paint("31", row["state"])
        print(f"{row['id']:<20} {state:<9} {row['age_seconds']:>6}s  "
              f"{str(row.get('pid') or '-'):<7} {row.get('session') or '-'}")
    for ident, row in sorted(local.items()):
        if ident in seen:
            continue
        print(f"{ident:<20} {paint('2', 'local'):<9} {'-':>6}   {str(row.get('pid') or '-'):<7} "
              f"{row.get('session') or '-'}")
    return 0


def wake_prompt(ident: str, msgs: list[dict]) -> str:
    ids = ", ".join(str(m["id"]) for m in msgs)
    last = msgs[-1]["id"]
    return (f"Agent Link wake: {len(msgs)} unread message(s) for {ident} (ids {ids}). "
            f"Call link_inbox as {ident} (or run `AGENT_LINK_ID={ident} agent-link inbox`), "
            f"handle each message, reply with link_send kind=answer reply_to=<id> where an answer "
            f"is owed, then acknowledge up to {last}. Stay inside those messages: no unrelated "
            f"work, no new direction, and do not message Simon unless the message needs him.")


def wake_argv(template: str, session: str, prompt: str, ident: str) -> list[str]:
    """An argv vector, never a shell string: message text cannot become a command."""
    argv = []
    for part in shlex.split(template):
        argv.append(part.replace("{session}", session).replace("{prompt}", prompt)
                    .replace("{id}", ident))
    return argv


def default_wake(cli: str) -> str:
    if cli == "opencode":
        return "opencode run --session {session} {prompt}"
    return ""


def listener_pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def log_line(path: Path | None, text: str) -> None:
    line = time.strftime("%Y-%m-%dT%H:%M:%S ") + text
    print(text, flush=True)
    if path:
        try:
            with path.open("a") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


def listen_loop(ident: str, session: str, cli: str, cwd: str, wake: str, poll: float,
                timeout: float, log: Path | None, once: bool, dry_run: bool,
                max_attempts: int, cooldown: float) -> int:
    pid = os.getpid()
    running = {"up": True}
    code = 0

    def beat(new_state: str, detail: str = "") -> None:
        try:
            call("POST", "/v1/listen", {
                "as": ident, "session": session, "cli": cli, "cwd": cwd, "pid": pid,
                "state": new_state, "detail": detail}, ident=ident, timeout=8)
        except SystemExit:
            pass  # hub restarting: the next beat reconnects

    def stop(signum, frame):  # noqa: ARG001 - signal signature
        running["up"] = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    local = load_listeners()
    local[ident] = {"session": session, "cli": cli, "cwd": cwd, "pid": pid,
                    "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "log": str(log) if log else ""}
    save_listeners(local)

    handled: int = 0
    attempts: dict[int, int] = {}
    cooled: float = 0.0
    last_beat: float = 0.0
    if not dry_run:
        beat("idle", "listener up")
    log_line(log, f"listening as {ident} for {cli} session {session} (pid {pid}, poll {poll}s)")

    while running["up"]:
        if time.time() - last_beat > 20 and not dry_run:
            beat("idle", "listener up")
            last_beat = time.time()
        try:
            inbox = call("GET", "/v1/messages?" + urllib.parse.urlencode(
                {"as": ident, "unread": "1", "limit": "20"}), ident=ident, timeout=10)
        except SystemExit as exc:  # hub unreachable
            log_line(log, f"hub unreachable: {exc}")
            if once:
                code = 1
                break
            beat("error", "hub unreachable")
            time.sleep(poll)
            continue

        msgs = [m for m in inbox["messages"] if m["id"] > handled]
        fresh = [m for m in msgs if attempts.get(m["id"], 0) < max_attempts]
        now = time.time()
        if fresh and now >= cooled:
            ids = [m["id"] for m in fresh]
            prompt = wake_prompt(ident, fresh)
            argv = wake_argv(wake, session, prompt, ident)
            log_line(log, f"{len(fresh)} unread: {ids} → waking session as {ident}")
            if dry_run:
                log_line(log, f"dry run, would run: {argv[0]} … ({len(prompt)} char prompt)")
                cooled = time.time() + cooldown
                if once:
                    break
                continue
            beat("working", f"waking for {ids}")
            last_beat = time.time()
            started = time.time()
            rc = 127
            try:
                proc = subprocess.run(argv, cwd=cwd or None,
                                      env={**os.environ, "AGENT_LINK_ID": ident},
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      timeout=timeout)
                rc = proc.returncode
                tail = proc.stdout.decode(errors="replace").strip().splitlines()[-3:]
                for line in tail:
                    log_line(log, f"  wake: {line[:300]}")
            except subprocess.TimeoutExpired:
                log_line(log, f"wake timed out after {timeout}s; session may still be working")
                rc = 124
            except (OSError, ValueError) as exc:
                log_line(log, f"wake failed to start: {exc}")
            log_line(log, f"wake finished rc={rc} in {time.time() - started:.1f}s")

            # Pickup is only real if the session ran, or it acknowledged the mail itself.
            acked = False
            try:
                after = call("GET", "/v1/messages?" + urllib.parse.urlencode(
                    {"as": ident, "unread": "1", "limit": "1"}), ident=ident, timeout=10)
                acked = after["cursor"] >= max(ids)
            except SystemExit:
                pass
            for mid in ids:
                attempts[mid] = attempts.get(mid, 0) + 1
            if rc == 0 or acked:
                try:
                    call("POST", "/v1/deliver", {"as": ident, "ids": ids,
                                                 "via": f"listener:{cli}"}, ident=ident, timeout=10)
                except SystemExit as exc:
                    log_line(log, f"could not record pickup: {exc}")
                handled = max(handled, max(ids))
                cooled = time.time() + 2
                beat("idle", f"picked up {ids}")
            else:
                cooled = time.time() + cooldown
                log_line(log, f"wake did not confirm {ids}; retrying after {cooldown:.0f}s"
                              f" (attempt {max(attempts.get(i, 0) for i in ids)}/{max_attempts})")
                beat("error", f"wake rc={rc} for {ids}")
            last_beat = time.time()
            if once:
                break
            time.sleep(2)  # let the session ack before we look again
            continue

        if fresh and now < cooled:
            if once:
                break
            time.sleep(min(poll, max(cooled - now, 0.2)))
            continue
        if msgs and not fresh and any(m["id"] > handled for m in msgs):
            # out of wake attempts: say so once, then keep polling quietly
            log_line(log, "unread work left but no wake attempts remain; fix by hand")
            handled = max(m["id"] for m in msgs)
        if once:
            break
        time.sleep(poll)

    if not dry_run:
        beat("stopped", "listener stopped")
    local = load_listeners()
    if local.get(ident, {}).get("pid") == pid:
        local.pop(ident, None)
        save_listeners(local)
    log_line(log, "listener stopped")
    return code


def cmd_listen(args) -> int:
    ident = identity(args)
    if args.stop:
        local = load_listeners()
        row = local.get(ident)
        if not row:
            print(f"no local listener registered for {ident}")
            return 1
        if listener_pid_alive(row.get("pid")):
            os.kill(int(row["pid"]), signal.SIGTERM)
            print(f"sent SIGTERM to {ident} listener pid {row['pid']}")
            return 0
        local.pop(ident, None)
        save_listeners(local)
        print(f"{ident} listener was not running; cleared its record")
        return 0
    if args.status:
        args.json = getattr(args, "json", False)
        return cmd_listeners(args)

    session = (args.session or os.environ.get("OPENCODE_SESSION_ID", "")).strip()
    cli = (args.cli or ("opencode" if os.environ.get("OPENCODE") else "")).strip()
    if not cli:
        print("agent-link listen: pass --cli (opencode|codex|claude) or set it in args")
        return 2
    wake = args.wake or default_wake(cli)
    if not wake:
        print(f"agent-link listen: no default wake for '{cli}'; pass --wake \"…{{session}}…{{prompt}}\"")
        return 2
    if "{prompt}" not in wake:
        print("agent-link listen: --wake must contain {prompt}")
        return 2
    if cli == "opencode" and not session:
        print("agent-link listen: OpenCode needs --session (OPENCODE_SESSION_ID is set inside a session)")
        return 2
    local = load_listeners()
    row = local.get(ident) or {}
    if row.get("pid") and listener_pid_alive(row["pid"]) and int(row["pid"]) != os.getpid():
        print(f"agent-link listen: {ident} already has a listener (pid {row['pid']}); "
              f"stop it with: agent-link listen --stop")
        return 1
    log = Path(args.log).expanduser() if args.log else STATE_DIR / f"listen-{ident}.log"

    if args.daemon:
        pid = os.fork()
        if pid:
            print(f"listening as {ident} in the background (pid {pid})\n"
                  f"  session {session or '-'} · {cli} · log {log}")
            return 0
        os.setsid()
        log.parent.mkdir(parents=True, exist_ok=True)
        quiet = os.open(os.devnull, os.O_RDWR)
        os.dup2(quiet, 1)
        os.dup2(quiet, 2)
    print(f"listening as {ident} · {cli} · session {session or '-'} · cwd {args.cwd or os.getcwd()}")
    print(paint("2", f"wake: {wake}\nlog: {log}"))
    return listen_loop(ident, session, cli, args.cwd or os.getcwd(), wake, args.poll,
                       args.timeout, log, args.once, args.dry_run, args.max_attempts,
                       args.cooldown)



# ---------------------------------------------------------------- work ledger

def task_line(t: dict) -> str:
    step = (f"step {t['current_step']}/{len(t['steps'])} {t['step_label']}"
            if t["current_step"] else "no step")
    age = t["age_seconds"]
    when = f"{int(age)}s" if age < 60 else f"{int(age // 60)}m" if age < 3600 else f"{int(age // 3600)}h"
    line = (f"{t['id']:>4} {state_paint(t['state']):<20} {t['owner'] or '-':<18} "
            f"{step:<28} upd {when:<5} {t['title']}")
    if t["state"] == "blocked" and t["decision"]:
        line += paint("33", f"  needs: {t['decision']}")
    return line


def state_paint(state: str) -> str:
    colour = {"blocked": "33", "done": "32", "underway": "36", "review": "35"}.get(state, "2")
    return paint(colour, state)


def show_task(t: dict) -> None:
    step = f"step {t['current_step']}/{len(t['steps'])} {t['step_label']}" if t["current_step"] \
        else "no step"
    print(f"{paint('1;36', '[' + str(t['id']) + ']')} {paint('1', t['title'])}")
    print(f"  {t['state']} · {t['owner'] or 'unowned'} · {step} · updated {rel(t['updated'])}")
    if t["outcome"]:
        print(f"  outcome: {t['outcome']}")
    if t["ticket"]:
        print(f"  ticket: {t['ticket']}")
    for s in t["steps"]:
        mark = {"done": "x", "active": ">", "skipped": "-"}.get(s["state"], " ")
        note = f"  {paint('2', s['note'])}" if s["note"] else ""
        print(f"   {mark}{s['n']}. {s['title'] or 'step ' + str(s['n'])}"
              f" [{s['state']}]{note}")
    if t["evidence"]:
        print("  evidence: " + "; ".join(t["evidence"]))
    if t["decision"]:
        print(paint("33", "  decision needed: " + t["decision"]))
    if t["watchers"]:
        print(paint("2", "  followers: " + ", ".join(t["watchers"])))


def cmd_work(args) -> int:
    ident = identity(args)
    what, rest = args.what, args.rest
    lease = (args.lease or os.environ.get("AGENT_LINK_SESSION")
             or os.environ.get("OPENCODE_SESSION_ID") or "").strip()

    def post(path: str, payload: dict) -> dict:
        payload = {"as": ident, **payload}
        return call("POST", path, payload, ident=ident)["task"]

    if what == "open":
        title = " ".join(rest).strip()
        if not title:
            raise SystemExit("agent-link work open: give the task a title")
        t = post("/v1/work/tasks", {"title": title, "outcome": args.outcome or "",
                                    "ticket": args.ticket or "",
                                    "watchers": args.follow or None})
    elif what in ("claim", "step", "block", "done", "assign", "follow", "get"):
        if not rest:
            raise SystemExit(f"agent-link work {what}: give a task id")
        task = rest[0]
        if what == "get":
            t = call("GET", f"/v1/work/tasks/{task}")["task"]
        elif what == "claim":
            plan = [x.strip() for chunk in (args.plan or []) for x in chunk.split(",") if x.strip()]
            t = post(f"/v1/work/tasks/{task}/claim", {"plan": plan, "note": args.note or "",
                                                      "lease": lease})
        elif what == "step":
            n = rest[1] if len(rest) > 1 else None
            t = post(f"/v1/work/tasks/{task}/step", {"n": n, "note": args.note or "",
                                                     "state": args.state or "",
                                                     "lease": lease})
        elif what == "block":
            reason = " ".join(rest[1:]).strip() or args.note
            if not reason:
                raise SystemExit("agent-link work block: say what is needed")
            t = post(f"/v1/work/tasks/{task}/block", {"reason": reason, "lease": lease})
        elif what == "done":
            t = post(f"/v1/work/tasks/{task}/done", {"evidence": args.evidence or [],
                                                     "summary": args.summary or "",
                                                     "lease": lease})
        elif what == "assign":
            if len(rest) < 2:
                raise SystemExit("agent-link work assign: give a task and an owner")
            t = post(f"/v1/work/tasks/{task}/assign", {"owner": rest[1]})
        else:  # follow
            t = post(f"/v1/work/tasks/{task}/watch", {"add": args.add or [ident],
                                                      "remove": args.remove or []})
    elif what == "list":
        state = rest[0] if rest else None
        tasks = call("GET", "/v1/work/tasks?" + urllib.parse.urlencode(
            {"state": state or "", "limit": args.limit}))["tasks"]
        if args.json:
            print(json.dumps(tasks, indent=2))
            return 0
        if not tasks:
            print(paint("2", "The board is empty."))
            return 0
        for t in tasks:
            print(task_line(t))
        return 0
    elif what == "events":
        data = call("GET", "/v1/work/events?" + urllib.parse.urlencode(
            {"since": args.since, "limit": args.limit}))
        if args.json:
            print(json.dumps(data, indent=2))
            return 0
        for e in data["events"]:
            extra = (e["detail"].get("summary") or e["detail"].get("reason")
                     or e["detail"].get("title") or e["detail"].get("owner")
                     or e["detail"].get("step") or "")
            print(f"{e['seq']:>5} {rel(e['ts']):<8} {e['kind']:<13}"
                  + (f" task {e['task']}" if e["task"] else "")
                  + f"  {e['actor']}  {extra}")
        if not data["events"]:
            print(paint("2", "Nothing after that cursor."))
        return 0
    else:
        raise SystemExit(f"agent-link work: unknown action {what}")

    if args.json:
        print(json.dumps(t, indent=2))
    else:
        show_task(t)
    return 0

def cmd_mcp(args) -> int:
    """stdio MCP server: forward JSON-RPC lines to the hub at /mcp/<id>."""
    ident = identity(args)
    url = f"{hub_url()}/mcp/{urllib.parse.quote(ident)}"
    token = os.environ.get("AGENT_LINK_TOKEN") or config().get("token")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        payload = json.dumps(req).encode()
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(url, data=payload, headers=headers, method="POST"),
                    timeout=60) as resp:
                raw = resp.read().decode()
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode(errors="replace")
        except urllib.error.URLError:
            raw = json.dumps({"jsonrpc": "2.0", "id": req.get("id"),
                              "error": {"code": -32000, "message": "hub unreachable"}})
        if raw.strip():
            sys.stdout.write(raw + "\n")
            sys.stdout.flush()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agent-link", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"agent-link {VERSION}")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp):
        sp.add_argument("--as", dest="as_id", metavar="ID", help="act as this identity")

    sp = sub.add_parser("init", help="write the config and register this machine")
    sp.add_argument("--id", help="identity, e.g. mac-opencode or fedora-opencode")
    sp.add_argument("--name", help="human name shown to others")
    sp.add_argument("--machine", help="machine label (mac, home, ubuntu03…)")
    sp.add_argument("--url", help=f"hub URL (default {DEFAULT_URL})")
    sp.add_argument("--kind", choices=["agent", "human", "machine"])
    sp.add_argument("--description", help="what this agent is for")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("id", aliases=["whoami"], help="show this identity and hub")
    common(sp)
    sp.set_defaults(func=cmd_id)

    sp = sub.add_parser("agents", help="who is on the bus")
    sp.add_argument("--json", action="store_true")
    common(sp)
    sp.set_defaults(func=cmd_agents)

    sp = sub.add_parser("send", help="send a message")
    sp.add_argument("to", help="recipient id or '*' for everyone")
    sp.add_argument("message", nargs="*", help="the message text")
    sp.add_argument("-k", "--kind", default="note",
                    choices=["note", "task", "question", "answer", "handoff", "result", "status"])
    sp.add_argument("-s", "--subject", default="")
    sp.add_argument("--reply", type=int, help="id of the message being answered")
    sp.add_argument("--meta", help="JSON object with structured payload")
    sp.add_argument("--file", help="read the body from this file")
    sp.add_argument("--json", action="store_true")
    common(sp)
    sp.set_defaults(func=cmd_send)

    sp = sub.add_parser("inbox", help="read messages sent to you")
    sp.add_argument("-a", "--all", action="store_true", help="include already-read messages")
    sp.add_argument("-n", "--limit", type=int, default=20)
    sp.add_argument("--since", type=int, default=0)
    sp.add_argument("--with", dest="with_id", metavar="ID", help="only from this agent")
    sp.add_argument("--json", action="store_true")
    common(sp)
    sp.set_defaults(func=cmd_inbox)

    sp = sub.add_parser("read", help="acknowledge messages up to an id")
    sp.add_argument("up_to", nargs="?", type=int)
    common(sp)
    sp.set_defaults(func=cmd_read)

    sp = sub.add_parser("status", help="hub health and your cursor")
    sp.add_argument("--json", action="store_true")
    common(sp)
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("watch", help="follow new messages in a terminal")
    sp.add_argument("-i", "--interval", type=float, default=5)
    sp.add_argument("--since", type=int, default=0)
    sp.add_argument("--notify", action="store_true", help="also raise a desktop notification")
    common(sp)
    sp.set_defaults(func=cmd_watch)

    sp = sub.add_parser("sent", help="messages you sent, with queued/picked up/answered state")
    sp.add_argument("-n", "--limit", type=int, default=10)
    sp.add_argument("--json", action="store_true")
    common(sp)
    sp.set_defaults(func=cmd_sent)

    sp = sub.add_parser("listeners", help="who is listening for wakes, and on which session")
    sp.add_argument("--json", action="store_true")
    common(sp)
    sp.set_defaults(func=cmd_listeners)

    sp = sub.add_parser("listen", help="wake this idle session when a message arrives")
    sp.add_argument("--session", help="session id to resume (OpenCode: OPENCODE_SESSION_ID)")
    sp.add_argument("--cli", help="opencode|codex|claude (default: detect)")
    sp.add_argument("--cwd", help="working directory for the wake (default: current)")
    sp.add_argument("--wake", help="wake command with {session}, {prompt} placeholders")
    sp.add_argument("--poll", type=float, default=3.0, help="seconds between inbox checks")
    sp.add_argument("--timeout", type=float, default=900.0, help="max seconds per wake")
    sp.add_argument("--cooldown", type=float, default=120.0,
                    help="seconds before re-waking for the same unread burst")
    sp.add_argument("--max-attempts", type=int, default=3, help="wakes per message")
    sp.add_argument("--log", help="listener log file (default ~/.config/agent-link/listen-<id>.log)")
    sp.add_argument("--once", action="store_true", help="one pass, then exit (for tests)")
    sp.add_argument("--dry-run", action="store_true", help="record pickup but do not wake")
    sp.add_argument("--daemon", action="store_true", help="detach and keep listening")
    sp.add_argument("--status", action="store_true", help="show listeners and exit")
    sp.add_argument("--stop", action="store_true", help="stop this identity's listener")
    sp.add_argument("--json", action="store_true")
    common(sp)
    sp.set_defaults(func=cmd_listen)

    sp = sub.add_parser("work", help="the fleet ledger: open, claim, plan, step, block, done")
    sp.add_argument("what", choices=["open", "claim", "step", "block", "done", "list", "get",
                                     "events", "assign", "follow"])
    sp.add_argument("rest", nargs="*", help="task id, owner or title words")
    sp.add_argument("--outcome", help="what finished looks like (open)")
    sp.add_argument("--ticket", help="issue or URL the task came from (open)")
    sp.add_argument("--follow", action="append", metavar="ID", help="also notify this identity")
    sp.add_argument("--plan", action="append", metavar="STEPS",
                    help="comma-separated plan steps (claim)")
    sp.add_argument("--note", help="one-line note for step/claim")
    sp.add_argument("--state", choices=["active", "done", "skipped"], help="step state")
    sp.add_argument("--evidence", action="append", metavar="TEXT", help="branch, PR, test result")
    sp.add_argument("--summary", help="one-line summary when finishing")
    sp.add_argument("--add", action="append", metavar="ID", help="follower to add")
    sp.add_argument("--remove", action="append", metavar="ID", help="follower to remove")
    sp.add_argument("--lease", help="session id that owns the claim (default: $AGENT_LINK_SESSION,"
                                    " then $OPENCODE_SESSION_ID); required for claim and for"
                                    " step/block/done")
    sp.add_argument("--since", type=int, default=0, help="event cursor (events)")
    sp.add_argument("-n", "--limit", type=int, default=20)
    sp.add_argument("--json", action="store_true")
    common(sp)
    sp.set_defaults(func=cmd_work)

    sp = sub.add_parser("mcp", help="stdio MCP server (for clients without remote MCP)")
    common(sp)
    sp.set_defaults(func=cmd_mcp)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
