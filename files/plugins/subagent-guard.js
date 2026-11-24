// Runtime guard for the coordinator-only Orchestrator's native `subagent` launches.
//
// It refuses, as a tool error the model sees, only launches that the pipeline in
// agents/orchestrator.md already forbids:
//   - re-prompting a child that is still running (status polling, "cancel", "wait"), or one
//     that finished after the Orchestrator began writing the current step (its result is
//     about to be delivered and has not been read yet);
//   - an Explore or Implementer launch with no actual task ("No work.", "Wait");
//   - launching General without a helper command, or while another General runs;
//   - launching integration while an Implementer for one of its sources, or its integration fixer, still runs;
//   - applying (`run ... --apply`) while an Explore review is still running;
//   - a second Implementer for a task whose session is running or already reported;
//   - another Explore, from a later response, while an earlier Explore still runs;
//   - an identical launch of a child that is still running.
// Running state is checked live with session.wait (an idle session resolves at once);
// step starts and child completions come from session.step.started and
// session.execution.* events.
// Every internal failure fails open: the guard never blocks work because of its own error.
// This is separate from worker-dispatch.js and does not schedule or dispatch anything.
import fs from "node:fs"
import os from "node:os"
import path from "node:path"

const GUARDED_AGENTS = new Set(["orchestrator"])
// A General prompt must contain an actual helper invocation (helper plus subcommand), not
// just a helper's name: "run the opencode-integrate command after they finish" is a wait.
const HELPER = new RegExp(String.raw`\bopencode-(?:` +
  String.raw`worktree\s+(?:baseline|prepare|native-prepare|native-validate|native-claim|plan-prepare|list)` +
  String.raw`|integrate\s+(?:start|integrate|apply|run|validate|worker-prepare|worker-record|worker-status|worker-recover)` +
  String.raw`|task\s+(?:init|status|list|recover|add|stage|bind|apply-ops|find|set|note|show))\b`)
const INTEGRATE = /\bopencode-integrate\s+run\b/
const APPLY = /\s--apply\b/
const BUSY_PROBE_MS = 250
const JUST_FINISHED_MS = 50
const STATE = Symbol.for("opencode.subagent-guard.state")
const EVENTS = Symbol.for("opencode.subagent-guard.events")
const FINISHED = ["session.execution.succeeded", "session.execution.failed", "session.execution.interrupted"]
const EVENT_TTL_MS = 6 * 60 * 60 * 1000
// No real Explore or Implementer assignment fits in under 12 characters ("x", "No-op").
const MIN_TASK_CHARS = 12
// Prompts that carry no task: short and explicitly empty. Real assignments are much longer.
const EMPTY_TASK = /\b(?:no (?:work|task)\b|nothing to do|avoid this call|do not (?:wait|inspect|do|run)\b[^.]*\banything|stand by|^\s*(?:wait|hold|noop|no-op)\b)/i

const shared = (globalThis[STATE] ??= new Map()) // parent sessionID -> Map(child sessionID -> record)
// stepStarted: assistantMessageID -> time; finished: child sessionID -> time of last completion.
const events = (globalThis[EVENTS] ??= { stepStarted: new Map(), finished: new Map(), consumers: 0 })

export function noteEvent(event) {
  const at = typeof event?.created === "number" ? event.created : Date.now()
  const data = event?.data ?? {}
  if (event?.type === "session.step.started" && typeof data.assistantMessageID === "string") {
    events.stepStarted.set(data.assistantMessageID, at)
  } else if (FINISHED.includes(event?.type) && typeof data.sessionID === "string") {
    events.finished.set(data.sessionID, at)
  } else {
    return
  }
  if (events.stepStarted.size + events.finished.size > 5000) {
    for (const map of [events.stepStarted, events.finished]) {
      for (const [key, time] of map) if (at - time > EVENT_TTL_MS) map.delete(key)
    }
  }
}

function childrenOf(parent) {
  let children = shared.get(parent)
  if (!children) shared.set(parent, (children = new Map()))
  return children
}

const normalize = (text) => String(text ?? "").replace(/\s+/g, " ").trim().toLowerCase()
const short = (record) => `${record.id} (${record.agent}${record.description ? `: ${record.description}` : ""})`

/** The task an Implementer prompt is assigned to: its first task worktree, else its first "task <id>". */
export function taskKey(prompt) {
  const text = String(prompt ?? "")
  // An integration fixer (or conflict resolver) works in one integration worktree; it is keyed by
  // that integration, not by the source tasks its prompt mentions.
  const integration = text.match(/\/integrations\/([A-Za-z0-9][\w.-]*[A-Za-z0-9])/)
  if (integration) return `integration:${integration[1]}`
  const worktree = text.match(/\/tasks\/([A-Za-z0-9][\w.-]*[A-Za-z0-9])/)
  if (worktree) return worktree[1]
  const named = text.match(/\btask(?:\s+id)?\s*[`'"]?([A-Za-z0-9][\w.-]*[A-Za-z0-9])/i)
  return named ? named[1] : undefined
}

/** The integration ID of an `opencode-integrate run PROJECT ID` command. */
export function integrationId(prompt) {
  const match = String(prompt ?? "").match(/\bopencode-integrate\s+run\s+(?:"[^"]+"|'[^']+'|\S+)\s+([A-Za-z0-9][\w.-]*)/)
  return match ? match[1] : undefined
}

/** Task IDs, branches, and worktree paths named by `--source` in an opencode-integrate command. */
export function integrationSources(prompt) {
  const keys = new Set()
  for (const match of String(prompt ?? "").matchAll(/--source[=\s]+(?:"([^"]+)"|'([^']+)'|([^\s`'"]+))/g)) {
    const value = (match[1] ?? match[2] ?? match[3]).replace(/[`,;)]+$/, "").replace(/\/+$/, "")
    keys.add(value)
    const worktree = value.match(/\/tasks\/([\w.-]+)$/)
    const branch = value.match(/^opencode\/task-(.+)$/)
    if (worktree) keys.add(worktree[1])
    else if (branch) keys.add(branch[1])
  }
  return keys
}

async function running(records, isRunning) {
  const flags = await Promise.all(records.map((record) => isRunning(record.id)))
  return records.filter((_, index) => flags[index])
}

/**
 * Decide one subagent launch. `input` is the tool input plus the calling messageID;
 * `records` are the caller's known children; `isRunning(id)` resolves the live state.
 * Returns a refusal message, or null to allow.
 */
export async function decide(input, records, isRunning) {
  const agent = normalize(input.agent)
  const prompt = String(input.prompt ?? "")

  if (input.sessionID) {
    const target = records.find((record) => record.id === input.sessionID)
    if (target && (await isRunning(target.id))) {
      return `session ${short(target)} is still running. Its completion arrives as a <subagent> notification; ` +
        "do not poll, re-prompt, cancel, or ask it to wait. End this response or do other non-overlapping work."
    }
    const stepStarted = events.stepStarted.get(input.messageID)
    const finished = events.finished.get(input.sessionID)
    if (target && stepStarted !== undefined && finished !== undefined && finished > stepStarted) {
      return `session ${short(target)} finished after you began this response, so you have not read its result yet. ` +
        "It arrives as a <subagent> notification; read it before sending this session anything."
    }
    return null // Continuing an idle session (for example with a validation error) is the preferred route.
  }

  const trimmed = prompt.trim()
  if ((agent === "explore" || agent === "implementer") &&
      (trimmed.length < MIN_TASK_CHARS || (trimmed.length < 80 && EMPTY_TASK.test(trimmed)))) {
    return `this ${agent} launch carries no task ("${trimmed.slice(0, 80)}"). Launch a subagent only with a concrete assignment; ` +
      "to wait for running work, end this response."
  }

  const identical = await running(records.filter((record) =>
    record.agent === agent && normalize(record.prompt) === normalize(prompt)), isRunning)
  if (identical.length) {
    return `an identical ${agent} launch is already running as ${short(identical[0])}. Wait for its notification.`
  }

  if (agent === "general") {
    if (!HELPER.test(prompt)) {
      return "General is administrative-only: each call runs one exact helper command " +
        "(opencode-worktree plan-prepare, opencode-integrate run, or opencode-task) and relays its output. " +
        "Put the exact command in the prompt. Do not launch General to wait, hold, plan, or check status."
    }
    const busy = await running(records.filter((record) => record.agent === "general"), isRunning)
    if (busy.length) {
      return `General session ${short(busy[0])} is still running. Administrative calls run one at a time; ` +
        "wait for its notification, then continue from its result (re-running the same plan is not needed)."
    }
    if (INTEGRATE.test(prompt)) {
      const sources = integrationSources(prompt)
      const pending = await running(records.filter((record) => record.agent === "implementer" &&
        (sources.has(record.task) || [...sources].some((source) => source.includes("/") && record.prompt.includes(source)))),
      isRunning)
      if (pending.length) {
        return `integration source ${pending.map((record) => record.task ?? record.id).join(", ")} is still being implemented by ` +
          `${pending.map(short).join(", ")}. Launch integration only in the response to the last source's completion notification.`
      }
      const id = integrationId(prompt)
      const fixing = id ? await running(records.filter((record) => record.agent === "implementer" &&
        typeof record.task === "string" && (record.task === `integration:${id}` || record.task.startsWith(`integration:${id}-r`))),
      isRunning) : []
      if (fixing.length) {
        return `integration ${id} is still being fixed by ${fixing.map(short).join(", ")}. Rerun it only in the response to ` +
          "that fixer's completion notification."
      }
      if (APPLY.test(prompt)) {
        // A verification run and its --apply in one call apply before the concurrent review reports.
        const runs = [...prompt.matchAll(/opencode-integrate\s+run\b[^\n`]*/g)].map((match) => match[0])
        if (runs.some((command) => !APPLY.test(command)) && runs.some((command) => APPLY.test(command))) {
          return "this General call verifies and then applies in one go, so it applies before the review reports. " +
            "Run the verification alone now; send --apply (optionally followed by plan-prepare --next) only in the " +
            "response to the clean review's notification."
        }
        const reviewing = await running(records.filter((record) => record.agent === "explore"), isRunning)
        if (reviewing.length) {
          return `Explore ${reviewing.map(short).join(", ")} is still reviewing. Apply only in the response to a clean review's ` +
            "notification: run the same command without --apply now if the combined suite has not run yet, or wait."
        }
      }
    }
  }

  if (agent === "implementer") {
    const task = taskKey(prompt)
    const same = task ? records.filter((record) => record.agent === "implementer" && record.task === task) : []
    const busy = await running(same, isRunning)
    if (busy.length) {
      return `task ${task} already has a running Implementer, ${short(busy[0])}. One authoritative session per task: ` +
        "wait for its notification; never launch a duplicate."
    }
    if (same.length && !/--takeover\b/.test(prompt)) {
      const last = same[same.length - 1]
      return `task ${task} already has Implementer session ${short(last)}. Continue that session by calling subagent ` +
        `with sessionID ${last.id}; a fresh session is only for an explicit recovery takeover (--takeover "REASON").`
    }
  }

  if (agent === "explore") {
    const busy = await running(records.filter((record) => record.agent === "explore" && record.messageID !== input.messageID),
      isRunning)
    if (busy.length) {
      return `Explore session ${short(busy[0])} is still running. Wait for its findings before launching more exploration; ` +
        "launch independent Explores together in a single response."
    }
  }

  return null
}

/** Record a launched (or continued) child from the subagent tool's result. */
export function recordLaunch(call) {
  const id = call.result?.metadata?.sessionID
  if (call.status !== "completed" || typeof id !== "string") return
  const children = childrenOf(call.sessionID)
  const known = children.get(id)
  if (known) return
  const agent = normalize(call.input?.agent)
  const prompt = String(call.input?.prompt ?? "")
  children.set(id, {
    id, agent, prompt, description: String(call.input?.description ?? ""), messageID: call.messageID,
    task: agent === "implementer" ? taskKey(prompt) : undefined, launchedAt: Date.now(),
  })
}

function logRefusal(entry) {
  try {
    const dir = path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local", "state"), "opencode")
    fs.mkdirSync(dir, { recursive: true })
    fs.appendFileSync(path.join(dir, "subagent-guard.jsonl"), JSON.stringify(entry) + "\n")
  } catch {
    // Logging is best-effort only.
  }
}

function consumeEvents(ctx) {
  if (typeof ctx.event?.subscribe !== "function") return
  let stream
  try {
    stream = ctx.event.subscribe({ types: ["session.step.started", ...FINISHED] })
  } catch {
    return
  }
  if (!stream?.[Symbol.asyncIterator]) return
  events.consumers += 1
  ;(async () => {
    try {
      for await (const event of stream) noteEvent(event)
    } catch {
      // A closed stream only disables the event-based rule (fail open).
    } finally {
      events.consumers -= 1
    }
  })()
}

export function createGuard(ctx, { probeMs = BUSY_PROBE_MS } = {}) {
  const isRunning = async (sessionID) => {
    try {
      let timer
      const started = Date.now()
      const busy = new Promise((resolve) => { timer = setTimeout(() => resolve(true), probeMs) })
      const idle = Promise.resolve(ctx.session.wait({ sessionID })).then(() => {
        // An idle session resolves within a few ms; a later resolution means the child
        // finished during this probe, possibly before its completion event arrives.
        if (Date.now() - started >= JUST_FINISHED_MS) noteEvent({ type: FINISHED[0], created: Date.now(), data: { sessionID } })
        return false
      }, () => false)
      const result = await Promise.race([idle, busy])
      clearTimeout(timer)
      return result
    } catch {
      return false
    }
  }
  return {
    async before(call) {
      if (call.tool !== "subagent" || !GUARDED_AGENTS.has(call.agent)) return
      let refusal = null
      try {
        const records = [...childrenOf(call.sessionID).values()]
        refusal = await decide({ ...call.input, messageID: call.messageID }, records, isRunning)
      } catch {
        return // Fail open.
      }
      if (!refusal) return
      logRefusal({ at: new Date().toISOString(), parent: call.sessionID, agent: call.input?.agent,
        description: call.input?.description, followUp: call.input?.sessionID || undefined, refusal })
      throw new Error(`subagent-guard refused this launch: ${refusal}`)
    },
    async after(call) {
      if (call.tool !== "subagent" || !GUARDED_AGENTS.has(call.agent)) return
      try { recordLaunch(call) } catch { /* fail open */ }
    },
  }
}

export default {
  id: "subagent-guard",
  async setup(ctx) {
    if (typeof ctx.tool?.hook !== "function" || typeof ctx.session?.wait !== "function") return
    consumeEvents(ctx)
    const guard = createGuard(ctx)
    await ctx.tool.hook("execute.before", guard.before)
    await ctx.tool.hook("execute.after", guard.after)
  },
}
