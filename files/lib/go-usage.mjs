// The OpenCode server plugin context in 2.6.4 does not expose usage.limits.
// Read Go usage with the location's active OpenCode connection instead.
// Never log or persist the resolved credential, response body, or workspace ID.
const USAGE_URL = "https://opencode.ai/zen/go/v1/usage"
const WINDOWS = ["rolling", "weekly", "monthly"]
const CACHE = Symbol.for("opencode.parallel-workflow.go-usage-cache")
const sharedCache = (globalThis[CACHE] ??= new Map())
const FAILURES = Symbol.for("opencode.parallel-workflow.go-failures")
const sharedFailures = (globalThis[FAILURES] ??= new Map())

export function noteGoFailure(sessionID, scope) {
  if (typeof sessionID !== "string" || typeof scope !== "string") return
  sharedFailures.set(sessionID, { scope, at: Date.now() })
  if (sharedFailures.size > 2000) sharedFailures.delete(sharedFailures.keys().next().value)
}

export function matchingGoFailure(sessionID, scope) {
  const value = sharedFailures.get(sessionID)
  return !!value && typeof scope === "string" && value.scope === scope && Date.now() - value.at < 5 * 60 * 1000
}

export function invalidateGoUsage(scope) {
  if (typeof scope === "string") sharedCache.delete(scope)
}

export function classifyGoUsage(payload) {
  const usage = payload?.usage
  if (!usage || typeof usage !== "object") return { state: "unknown" }
  let resetAt = 0
  let limited = false
  for (const name of WINDOWS) {
    const meter = usage[name]
    if (!meter || !["ok", "rate-limited"].includes(meter.status)) return { state: "unknown" }
    if (meter.status === "rate-limited") {
      limited = true
      const reset = Date.parse(meter.resetsAt)
      if (!Number.isFinite(reset)) return { state: "unknown" }
      resetAt = Math.max(resetAt, reset)
    }
  }
  return limited ? { state: "limited", resetAt } : { state: "available" }
}

export async function getGoUsage(ctx, request = fetch) {
  try {
    const connection = await ctx.integration?.connection?.active("opencode")
    if (!connection) return { state: "unknown" }
    if ((connection.type === "credential" && (typeof connection.id !== "string" || !connection.id)) ||
        (connection.type === "env" && (typeof connection.name !== "string" || !connection.name)) ||
        !["credential", "env"].includes(connection.type)) return { state: "unknown" }
    const credential = await ctx.integration.connection.resolve(connection)
    if (!credential || !["oauth", "key"].includes(credential.type)) return { state: "unknown" }
    const token = credential.type === "oauth" ? credential.access : credential.key
    const orgID = credential.metadata?.orgID
    if (typeof token !== "string" || !token || typeof orgID !== "string" || !orgID) return { state: "unknown" }
    // A custom Console endpoint is not supported; never send its credential to
    // opencode.ai. Known public Console addresses are the only permitted ones.
    const server = credential.metadata?.server
    if (server !== undefined) {
      const url = new URL(server)
      if (url.protocol !== "https:" || url.hostname !== "opencode.ai" || url.port) return { state: "unknown" }
    }
    // Locations sharing the same connection coalesce checks; do not retain
    // credentials in the cache, only a promise for the redacted status.
    const key = `${connection.type}:${connection.id ?? connection.name ?? "unknown"}:${orgID}`
    const useCache = request === globalThis.fetch
    const existing = useCache ? sharedCache.get(key) : null
    if (existing && existing.until > Date.now()) return { ...await existing.result, scope: key }
    const result = (async () => {
      try {
        const response = await request(USAGE_URL, {
          headers: { authorization: `Bearer ${token}`, "x-opencode-org-id": orgID },
          redirect: "error",
          signal: AbortSignal.timeout(10000),
        })
        if (!response.ok) return { state: "unknown" }
        return classifyGoUsage(await response.json())
      } catch {
        return { state: "unknown" }
      }
    })()
    if (useCache) {
      sharedCache.set(key, { until: Date.now() + 30000, result })
      if (sharedCache.size > 64) sharedCache.delete(sharedCache.keys().next().value)
    }
    return { ...await result, scope: key }
  } catch {
    return { state: "unknown" }
  }
}
