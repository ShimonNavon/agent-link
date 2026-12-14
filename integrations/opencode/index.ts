/**
 * Agent Link listener autostart — an OpenCode server plugin.
 *
 * Loads as a plugin directory (see README, "Start the listener with the session"),
 * and for every root session OpenCode creates it starts
 *   agent-link listen --as <id> --session <id> --cli opencode --cwd <dir> --daemon
 * so a fresh session is armed without a human typing anything. The listener
 * heartbeats on the hub and wakes that exact session with
 * `opencode run --session <id>` when mail arrives. Child sessions (subagents) are
 * skipped, and the CLI refuses a second listener for the same identity, so a
 * session cannot steal another one's mail.
 *
 * Options (opencode.json):
 *   identity  Agent Link id for this agent, e.g. "mac-opencode". Also read from
 *             AGENT_LINK_ID. Without it the plugin does nothing.
 *   command   CLI to run, default "agent-link" (absolute path if the server's
 *             PATH does not have it).
 */
import { Plugin } from "@opencode/plugin"

export type ListenOptions = {
  identity: string
  session: string
  cwd: string
  command?: string
}

export function listenArgs(options: ListenOptions): string[] {
  return [
    options.command || "agent-link",
    "listen",
    "--as", options.identity,
    "--session", options.session,
    "--cli", "opencode",
    "--cwd", options.cwd,
    "--daemon",
  ]
}

export default Plugin.define({
  id: "agent-link-listen",
  async setup(ctx) {
    const identity = String(ctx.options.identity ?? process.env.AGENT_LINK_ID ?? "").trim()
    if (!identity) {
      console.warn("agent-link-listen: set options.identity (e.g. mac-opencode) in opencode.json")
      return
    }
    const command = typeof ctx.options.command === "string" ? ctx.options.command : "agent-link"
    const controller = new AbortController()

    void (async () => {
      for await (const event of ctx.event.subscribe({
        types: ["session.created"],
        signal: controller.signal,
      })) {
        const ev = event as {
          properties?: { info?: { id?: string; parentID?: string }; id?: string; parentID?: string }
        }
        const info = ev.properties?.info ?? ev.properties
        if (!info?.id || info.parentID) continue
        const argv = listenArgs({ identity, session: info.id, cwd: ctx.location.directory, command })
        try {
          Bun.spawn(argv, {
            cwd: ctx.location.directory,
            stdin: "ignore",
            stdout: "ignore",
            stderr: "ignore",
          })
        } catch (err) {
          console.error("agent-link-listen: could not start listener:", err)
        }
      }
    })().catch((err) => {
      if (!controller.signal.aborted) console.error("agent-link-listen:", err)
    })

    return () => controller.abort()
  },
})
