/**
 * The listener autostart plugin, exercised without a live OpenCode server:
 * a mocked @opencode/plugin, a fake event stream, and a recording Bun.spawn.
 *
 *   bun test tests/test_plugin.ts
 */
import { expect, mock, test } from "bun:test"

type Spawned = string[]

const spawned: Spawned[] = []
let failSpawn = false

mock.module("@opencode/plugin", () => ({
  Plugin: { define: (definition: unknown) => definition },
}))

;(globalThis as unknown as { Bun: { spawn: unknown } }).Bun.spawn = (argv: Spawned) => {
  if (failSpawn) throw new Error("spawn refused")
  spawned.push(argv)
  return { exited: Promise.resolve(0) }
}

const plugin = (await import("../integrations/opencode/index.ts")).default as {
  setup: (ctx: unknown) => Promise<(() => void) | undefined>
}

function fakeCtx(options: Record<string, unknown>, events: unknown[]) {
  async function* stream() {
    for (const event of events) yield event
    await new Promise(() => {}) // a live subscription never ends
  }
  return {
    options,
    location: { directory: "/tmp/agent-link/proj" },
    event: { subscribe: () => stream() },
  }
}

test("starts one listener for a root session and skips child sessions", async () => {
  spawned.length = 0
  const stop = await plugin.setup(
    fakeCtx(
      { identity: "test-opencode", command: "/opt/bin/agent-link" },
      [
        { type: "session.created", properties: { info: { id: "ses_root" } } },
        { type: "session.created", properties: { info: { id: "ses_child", parentID: "ses_root" } } },
      ],
    ),
  )
  await Bun.sleep(20)
  expect(spawned).toEqual([
    ["/opt/bin/agent-link", "listen", "--as", "test-opencode", "--session", "ses_root",
     "--cli", "opencode", "--cwd", "/tmp/agent-link/proj", "--daemon"],
  ])
  stop?.()
})

test("does nothing without an identity", async () => {
  spawned.length = 0
  const stop = await plugin.setup(
    fakeCtx({}, [{ type: "session.created", properties: { info: { id: "ses_other" } } }]),
  )
  await Bun.sleep(20)
  expect(spawned).toEqual([])
  stop?.()
})

test("a refused spawn does not stop later sessions", async () => {
  spawned.length = 0
  failSpawn = true
  const stop = await plugin.setup(
    fakeCtx({ identity: "test-opencode" }, [
      { type: "session.created", properties: { info: { id: "ses_first" } } },
      { type: "session.created", properties: { info: { id: "ses_second" } } },
    ]),
  )
  await Bun.sleep(20)
  expect(spawned).toEqual([])
  failSpawn = false
  stop?.()
})
