import { test } from "node:test"
import assert from "node:assert/strict"
import { classifyGoUsage, getGoUsage, matchingGoFailure, noteGoFailure } from "../files/lib/go-usage.mjs"

const ok = () => ({ usage: {
  rolling: { status: "ok", resetsAt: "2026-12-20T18:00:00.000Z" },
  weekly: { status: "ok", resetsAt: "2026-12-21T00:00:00.000Z" },
  monthly: { status: "ok", resetsAt: "2027-01-01T00:00:00.000Z" },
} })
const ctx = (credential) => ({ integration: { connection: {
  async active(id) { assert.equal(id, "opencode"); return { type: "credential", id: "dummy" } },
  async resolve() { return credential },
} } })

test("all Go meters must be known and not limited before Go is available", () => {
  assert.deepEqual(classifyGoUsage(ok()), { state: "available" })
  const payload = ok()
  payload.usage.weekly.status = "rate-limited"
  payload.usage.monthly.status = "rate-limited"
  assert.deepEqual(classifyGoUsage(payload), { state: "limited", resetAt: Date.parse("2027-01-01T00:00:00.000Z") })
  payload.usage.monthly.resetsAt = "invalid"
  assert.deepEqual(classifyGoUsage(payload), { state: "unknown" })
  assert.deepEqual(classifyGoUsage({ usage: { weekly: payload.usage.weekly } }), { state: "unknown" })
  assert.deepEqual(classifyGoUsage(null), { state: "unknown" })
})

test("usage lookup uses only the active OpenCode credential and fixed HTTPS endpoint", async () => {
  const credential = { type: "oauth", access: "dummy-token", metadata: { orgID: "dummy-org" } }
  let calls = 0
  const status = await getGoUsage(ctx(credential), async (url, init) => {
    calls++
    assert.equal(url, "https://opencode.ai/zen/go/v1/usage")
    assert.equal(init.headers.authorization, "Bearer dummy-token")
    assert.equal(init.headers["x-opencode-org-id"], "dummy-org")
    assert.equal(init.redirect, "error")
    return { ok: true, async json() { return ok() } }
  })
  assert.deepEqual(status, { state: "available", scope: "credential:dummy:dummy-org" })
  assert.equal(calls, 1)
})

test("missing credentials, custom servers, errors and bad responses fail closed", async () => {
  let calls = 0
  const request = async () => { calls++; return { ok: true, async json() { return ok() } } }
  for (const credential of [
    null,
    { type: "external" },
    { type: "key", key: "dummy", metadata: {} },
    { type: "key", key: "dummy", metadata: { orgID: "dummy", server: "https://not-opencode.example" } },
    { type: "key", key: "dummy", metadata: { orgID: "dummy", server: "http://opencode.ai" } },
  ]) assert.deepEqual(await getGoUsage(ctx(credential), request), { state: "unknown" })
  assert.equal(calls, 0)
  const good = ctx({ type: "key", key: "dummy", metadata: { orgID: "dummy" } })
  assert.deepEqual(await getGoUsage(good, async () => ({ ok: false })), { state: "unknown", scope: "credential:dummy:dummy" })
  assert.deepEqual(await getGoUsage(good, async () => { throw new Error("network") }), { state: "unknown", scope: "credential:dummy:dummy" })
  assert.deepEqual(await getGoUsage(good, async () => ({ ok: true, async json() { return {} } })), { state: "unknown", scope: "credential:dummy:dummy" })
})

test("a shared Go failure is scoped to the same connection and expires", () => {
  const original = Date.now
  let now = original()
  Date.now = () => now
  try {
    noteGoFailure("session-test", "connection-one")
    assert.equal(matchingGoFailure("session-test", "connection-one"), true)
    assert.equal(matchingGoFailure("session-test", "connection-two"), false)
    now += 5 * 60 * 1000
    assert.equal(matchingGoFailure("session-test", "connection-one"), false)
  } finally {
    Date.now = original
  }
})
