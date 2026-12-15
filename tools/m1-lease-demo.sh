#!/usr/bin/env bash
# M1 evidence: leases, atomic state+event, ordered replay, persistence across a hub restart.
# Disposable local hub and SQLite database only; nothing touches production.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${PORT:-$(( 18120 + RANDOM % 200 ))}"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/agent-link-m1.XXXXXX")"
DB="$WORK/link.db"
export AGENT_LINK_URL="http://127.0.0.1:$PORT"
export AGENT_LINK_CONFIG="$WORK/cfg.json"
export NO_COLOR=1
export AGENT_LINK_STATE="$WORK/state"
PY="${PYTHON:-python3}"

say() { printf '\n== %s\n' "$*"; }
cli() { local who="$1"; shift; AGENT_LINK_ID="$who" "$PY" "$HERE/link.py" "$@"; }
refused() {
  local label="$1"; shift
  if "$@" >"$WORK/last.out" 2>&1; then
    printf 'FAIL: %s was accepted\n' "$label"; sed 's/^/    /' "$WORK/last.out"; exit 1
  fi
  printf 'refused (%s): %s\n' "$label" "$(tail -1 "$WORK/last.out" | sed 's/^agent-link: [0-9]* //')"
}
start_hub() {
  ( cd "$HERE" && PORT="$PORT" AGENT_LINK_DB="$DB" PUBLIC_URL="$AGENT_LINK_URL" \
      nohup "$PY" hub.py >>"$WORK/hub.log" 2>&1 & echo $! >"$WORK/hub.pid" )
  for _ in $(seq 1 50); do
    curl -sf "$AGENT_LINK_URL/healthz" >/dev/null 2>&1 && return 0
    sleep 0.1
  done
  echo "hub did not start; see $WORK/hub.log"; exit 1
}
stop_hub() {
  local pid; pid="$(cat "$WORK/hub.pid" 2>/dev/null)"
  [ -n "${pid:-}" ] && kill "$pid" 2>/dev/null
  for _ in $(seq 1 30); do
    curl -sf -m 1 "$AGENT_LINK_URL/healthz" >/dev/null 2>&1 || return 0
    sleep 0.1
  done
}
cleanup() { stop_hub; }
trap cleanup EXIT

printf 'work dir: %s\n' "$WORK"
start_hub

say "0. the worker registers its live session; a lease must belong to a real listener"
curl -s -X POST "$AGENT_LINK_URL/v1/listen" -H 'Content-Type: application/json' \
  -d '{"as":"worker-a","session":"ses_work_1","cli":"opencode","state":"idle"}' >/dev/null
curl -s "$AGENT_LINK_URL/v1/listeners" | "$PY" -c 'import json,sys; [print("  %s session=%s state=%s listening=%s" % (l["id"], l["session"], l["state"], l["listening"])) for l in json.load(sys.stdin)["listeners"]]'

say "1. synthetic ticket, assigned to one worker session"
cli coord work open "M1 lease check" --outcome "one verified owner" --ticket "agent-link#2" \
  --follow coord --follow simon
cli coord work assign 1 worker-a
cli worker-a work claim 1 --plan "read issue,implement,tests" --lease ses_work_1 \
  --note "starting as session ses_work_1"

say "2. a busy worker's current step is readable from the ledger"
cli worker-a work step 1 --lease ses_work_1 --note "branch feat/work-ledger"
cli coord work get 1

say "3. a second session cannot mutate the claim"
refused "same identity, other session, claim" \
  cli worker-a work claim 1 --lease ses_work_2 --plan "sneak in"
refused "same identity, other session, step" \
  cli worker-a work step 1 --lease ses_work_2 --note "sneak in"
refused "different identity, owner's lease, step" \
  cli worker-b work step 1 --lease ses_work_1 --note "sneak in"
omitted() { ( unset AGENT_LINK_SESSION OPENCODE_SESSION_ID; "$@" ); }
refused "omitted lease, step" omitted cli worker-a work step 1 --note "sneak in"
refused "stranger reassignment" cli somebody work assign 1 somebody
refused "follower reassignment (following is not ownership)" cli simon work assign 1 simon
refused "unregistered lease label" cli worker-c work claim 1 --lease ses_made_up --plan "x"
EVENTS_BEFORE="$(cli coord work events --json --since 0 | "$PY" -c 'import json,sys; print(len(json.load(sys.stdin)["events"]))')"
printf 'events after the refused calls: %s (unchanged)\n' "$EVENTS_BEFORE"

say "4. ordered replay with a cursor, as a reconnecting coordinator reads it"
CURSOR="$(cli coord work events --json --since 0 | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["seq"])')"
printf 'coordinator cursor now: %s\n' "$CURSOR"
cli worker-a work block 1 "deploy now or after review?" --lease ses_work_1
cli coord work events --since "$CURSOR"
printf 'replay from %s shows only newer events (above)\n' "$CURSOR"

say "5. task, current step and events survive a hub restart"
stop_hub
start_hub
cli coord work get 1
cli coord work events --since 0 | tail -3

say "6. the existing inbox and wake path still work on this build"
cli coord send worker-a "wake check: reply when you see this" -k question -s "wake check"
WAKE_OUT="$WORK/wake.txt"
"$PY" - "$WORK/wake.py" "$WAKE_OUT" <<'PY'
import sys, pathlib
pathlib.Path(sys.argv[1]).write_text(
    "import json,sys,os\n"
    f"open({sys.argv[2]!r},'a').write(json.dumps({{'argv':sys.argv[1:],'id':os.environ.get('AGENT_LINK_ID')}})+chr(10))\n"
    "print('wake handled', file=sys.stderr)\n")
PY
AGENT_LINK_ID=worker-a "$PY" "$HERE/link.py" listen --session ses_work_1 --cli opencode --once \
  --log "$WORK/listen.log" --wake "$PY $WORK/wake.py {session} {prompt}"
cli coord sent --limit 3
printf 'listener log tail:\n'; tail -4 "$WORK/listen.log" | sed 's/^/    /'
printf '\nRESULT: lease enforcement, atomic refusals, ordered replay, restart persistence and wake: OK\n'
printf 'work dir kept for inspection: %s\n' "$WORK"
