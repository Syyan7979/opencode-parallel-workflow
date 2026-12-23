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

test("Go weekly limit stays on fallback until a confirmed usage check and resumes managed children on Go", async () => {
  const config = path.join(process.env.XDG_CONFIG_HOME, "opencode-parallel-workflow", "model-routing.json")
  const original = await (await import("node:fs/promises")).readFile(config, "utf8")
  const originalFetch = globalThis.fetch
  const originalSetTimeout = globalThis.setTimeout
  const originalClearTimeout = globalThis.clearTimeout
  const originalDateNow = Date.now
  let fakeNow = Date.now()
  const timers = []
  let limited = true
  let dispose
  try {
    await writeFile(config, JSON.stringify({ modelRouting: { enabled: true, preferredModels: [
      { model: "opencode-go/first", variant: "high" }, { model: "backup/second", variant: "high" },
    ] } }))
    globalThis.fetch = async () => ({ ok: true, async json() { return { usage: {
      rolling: { status: "ok" },
      weekly: { status: limited ? "rate-limited" : "ok", resetsAt: "2030-01-07T00:00:00Z" },
      monthly: { status: "ok" },
    } } } })
    globalThis.setTimeout = (fn, ms, ...args) => {
      if (ms >= 30000) { const timer = { fn, unref() {} }; timers.push(timer); return timer }
      return originalSetTimeout(fn, ms, ...args)
    }
    globalThis.clearTimeout = (timer) => {
      if (timer && typeof timer === "object" && "fn" in timer) return
      originalClearTimeout(timer)
    }
    Date.now = () => fakeNow
    const f = fixture()
    let current = { providerID: "backup", id: "second", variant: "high" }
    f.ctx.model.list = async () => [
      { providerID: "opencode-go", id: "first", variants: ["high"] },
      { providerID: "backup", id: "second", variants: ["high"] },
    ]
    f.ctx.integration = { connection: {
      async active() { return { type: "credential", id: "dummy" } },
      async resolve() { return { type: "oauth", access: "dummy", metadata: { orgID: "dummy" } } },
    } }
    f.ctx.session.get = async () => ({ data: { parentID: "parent", agent: "general", model: current } })
    f.ctx.session.wait = async () => {}
    f.ctx.session.switchModel = async ({ model }) => { current = model; f.updates.push(model) }
    dispose = await plugin.setup(f.ctx)
    await tick(); await tick()
    function routed() {
      let model
      f.handlers.transform({ update(id, fn) { if (id === "general") { const draft = {}; fn(draft); model = draft.model } } })
      return model
    }
    assert.equal(routed().providerID, "backup")
    assert.throws(() => f.handlers.context({ agent: "general", model: { providerID: "opencode-go", id: "first" } }), /limited or unverified/)
    assert.ok(timers.length > 0)
    limited = false
    fakeNow += 31000
    timers.at(-1).fn()
    await tick(); await tick()
    assert.equal(routed().providerID, "opencode-go")
    assert.doesNotThrow(() => f.handlers.context({ agent: "general", model: { providerID: "opencode-go", id: "first" } }))
    await f.handlers["execute.before"]({ agent: "orchestrator", tool: "subagent", sessionID: "parent", input: { sessionID: "child", model: "backup/second#high" } })
    assert.equal(current.providerID, "backup")
    current = { providerID: "custom", id: "override", variant: "high" }
    await f.handlers["execute.before"]({ agent: "orchestrator", tool: "subagent", sessionID: "parent", input: { sessionID: "child" } })
    assert.equal(current.providerID, "custom")
    current = { providerID: "backup", id: "second", variant: "high" }
    await f.handlers["execute.before"]({ agent: "orchestrator", tool: "subagent", sessionID: "parent", input: { sessionID: "child" } })
    assert.deepEqual(current, { providerID: "opencode-go", id: "first", variant: "high" })
    const error = { type: "provider.go-limit", message: "OpenCode Go weekly usage limit reached" }
    f.handlers.retry({ sessionID: "child", agent: "general", model: current, error })
    f.emit({ type: "session.execution.failed", data: { sessionID: "child", error } })
    await tick(); await tick()
    assert.equal(routed().providerID, "backup")
    assert.throws(() => f.handlers.context({ agent: "general", model: { providerID: "opencode-go", id: "first" } }), /limited or unverified/)
    await f.handlers["execute.before"]({ agent: "orchestrator", tool: "subagent", sessionID: "parent", input: { sessionID: "child" } })
    assert.equal(current.providerID, "backup")
  } finally {
    dispose?.()
    globalThis.fetch = originalFetch
    globalThis.setTimeout = originalSetTimeout
    globalThis.clearTimeout = originalClearTimeout
    Date.now = originalDateNow
    await writeFile(config, original)
  }
})

test("a confirmed Go limit is shared across locations for the same connection, not another account", async () => {
  const config = path.join(process.env.XDG_CONFIG_HOME, "opencode-parallel-workflow", "model-routing.json")
  const original = await (await import("node:fs/promises")).readFile(config, "utf8")
  const originalFetch = globalThis.fetch
  const disposers = []
  try {
    await writeFile(config, JSON.stringify({ modelRouting: { enabled: true, preferredModels: [
      { model: "opencode-go/first", variant: "high" }, { model: "backup/second", variant: "high" },
    ] } }))
    globalThis.fetch = async () => ({ ok: true, async json() { return { usage: {
      rolling: { status: "ok" }, weekly: { status: "ok" }, monthly: { status: "ok" },
    } } } })
    function location(account) {
      const f = fixture()
      f.ctx.model.list = async () => [
        { providerID: "opencode-go", id: "first", variants: ["high"] },
        { providerID: "backup", id: "second", variants: ["high"] },
      ]
      f.ctx.integration = { connection: {
        async active() { return { type: "credential", id: account } },
        async resolve() { return { type: "oauth", access: "dummy", metadata: { orgID: "workspace" } } },
      } }
      return f
    }
    const first = location("same"), second = location("same"), other = location("different")
    for (const f of [first, second, other]) disposers.push(await plugin.setup(f.ctx))
    await tick(); await tick()
    function routed(f) {
      let model
      f.handlers.transform({ update(id, fn) { if (id === "general") { const draft = {}; fn(draft); model = draft.model } } })
      return model.providerID
    }
    assert.deepEqual([routed(first), routed(second), routed(other)], ["opencode-go", "opencode-go", "opencode-go"])
    const error = { type: "provider.go-limit", message: "OpenCode Go weekly usage limit reached" }
    first.handlers.retry({ sessionID: "shared-child", agent: "general", model: { providerID: "opencode-go", id: "first", variant: "high" }, error })
    const event = { type: "session.execution.failed", data: { sessionID: "shared-child", error } }
    for (const f of [first, second, other]) f.emit(event)
    await tick(); await tick()
    assert.deepEqual([routed(first), routed(second), routed(other)], ["backup", "backup", "opencode-go"])
  } finally {
    for (const dispose of disposers) dispose?.()
    globalThis.fetch = originalFetch
    await writeFile(config, original)
  }
})

test("an in-flight stale available response cannot override a newer Go-limit failure", async () => {
  const config = path.join(process.env.XDG_CONFIG_HOME, "opencode-parallel-workflow", "model-routing.json")
  const original = await (await import("node:fs/promises")).readFile(config, "utf8")
  const originalFetch = globalThis.fetch
  let finishFetch
  let dispose
  try {
    await writeFile(config, JSON.stringify({ modelRouting: { enabled: true, preferredModels: [
      { model: "opencode-go/first", variant: "high" }, { model: "backup/second", variant: "high" },
    ] } }))
    globalThis.fetch = () => new Promise(resolve => { finishFetch = resolve })
    const f = fixture()
    f.ctx.model.list = async () => [
      { providerID: "opencode-go", id: "first", variants: ["high"] },
      { providerID: "backup", id: "second", variants: ["high"] },
    ]
    f.ctx.integration = { connection: {
      async active() { return { type: "credential", id: "stale-test" } },
      async resolve() { return { type: "oauth", access: "dummy", metadata: { orgID: "stale-test" } } },
    } }
    dispose = await plugin.setup(f.ctx)
    await tick()
    assert.equal(typeof finishFetch, "function")
    const error = { type: "provider.go-limit", message: "OpenCode Go weekly usage limit reached" }
    f.handlers.retry({ sessionID: "stale-child", agent: "general", model: { providerID: "opencode-go", id: "first", variant: "high" }, error })
    f.emit({ type: "session.execution.failed", data: { sessionID: "stale-child", error } })
    await tick()
    finishFetch({ ok: true, async json() { return { usage: {
      rolling: { status: "ok" }, weekly: { status: "ok" }, monthly: { status: "ok" },
    } } } })
    await tick(); await tick()
    let selected
    f.handlers.transform({ update(id, fn) { if (id === "general") { const draft = {}; fn(draft); selected = draft.model } } })
    assert.equal(selected.providerID, "backup")
  } finally {
    dispose?.()
    globalThis.fetch = originalFetch
    await writeFile(config, original)
  }
})

test("unknown Go usage selects the fallback and refuses inherited Go dispatch", async () => {
  const config = path.join(process.env.XDG_CONFIG_HOME, "opencode-parallel-workflow", "model-routing.json")
  const original = await (await import("node:fs/promises")).readFile(config, "utf8")
  const originalFetch = globalThis.fetch
  let dispose
  try {
    await writeFile(config, JSON.stringify({ modelRouting: { enabled: true, preferredModels: [
      { model: "opencode-go/first", variant: "high" }, { model: "backup/second", variant: "high" },
    ] } }))
    globalThis.fetch = async () => { throw Error("offline") }
    const f = fixture()
    f.ctx.model.list = async () => [
      { providerID: "opencode-go", id: "first", variants: ["high"] },
      { providerID: "backup", id: "second", variants: ["high"] },
    ]
    f.ctx.integration = { connection: {
      async active() { return { type: "credential", id: "offline-test" } },
      async resolve() { return { type: "oauth", access: "dummy", metadata: { orgID: "offline-test" } } },
    } }
    dispose = await plugin.setup(f.ctx)
    await tick(); await tick()
    let selected
    f.handlers.transform({ update(id, fn) { if (id === "general") { const draft = {}; fn(draft); selected = draft.model } } })
    assert.equal(selected.providerID, "backup")
    assert.throws(() => f.handlers.context({ agent: "general", model: { providerID: "opencode-go", id: "first" } }), /limited or unverified/)
    assert.doesNotThrow(() => f.handlers.context({ agent: "orchestrator", model: { providerID: "opencode-go", id: "first" } }))
  } finally {
    dispose?.()
    globalThis.fetch = originalFetch
    await writeFile(config, original)
  }
})
