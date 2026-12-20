import { test } from "node:test"
import assert from "node:assert/strict"
import { mkdtemp, mkdir, writeFile } from "node:fs/promises"
import os from "node:os"
import path from "node:path"

const root = await mkdtemp(path.join(process.env.TMPDIR || os.tmpdir(), "quota-plugin-"))
process.env.XDG_CONFIG_HOME = path.join(root, "config")
process.env.XDG_DATA_HOME = path.join(root, "data")
await mkdir(path.join(process.env.XDG_CONFIG_HOME, "opencode-parallel-workflow"), { recursive: true })
await writeFile(path.join(process.env.XDG_CONFIG_HOME, "opencode-parallel-workflow", "model-routing.json"), JSON.stringify({
  modelRouting: { enabled: true, preferredModels: [
    { model: "primary/first", variant: "high" }, { model: "backup/second", variant: "high" },
  ] },
}))
const plugin = (await import("../files/plugins/parallel-model-routing.js")).default
const tick = () => new Promise(resolve => setImmediate(resolve))

function fixture({ fallbackEnabled = true } = {}) {
  const handlers = {}, events = [], waiters = [], updates = []
  let selected = { providerID: "primary", id: "first", variant: "high" }
  let reloads = 0
  const stream = {
    [Symbol.asyncIterator]() { return this },
    next() {
      if (events.length) return Promise.resolve({ value: events.shift(), done: false })
      return new Promise(resolve => waiters.push(resolve))
    },
  }
  function emit(event) {
    const waiter = waiters.shift()
    if (waiter) waiter({ value: event, done: false })
    else events.push(event)
  }
  const ctx = {
    agent: {
      async transform(fn) { handlers.transform = fn },
      async reload() { reloads++ },
    },
    model: { async list() { return [
      { providerID: "primary", id: "first", variants: ["high"] },
      { providerID: "backup", id: "second", variants: ["high"], enabled: fallbackEnabled },
    ] } },
    event: { subscribe() { return stream } },
    session: {
      async hook(name, fn) { handlers[name] = fn },
      async get() { return { data: { parentID: "parent", agent: "general", model: selected } } },
      async switchModel({ model }) { selected = model; updates.push(model) },
    },
    tool: { async hook(name, fn) { handlers[name] = fn } },
  }
  return { ctx, handlers, emit, updates, get reloads() { return reloads } }
}

test("terminal quota failure reroutes and switches only the matching parent's child", async () => {
  const f = fixture()
  await plugin.setup(f.ctx)
  const error = { type: "provider.quota", message: "insufficient credits", status: 402 }
  f.handlers.retry({ sessionID: "child", agent: "general", model: { providerID: "primary", id: "first", variant: "high" }, error })
  f.emit({ type: "session.execution.failed", data: { sessionID: "child", error } })
  await tick()
  await assert.rejects(f.handlers["execute.before"]({ agent: "orchestrator", tool: "subagent", sessionID: "other-parent", input: { sessionID: "child" } }), /ownership/)
  assert.equal(f.updates.length, 0)
  await f.handlers["execute.before"]({ agent: "orchestrator", tool: "subagent", sessionID: "parent", input: { sessionID: "child" } })
  assert.deepEqual(f.updates, [{ providerID: "backup", id: "second", variant: "high" }])
  await assert.rejects(f.handlers["execute.before"]({ agent: "orchestrator", tool: "subagent", sessionID: "parent", input: { sessionID: "child" } }), /already requested/)
  await tick()
  const drafts = []
  f.handlers.transform({ update(id, fn) { const draft = {}; fn(draft); drafts.push(draft) } })
  assert.equal(drafts.length, 5)
  assert.ok(drafts.every(d => d.model.providerID === "backup"))
})

test("ordinary rate limit and orchestrator errors do not install recovery state", async () => {
  const f = fixture()
  await plugin.setup(f.ctx)
  for (const event of [
    { agent: "general", error: { type: "provider.quota", message: "rate limit exceeded", status: 429 } },
    { agent: "orchestrator", error: { type: "provider.quota", message: "insufficient credits", status: 402 } },
  ]) f.handlers.retry({ sessionID: "child", model: { providerID: "primary", id: "first" }, ...event })
  await f.handlers["execute.before"]({ agent: "orchestrator", tool: "subagent", sessionID: "parent", input: { sessionID: "child" } })
  assert.equal(f.updates.length, 0)
})

test("an unavailable fallback refuses recovery rather than retrying the exhausted model", async () => {
  const f = fixture({ fallbackEnabled: false })
  await plugin.setup(f.ctx)
  const error = { type: "provider.quota", message: "insufficient credits", status: 402 }
  f.handlers.retry({ sessionID: "child", agent: "general", model: { providerID: "primary", id: "first", variant: "high" }, error })
  f.emit({ type: "session.execution.failed", data: { sessionID: "child", error } })
  await tick()
  await assert.rejects(f.handlers["execute.before"]({ agent: "orchestrator", tool: "subagent", sessionID: "parent", input: { sessionID: "child" } }), /no eligible alternate/)
  assert.equal(f.updates.length, 0)
})

test("an interrupted run does not trigger credit recovery", async () => {
  const f = fixture()
  await plugin.setup(f.ctx)
  const error = { type: "provider.quota", message: "insufficient credits", status: 402 }
  f.handlers.retry({ sessionID: "child", agent: "general", model: { providerID: "primary", id: "first" }, error })
  const followup = f.handlers["execute.before"]({ agent: "orchestrator", tool: "subagent", sessionID: "parent", input: { sessionID: "child" } })
  f.emit({ type: "session.execution.interrupted", data: { sessionID: "child" } })
  await assert.rejects(followup, /not confirmed/)
  assert.equal(f.updates.length, 0)
})
