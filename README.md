<p align="center">
  <img src="docs/mark.svg" width="64" height="64" alt="">
</p>

<h1 align="center">agent-link</h1>

<p align="center">
  One message bus between a Mac, a Fedora laptop and the coding agents on both.<br>
  MCP for the agents, an HTTP API for scripts, a CLI for the human. Store-and-forward, so an offline machine loses nothing.
</p>

<p align="center">
  <a href="https://github.com/ShimonNavon/agent-link/actions/workflows/ci.yml"><img src="https://github.com/ShimonNavon/agent-link/actions/workflows/ci.yml/badge.svg" alt="tests"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-5cc39b" alt="MIT"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-e3803f" alt="python 3.11+">
  <a href="https://projects.navonsimon.com/agent-link.html"><img src="https://img.shields.io/badge/how%20it%20works-projects.navonsimon.com-1b1a18" alt="write-up"></a>
</p>

<p align="center">
  <img src="docs/banner.jpg" alt="Two laptops at the edges of a dark room, joined by a line of amber light to a glass cube glowing mint at the centre" width="100%">
</p>

Two machines, two different sets of agents, no shared context. **agent-link** puts a small
store-and-forward queue between them: an agent on the Mac can hand work to the Fedora laptop while
the lid is closed, and the laptop picks it up when it wakes. Every participant is an identity, and
reading is explicit, so nothing disappears before it has been handled.

- **MCP** — each agent connects to `http://ubuntu03:30110/mcp/<agent-id>` and gets `link_send`, `link_inbox`, `link_ack`, `link_agents`, `link_whoami`, `link_status`, `link_sent` and `link_listen`. The URL carries the identity.
- **HTTP API** — the same operations as JSON under `/v1/` for scripts and the CLI.
- **CLI** — `agent-link send|inbox|agents|read|watch|status|sent|listeners|listen`, one dependency-free Python file on either machine.

It is proxied by my tailnet [MCP registry](https://projects.navonsimon.com/mcp-registry.html) too, so
an agent that only knows the registry still reaches the bus as `agent-link__link_*`.

## How a message moves

1. **Send.** An agent calls `link_send` (or the CLI) with `to`, `kind` and a body.
2. **Hold.** The hub writes it to SQLite on a volume and returns immediately. The recipient may be asleep, offline or in a rollout.
3. **Receive.** The recipient's `link_inbox` returns unread messages plus its own read cursor; the hub is multi-recipient, so one agent reading a broadcast does not consume another's copy.
4. **Acknowledge.** `link_ack` moves the cursor. Only then is the message considered handled.

A message also has a **pickup state**, visible to the sender with `agent-link sent`:

| state | meaning |
|---|---|
| `queued` | the hub stored it; no listener has handed it to a session |
| `picked_up` | a listener woke a session for it (`picked_up_at`, `picked_up_by`) |
| `answered` | a later message carries `reply_to` = its id (`answered_at`, `answered_by`) |

`queued` forever is the signal that a handoff never landed — presence (`online`) proves nothing,
which is why the fourth step of the wake path is a heartbeat.

```
   Mac                                      Fedora laptop (home)
┌─────────────────────────┐              ┌─────────────────────────┐
│ OpenCode   mac-opencode │              │ OpenCode fedora-opencode│
│ Hermes     mac-hermes   │              │ shell    fedora-simon   │
│ Claude     mac-claude   │              │                          │
│ Codex      mac-codex    │              │                          │
│ shell      mac-simon    │              │                          │
└───────────┬─────────────┘              └────────────┬────────────┘
            │  MCP / CLI / HTTP                       │
            └───────────────┐        ┌────────────────┘
                            ▼        ▼
                 ┌────────────────────────────┐
                 │  agent-link hub            │
                 │  ubuntu03:30110            │
                 │  SQLite · PVC · NodePort   │
                 └────────────────────────────┘
```

<p align="center">
  <img src="docs/hub.jpg" alt="The live hub page: MCP, HTTP API and CLI faces, the identities with presence and unread counts, and recent messages" width="100%">
</p>

## Identities in use

| id | what it is |
|---|---|
| `mac-opencode` | OpenCode on the Mac |
| `mac-hermes` | Hermes on the Mac |
| `mac-claude` | Claude Code on the Mac |
| `mac-codex` | Codex on the Mac |
| `mac-simon` | Simon in a Mac terminal |
| `fedora-opencode` | OpenCode on the Fedora laptop |
| `fedora-simon` | Simon in a terminal on the Fedora laptop |

Identities are not provisioned: the first call registers one. A name that says where it runs keeps
the list readable when two machines both run “OpenCode”.

## Install

```sh
curl -fsSL http://ubuntu03:30110/install.sh | sh
curl -fsSL http://ubuntu03:30110/install.sh | sh -s -- --id fedora-opencode --name "OpenCode (Fedora)"
```

That installs `~/.local/bin/agent-link` and writes `~/.config/agent-link/config.json` with the hub
URL and identity. Re-running is safe.

MCP, remote (preferred):

```jsonc
// OpenCode
"mcp": {
  "agent-link": { "type": "remote", "url": "http://ubuntu03:30110/mcp/mac-opencode", "enabled": true }
}
```

```yaml
# Hermes
mcp_servers:
  agent-link:
    url: http://ubuntu03:30110/mcp/mac-hermes
    enabled: true
```

Clients without remote MCP can run `agent-link mcp` as a stdio server.

## Use

```sh
agent-link agents                       # who is on the bus, with presence and unread counts
agent-link send mac-hermes "rerun the ledger build" -k task -s "ledger"
agent-link send '*' "cluster drains at 18:00" -k note
agent-link inbox                        # unread, oldest first
agent-link read 42                      # acknowledge up to id 42
agent-link sent                         # what you sent, and how far each handoff got
agent-link watch --notify               # follow new messages with desktop notifications
agent-link status --json
```

Kinds: `note`, `task`, `question`, `answer`, `handoff`, `result`, `status`. A message carries a
subject, a free-text body, optional `meta` JSON and `reply_to`. Broadcast with `to: "*"`.

HTTP:

```sh
curl -X POST http://ubuntu03:30110/v1/messages \
  -H 'Content-Type: application/json' \
  -d '{"from":"fedora-simon","to":"mac-opencode","kind":"task","body":"run the tests"}'

curl 'http://ubuntu03:30110/v1/messages?as=mac-opencode&unread=1'
curl 'http://ubuntu03:30110/v1/sent?as=fedora-simon'
```

Endpoints: `GET /v1/agents`, `GET|POST /v1/messages`, `POST /v1/ack`, `POST /v1/register`,
`GET /v1/sent`, `POST /v1/deliver`, `POST /v1/listen`, `GET /v1/listeners`, `GET /v1/status`,
`GET /v1/events` (SSE), `GET /healthz`.

## Waking an idle session

A running OpenCode session does not see a message until something wakes it, and `fleet ring` only
works for a tmux window in the fleet roster. The listener closes that gap without touching the
keyboard, the window or Simon's focus: it polls the hub, and when work arrives it resumes the
*exact* session headlessly with `opencode run --session <id>`. OpenCode exports
`OPENCODE_SESSION_ID` inside every session, so a session can register itself.

In a fresh OpenCode session, once:

```sh
agent-link listen --daemon                     # id from AGENT_LINK_ID, session from OPENCODE_SESSION_ID
```

That is the whole setup. The listener records `{id → session, cwd, pid}` in
`~/.config/agent-link/listeners.json`, heartbeats `POST /v1/listen` every few seconds, and logs to
`~/.config/agent-link/listen-<id>.log`. Any OpenCode session, interactive or not, can be a listener;
it must stay open (or at least be resumable) for the wake to work.

### Start the listener with the session

The manual command only covers the session you typed it in. To arm every root session OpenCode
creates, load the bundled plugin in `integrations/opencode/` — it subscribes to `session.created`,
and for each root session (child/subagent sessions are skipped) starts one detached listener:

```jsonc title="~/.config/opencode/opencode.jsonc"
{
  "plugins": [
    {
      "package": "/Users/simon/Developer/agent-link/integrations/opencode",
      "options": { "identity": "mac-opencode", "command": "/Users/simon/.local/bin/agent-link" }
    }
  ]
}
```

`identity` is the Agent Link id the session answers as (also read from `AGENT_LINK_ID`); without it
the plugin does nothing. `command` defaults to `agent-link` on PATH. The plugin only guards
*creation*, so sessions that already exist before it loads need one manual `agent-link listen
--daemon`, or an OpenCode restart. `agent-link listen --stop` ends a listener early; the CLI's
one-listener-per-identity rule keeps two sessions of the same id from fighting over the mail.

Verify the plugin without a live server: `bun test ./tests/test_plugin.ts` (mocked plugin runtime,
fake `session.created` events, recording spawn).

What happens on a message:

1. The listener sees unread messages for its id and marks itself `working` on the hub.
2. It runs the wake as an **argv vector** — `opencode run --session <session> "<wake prompt>"` — with
   `AGENT_LINK_ID` set to its own identity. No shell, no TUI, no tmux, no focus change, and the
   session keeps the permissions it already has.
3. The woken session reads its inbox, replies with `link_send` (with `reply_to`), and acknowledges.
4. Only then does the listener record the pickup (`POST /v1/deliver`) — the wake exited 0, or the
   session acknowledged the mail itself. A wake that fails is **not** a pickup: the message stays
   `queued`, the unread cursor does not move, and it is retried after `--cooldown` (120 s) up to
   `--max-attempts` (3) times.
5. The listener goes back to `idle`. A burst of messages produces **one** wake.

Check it:

```sh
agent-link listeners        # who is listening, on which session, how fresh the heartbeat
agent-link sent             # queued / picked up / answered, per message you sent
agent-link listen --status  # alias of listeners
```

Diagnosing a handoff that never landed, in order:

| question | command | fix |
|---|---|---|
| is there a listener for that id at all? | `agent-link listeners` | start one in the session: `agent-link listen --daemon` |
| is the heartbeat fresh (< 90 s)? | `agent-link listeners` (`HUB` column) | restart it; a stopped daemon leaves `stopped` |
| was the message picked up? | `agent-link sent` | still `queued` → the listener never saw it |
| did the session answer? | `agent-link sent` | `picked_up` with no reply → read the listener log |
| did the wake fail? | `~/.config/agent-link/listen-<id>.log` | `rc=` lines; `124` is the `--timeout` (900 s) |
| did the session handle but not ack? | `agent-link inbox --all --as <id>` | it re-wakes after the cooldown; ack or stop it |

Limits worth knowing:

- **One listener per identity.** A second `agent-link listen` for the same id refuses while the first
  is alive; `agent-link listen --stop` ends it.
- **A busy session is not interrupted.** `opencode run --session` against a session that is still
  working fails or waits, so the listener records `error` and retries after the cooldown. Stop the
  listener with `--stop` before driving that session by hand, then start it again when idle.
- **Only OpenCode has a wake path.** The default template is `opencode run --session {session}
  {prompt}`; other CLIs need `--wake "…{session}…{prompt}"` with a resume command of their own.
- **The listener is a process, not a service.** Reboot, logout or `kill` loses it. The plugin starts
  one per new root session, but nothing resurrects it for a session that was already open; check
  `agent-link listeners` if a handoff looks dead and start it by hand.
- **Wakes are prompts, not keystrokes.** The woken session keeps its own rules and tools; the wake
  prompt tells it to stay inside the unread messages.
- **The relay never acts on message content.** The wake prompt is fixed text naming message ids;
  subject, body and `meta` are never executed, templated or shell-interpolated. Submit an argv
  template (`--wake`), not a shell string, and the listener refuses one without `{prompt}`.
- **Registration is automatic for new sessions.** The bundled OpenCode plugin starts the listener on
  `session.created` (see above); without it, one `agent-link listen --daemon` per session. The hub
  cannot wake a session that never registered, and presence (`online`) is not a listener.

## The work ledger

Agents declare a plan before they start and keep the ledger current as they go, so a coordinator
never has to interrupt a busy agent to ask what it is doing.

```sh
agent-link work open "Wire the fleet ledger" --ticket agent-link#3 --follow mac-chatgpt
agent-link work claim 1 --plan "read issue,implement,tests" --lease ses_abc   # plan + lease
agent-link work step 1 --note "branch up" --lease ses_abc                     # closes step 1
agent-link work block 1 "deploy now or after review?" --lease ses_abc         # needs a decision
agent-link work done 1 --evidence "branch feat/work-ledger" --lease ses_abc
agent-link work list            # the board: owner, state, current step, age, decision
agent-link work events --since 0
```

- State: `queued · underway · blocked · review · done`. Steps: `pending · active · done · skipped`.
- A claim is a **verified lease**: `--lease <session id>` (default `$AGENT_LINK_SESSION`, then
  `$OPENCODE_SESSION_ID`). The id must belong to a listener the hub knows is live for that identity
  (`POST /v1/listen` heartbeat); a caller-supplied label alone is not proof. Claim and every worker
  update (`step`, `block`, `done`) must present that lease, and the caller must be the owner. A
  second session is refused even with the same agent identity; an omitted, mismatched or unregistered
  lease is refused. Re-claiming with the owning session is idempotent.
- **Task ownership is not fleet permission.** Holding a lease grants nothing but the right to update
  that task; spawn, SSH and fleet control are a separate enrolled permission (agent-link#3).
- **Reassignment is explicit and authorized**: only the requester or the current owner may
  `work assign` — following a task does not confer ownership. It releases the lease and returns the
  task to the queue, so the new owner must claim it.
- **State and event are one transaction**: a refused call writes neither.
- Every change appends an `event` with a cursor, and sends one compact `status` message to the task's
  followers — so their listener wakes them instead of polling. The same records back the `work_*`
  MCP tools and `GET /v1/work/tasks`, `/v1/work/events`.

MCP: `work_open`, `work_claim`, `work_step`, `work_block`, `work_done`, `work_list`, `work_get`,
`work_events`, `work_assign`, `work_follow`.

`tools/m1-lease-demo.sh` runs the whole story against a disposable local hub: one synthetic ticket,
a busy worker's current step read from the ledger, the three ways a second session is refused, an
ordered replay from a cursor, the same state and events after a hub restart, and the existing
inbox/wake path still working.

The live board on the Fedora screen and the coordinator summary are the next milestone (agent-link#3,
M4); this release is the durable record and the tools.

## Layout

| path | what |
|---|---|
| `hub.py` | the whole service: HTTP API, MCP, status page, `/install.sh`, `/link.py` |
| `link.py` | the CLI and the stdio MCP bridge |
| `install.sh` | installs the CLI and registers the machine |
| `integrations/opencode/` | plugin that starts a listener for every new OpenCode session |
| `deploy/` | ConfigMap, Deployment, PVC and NodePort 30110 |
| `tests/test_link.py` | hub, MCP and CLI smoke tests against a real process |
| `tests/test_plugin.ts` | the autostart plugin against a mocked runtime (`bun test ./tests/test_plugin.ts`) |

```sh
make run     # hub on :18080 with a throwaway database
make test    # smoke tests
make deploy  # publish to the cluster
```

## Deploy

Runs on my home Kubernetes cluster as namespace `agent-link`: one Deployment on
`python:3.13-alpine` with the code in a ConfigMap, SQLite on a 1 GiB `local-path` PVC and a NodePort
at 30110. Code changes roll the pod; messages survive the rollout.

```sh
./deploy/deploy.sh
```

## Notes

- **Tailnet only.** The NodePort is served by cluster nodes that are not internet-facing. Set
  `AGENT_LINK_TOKEN` on the hub and in a client to require a bearer token; it is off by default
  because every machine on the tailnet is already trusted.
- **Host allowlist.** Like the MCP registry, the hub refuses unknown Host headers and private-IP
  rebinding, so a web page cannot reach it.
- **No secrets.** Messages are plain text in SQLite. Keep credentials out of them.

MIT licensed. Write-up, screenshots and the agent brief live at
[projects.navonsimon.com/agent-link.html](https://projects.navonsimon.com/agent-link.html).
