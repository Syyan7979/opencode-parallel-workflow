import { test } from "node:test"
import assert from "node:assert/strict"
import { isCreditExhaustion, nextCandidate } from "../files/lib/quota-failure.mjs"

test("recognizes explicit provider credit exhaustion only", () => {
  for (const message of ["insufficient credits", "insufficient_quota", "balance exhausted"]) {
    assert.equal(isCreditExhaustion({ type: "provider.quota", message }), true)
  }
  assert.equal(isCreditExhaustion({ type: "provider.go-limit", message: "OpenCode Go weekly usage limit reached", status: 429 }), true)
  for (const error of [
    { type: "provider.quota", message: "rate limit exceeded", status: 429 },
    { type: "provider.quota", message: "context length exceeded" },
    { type: "provider.invalid-request", message: "insufficient credits" },
    { type: "provider.quota", message: "quota exceeded" },
    null,
  ]) assert.equal(isCreditExhaustion(error), false)
})

test("selects only later eligible candidates from another provider", () => {
  const preferences = [
    { providerID: "go", modelID: "primary", variant: "high" },
    { providerID: "go", modelID: "other", variant: "high" },
    { providerID: "openai", modelID: "backup", variant: "high" },
  ]
  const models = [
    { providerID: "go", id: "other", variants: ["high"] },
    { providerID: "openai", id: "backup", variants: [{ id: "high" }] },
  ]
  assert.deepEqual(nextCandidate(preferences, models, { providerID: "go", id: "primary" }),
    { providerID: "openai", id: "backup", variant: "high" })
  assert.equal(nextCandidate(preferences, [{ ...models[1], enabled: false }], { providerID: "go", id: "primary" }), null)
  assert.equal(nextCandidate(preferences, [{ ...models[1], variants: [] }], { providerID: "go", id: "primary" }), null)
  assert.equal(nextCandidate(preferences, models, { providerID: "unknown", id: "primary" }), null)
})
