// Applies the opencode-parallel-workflow routing preferences to every opencode
// server — including the shared background `serve --service` server — so ALL
// sessions (plain `opencode` runs included) get the preferred subagent model
// by default, without a launch overlay and without static config pins.
//
// Single source of truth: ${XDG_CONFIG_HOME:-$HOME/.config}/opencode-parallel-workflow/
// model-routing.json (same file and format the v1.4.0 launcher overlay uses:
// modelRouting.enabled, strategy first-available, preferredModels entries
// {model: "providerID/modelID", variant}, fallback inherit).
//
// Resolution mirrors the built-in first-available logic: the first
// preferredModels entry that is present and enabled in ctx.model.list() with
// its variant supported wins; if none qualifies, nothing is pinned and the
// affected agents keep native inheritance. A missing config file or
// modelRouting.enabled !== true makes the plugin a pure no-op (one log line,
// no transform registration, no reload).
//
// The resolved model is applied with ctx.agent.transform to exactly the five
// designated subagents — explore, general, implementer, reviewer, scribe —
// never the orchestrator or any other agent — and ctx.agent.reload() makes it
// effective. opencode re-loads every plugin on `opencode reload`, so each
// reload re-runs this setup with a fresh config read and a fresh model list;
// in addition, model/provider update events re-resolve here and reload the
// agent registry only when the resolution actually changed, so the chain
// re-resolves dynamically: deepseek-v4.1-flash unavailable -> next preference
// (gpt-6-luna-fast) automatically; every preference gone -> inherit.
//
// The agent transform executor is synchronous (all built-in opencode plugins
// use synchronous transform callbacks), so each transform application reads
// the resolution state refreshed by the latest reroute pass (plugin load,
// reload, or model/provider event) instead of a value captured once.
//
// One concise line per load and per actual change is written to the server's
// stderr, which the service manager captures, so it is verifiable in
// ~/.local/share/opencode/log/opencode.log.
import fs from "node:fs"
import os from "node:os"
import path from "node:path"

const CONFIG_PATH = path.join(
  process.env.XDG_CONFIG_HOME || path.join(process.env.HOME || os.homedir(), ".config"),
  "opencode-parallel-workflow",
  "model-routing.json",
)
const SUBAGENTS = ["explore", "general", "implementer", "reviewer", "scribe"]
const PREFIX = "parallel-model-routing"
const REROUTE_DEBOUNCE_MS = 2000

function logPath() {
  const dataHome = process.env.XDG_DATA_HOME || path.join(os.homedir(), ".local", "share")
  return path.join(dataHome, "opencode", "log", "opencode.log")
}

function log(line) {
  // The v2.6.4 plugin ctx has no log surface, and the background
  // `serve --service` daemon's stderr is not captured into the log file, so
  // emit on both channels: stderr (visible for foreground/standalone
  // servers) and one small atomic append in the server's own structured-log
  // format, which lands in ~/.local/share/opencode/log/opencode.log.
  console.error(`${PREFIX}: ${line}`)
  try {
    const safe = line.replaceAll('"', "'")
    fs.appendFileSync(
      logPath(),
      `timestamp=${new Date().toISOString()} level=INFO msg="${PREFIX}" message="${safe}" role=server\n`,
      "utf8",
    )
  } catch {
    // Log capture is best-effort; routing still works without it.
  }
}

function readPreferences() {
  let raw
  try {
    raw = fs.readFileSync(CONFIG_PATH, "utf8")
  } catch {
    return { ok: false, reason: `no routing config at ${CONFIG_PATH}; inherit` }
  }
  let parsed
  try {
    parsed = JSON.parse(raw)
  } catch (error) {
    return { ok: false, reason: `invalid routing config JSON (${error.message}); inherit` }
  }
  const routing = parsed?.modelRouting
  if (!routing || typeof routing !== "object") {
    return { ok: false, reason: "routing config has no modelRouting object; inherit" }
  }
  if (routing.enabled !== true) {
    return { ok: false, reason: "modelRouting.enabled is not true; inherit" }
  }
  const preferred = Array.isArray(routing.preferredModels) ? routing.preferredModels : []
  const entries = []
  for (const [index, entry] of preferred.entries()) {
    const model = typeof entry?.model === "string" ? entry.model : ""
    const separator = model.indexOf("/")
    if (separator < 1 || separator === model.length - 1) {
      log(`ignoring malformed preferredModels[${index}] ${JSON.stringify(model)}`)
      continue
    }
    entries.push({
      providerID: model.slice(0, separator),
      modelID: model.slice(separator + 1),
      variant:
        typeof entry?.variant === "string" && entry.variant.length > 0
          ? entry.variant
          : undefined,
    })
  }
  return { ok: true, entries }
}

function unwrapDataEnvelope(response) {
  let value = response
  // SDK calls may be wrapped once by the client and once by the V2 endpoint;
  // bound the unwrapping so arbitrary payloads are never recursively
  // traversed (same pattern as plugins/worker-dispatch.js).
  for (let depth = 0; depth < 2; depth++) {
    if (!value || typeof value !== "object" || Array.isArray(value) || !("data" in value)) break
    value = value.data
  }
  return value
}

function variantIDs(model) {
  const raw = Array.isArray(model?.variants) ? model.variants : []
  const ids = []
  for (const variant of raw) {
    if (typeof variant === "string") ids.push(variant)
    else if (variant && typeof variant.id === "string") ids.push(variant.id)
  }
  return ids
}

async function resolveModel(ctx, preferences) {
  if (!preferences.entries.length) {
    return { model: null, reason: "no preferred models configured; inherit" }
  }
  const response = await ctx.model.list()
  const models = unwrapDataEnvelope(response)
  if (!Array.isArray(models)) throw new Error("ctx.model.list returned an invalid model list")
  for (const preference of preferences.entries) {
    const entry = models.find(
      (model) =>
        model?.providerID === preference.providerID && model?.id === preference.modelID,
    )
    if (!entry) continue
    if (entry.enabled === false) continue
    if (preference.variant !== undefined && !variantIDs(entry).includes(preference.variant)) {
      continue
    }
    return {
      model: {
        id: preference.modelID,
        providerID: preference.providerID,
        ...(preference.variant !== undefined ? { variant: preference.variant } : {}),
      },
      reason: "",
    }
  }
  return {
    model: null,
    reason: "no preferred model present/enabled with a supported variant; inherit",
  }
}

function refOf(model) {
  if (!model) return "inherit"
  return `${model.providerID}/${model.id}${model.variant ? `#${model.variant}` : ""}`
}

export default {
  id: "parallel-model-routing",
  async setup(ctx) {
    if (typeof ctx.agent?.transform !== "function" || typeof ctx.model?.list !== "function") {
      log("ctx.agent.transform or ctx.model.list is unavailable; routing inactive (inherit)")
      return
    }

    const state = { preferences: { ok: false, reason: "not resolved" }, model: null }
    let reloading = false

    // One resolution pass: fresh config file read plus fresh model list.
    async function reroute(trigger, announce) {
      state.preferences = readPreferences()
      if (!state.preferences.ok) {
        const changed = refOf(state.model) !== "inherit"
        state.model = null
        if (announce || changed) log(`${state.preferences.reason} (${trigger})`)
        return
      }
      try {
        const resolved = await resolveModel(ctx, state.preferences)
        const changed = refOf(state.model) !== refOf(resolved.model)
        state.model = resolved.model
        if (announce || changed) {
          log(
            resolved.model
              ? `selected ${refOf(resolved.model)} for ${SUBAGENTS.join(", ")} (${trigger})`
              : `${resolved.reason} (${trigger})`,
          )
        }
      } catch (error) {
        const changed = refOf(state.model) !== "inherit"
        state.model = null
        if (announce || changed) {
          log(`model resolution failed (${error.message}); inherit (${trigger})`)
        }
      }
    }

    async function rerouteAndReload(trigger) {
      const before = refOf(state.model)
      await reroute(trigger, false)
      const after = refOf(state.model)
      if (before === after) return
      if (typeof ctx.agent?.reload !== "function" || reloading) return
      reloading = true
      try {
        await ctx.agent.reload()
        log(`agents reloaded after ${before} -> ${after}`)
      } catch (error) {
        log(`agent reload failed (${error.message})`)
      } finally {
        reloading = false
      }
    }

    await reroute("plugin load", true)
    if (!state.preferences.ok) {
      // Missing or disabled routing config: pure inherit, zero side effects.
      return
    }

    ctx.agent.transform((editor) => {
      const model = state.model
      for (const agentId of SUBAGENTS) {
        try {
          editor.update(agentId, (agent) => {
            if (model) agent.model = { ...model }
            else delete agent.model
          })
        } catch {
          // An agent id that does not exist in this registry is left alone;
          // the other designated subagents still get the resolved model.
        }
      }
    })

    try {
      await ctx.agent.reload()
    } catch (error) {
      log(`initial agent reload failed (${error.message}); transform stays registered`)
    }

    // Keep the chain dynamic between reloads: re-resolve when the model or
    // provider landscape changes, and reload agents only when the resolved
    // model actually changed. Bursts are debounced into one pass.
    try {
      const stream = ctx.event?.subscribe?.({ types: ["model.updated", "provider.updated"] })
      if (stream?.[Symbol.asyncIterator]) {
        let rerouteQueued = false
        ;(async () => {
          try {
            for await (const _event of stream) {
              if (rerouteQueued) continue
              rerouteQueued = true
              setTimeout(() => {
                rerouteQueued = false
                rerouteAndReload("model/provider update").catch(() => {})
              }, REROUTE_DEBOUNCE_MS)
            }
          } catch {
            // Event stream ended or failed; reload-driven re-resolution still
            // applies, and the last resolution stays in force.
          }
        })()
      }
    } catch {
      // Event subscription unavailable; reload-driven re-resolution still applies.
    }
  },
}
