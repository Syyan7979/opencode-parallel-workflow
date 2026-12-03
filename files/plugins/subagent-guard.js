// Refuses the few Orchestrator subagent calls that waste a whole round trip, and Implementer test
// commands that could hang the run:
//   - re-prompting a child that is still running, or that finished after this response began (its
//     notification is on its way; a follow-up makes it answer twice),
//   - an empty launch, or an identical one that is already running,
//   - a second Implementer for a task or integration worktree whose Implementer is still running,
//   - integrating while one of the run's sources (or its integration worktree) is still being worked on,
//   - an Implementer, Reviewer, or Scribe running a test suite outside opencode-bounded,
//   - an Orchestrator question whose only options are to continue or pause (or go on versus stop): it asks
//     for no decision and stalls the run until the user clicks.
// It also shortens a subagent's oversized grep or glob result (OpenCode caps read and shell output, not
// these), so one search cannot fill the context and force a compaction. When the Orchestrator ends a
// response with no child still running, the run is over: it starts `opencode-parallel prune` for the
// integration and task worktrees the run's integrate commands named, which removes the ones that landed.
// Every internal failure fails open. Refusals are logged to $XDG_STATE_HOME/opencode/subagent-guard.jsonl.
import { spawn } from "node:child_process"
import { createHash } from "node:crypto"
import fs from "node:fs"
import os from "node:os"
import path from "node:path"
import { fileURLToPath } from "node:url"

const STATE = Symbol.for("opencode.subagent-guard.state")
const EVENTS = Symbol.for("opencode.subagent-guard.events")
const PROBE_MS = 250
const MIN_TASK_CHARS = 12
const EMPTY_TASK = /\b(?:no (?:work|task)\b|nothing to do|stand by|^\s*(?:wait|hold|noop|no-op)\b)/i
// A follow-up that only acknowledges a finished child wakes it for nothing (seen in the first new-pipeline run).
const ACK_ONLY = /\b(?:stand by|no (?:further )?(?:follow-up|action) (?:is )?needed|nothing (?:more|else) (?:to do|is needed))\b/i
const INTEGRATE = /\bopencode-parallel\s+integrate\s+(?:"[^"]+"|'[^']+'|\S+)(?:\s+([A-Za-z0-9][\w.-]*))?/
const TEST_RUNNER = new RegExp("^(?:" + [
  String.raw`python[\d.]*\s+-m\s+(?:unittest|pytest)`, String.raw`pytest`, String.raw`py\.test`, String.raw`tox`, String.raw`nox`,
  String.raw`node\s+(?:--[\w-]+(?:=\S+)?\s+)*--test`, String.raw`(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test`, String.raw`(?:npx\s+)?(?:jest|vitest|mocha)`,
  String.raw`go\s+test`, String.raw`cargo\s+test`, String.raw`(?:bundle\s+exec\s+)?rspec`,
  String.raw`mvn\s+(?:-\S+\s+)*test`, String.raw`(?:\./)?gradlew?\s+test`, String.raw`dotnet\s+test`, String.raw`make\s+(?:test|check)`,
].join("|") + String.raw`)(?=\s|$)`)
// An option that names no outcome: "Continue (Recommended)", "Pause", "Keep going", "Stop here".
const NO_OUTCOME = /^(?:continue|proceed|resume|keep going|carry on|go ahead|go on|yes|ok|okay|pause|stop|wait|hold|cancel|no|not now)(?:\s+(?:now|here|for now|as planned|anyway))?[.!]?$/i
// A check-in dressed as a choice: options that only go on or stop ("Continue as confirmed" / "Stop after tests").
const GO_ON = /^(?:continue|proceed|resume|keep going|carry on|go ahead|go on)\b/i
const HALT = /^(?:stop|pause|wait|hold|halt)\b/i
// Subagent search results above these sizes are shortened; the note says how to see the rest.
const SUBAGENTS = new Set(["explore", "general", "implementer", "reviewer", "scribe"])
// Agents whose test commands must go through opencode-bounded.
const BOUNDED = new Set(["implementer", "reviewer", "scribe"])
const MAX_LINE = 300
const MAX_OUTPUT = 30000
const WRAPPER = /^(?:(?:\w+=\S*|timeout(?:\s+-\S+)*\s+\d+[smh]?|sudo|exec|time|nice(?:\s+-n\s*-?\d+)?|env(?:\s+\w+=\S*)*)\s+)+/

const children = (globalThis[STATE] ??= new Map()) // parent sessionID -> Map(child sessionID -> record)
// stepStarted: assistant messageID -> time; finished: child sessionID -> time its run last ended.
const events = (globalThis[EVENTS] ??= { stepStarted: new Map(), finished: new Map() })
const FINISHED = ["session.execution.succeeded", "session.execution.failed", "session.execution.interrupted"]
const HELPER = [path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "scripts", "opencode-parallel"),
  path.join(os.homedir(), ".config", "opencode", "scripts", "opencode-parallel")].find((file) => fs.existsSync(file))
const INTEGRATE_AT = /\bopencode-parallel\s+integrate\s+("[^"]+"|'[^']+'|\S+)/g

export function noteEvent(event) {
  const at = typeof event?.created === "number" ? event.created : Date.now()
  const data = event?.data ?? {}
  if (event?.type === "session.step.started" && typeof data.assistantMessageID === "string") {
    events.stepStarted.set(data.assistantMessageID, at)
  } else if (FINISHED.includes(event?.type) && typeof data.sessionID === "string") {
    events.finished.set(data.sessionID, at)
  }
  for (const map of [events.stepStarted, events.finished]) {
    if (map.size > 2000) map.delete(map.keys().next().value)
  }
}
const normalize = (text) => String(text ?? "").replace(/\s+/g, " ").trim().toLowerCase()
const short = (record) => `${record.id} (${record.agent}${record.description ? `: ${record.description}` : ""})`

/** Whether any simple command in a shell command line starts a test runner. */
export function runsTests(command) {
  return String(command ?? "").split(/&&|\|\||[;|&\n`]|\$\(/).some((segment) =>
    TEST_RUNNER.test(segment.trim().replace(/^[({\s]+/, "").replace(WRAPPER, "")))
}

/** The refusal for an Implementer shell command that runs tests outside opencode-bounded, or null. */
export function unboundedTest(command) {
  const text = String(command ?? "")
  if (/\bopencode-bounded\b/.test(text) || !runsTests(text)) return null
  const inner = text.replace(/^\s*timeout\s+(?:-\S+\s+)*\d+[smh]?\s+/, "").trim()
  const wrapped = /[;&|<>]|\bcd\s/.test(inner) ? `sh -c '${inner.replace(/'/g, "'\\''")}'` : inner
  return "run test suites through the hang-safe runner: `~/.config/opencode/scripts/opencode-bounded " + wrapped + "`."
}

/** The refusal for a question that only asks whether to go on (every option names no outcome), or null. */
export function continueOnly(input) {
  const questions = Array.isArray(input?.questions) ? input.questions : []
  const idle = questions.find((q) => {
    const labels = (Array.isArray(q?.options) ? q.options : []).map((o) => String(o?.label ?? "").replace(/\(recommended\)/i, "").trim())
    if (!labels.length) return false
    if (labels.every((label) => NO_OUTCOME.test(label))) return true
    const go = labels.filter((label) => GO_ON.test(label)), halt = labels.filter((label) => HALT.test(label))
    return go.length > 0 && halt.length > 0 && go.length + halt.length === labels.length
  })
  if (!idle) return null
  return `"${String(idle.question ?? idle.header ?? "").slice(0, 80)}" only asks whether to continue; its options name no ` +
    "outcome. If this is a progress update, report it as plain text and keep working without waiting. If the user " +
    "must decide something (an authorization, a destructive step, a choice between results), ask again with options " +
    "that name each outcome."
}

/** One long matching line cut to MAX_LINE characters around its match (the line's start when none is found). */
function shortenLine(line, matcher) {
  if (line.length <= MAX_LINE) return line
  const prefix = line.match(/^\s*Line \d+: /)?.[0] ?? ""
  const rest = line.slice(prefix.length)
  const at = matcher ? rest.search(matcher) : -1
  const start = at > MAX_LINE / 3 ? at - Math.floor(MAX_LINE / 3) : 0
  return `${prefix}${start ? "…" : ""}${rest.slice(start, start + MAX_LINE)}…`
}

/** A grep or glob result over MAX_OUTPUT characters, shortened to fit a subagent's context; null when it fits. */
export function trimSearch(tool, text, { pattern, caseSensitive } = {}) {
  const source = String(text ?? "")
  if (source.length <= MAX_OUTPUT) return null
  let matcher = null
  try { matcher = pattern ? new RegExp(pattern, caseSensitive === false ? "i" : "") : null } catch { /* not a JS regex */ }
  let shortened = 0
  const lines = source.split("\n").map((line) => {
    if (tool !== "grep" || line.length <= MAX_LINE) return line
    shortened++
    return shortenLine(line, matcher)
  })
  const kept = []
  let size = 0
  for (const line of lines) {
    if (size + line.length + 1 > MAX_OUTPUT) break
    kept.push(line)
    size += line.length + 1
  }
  const cut = lines.length - kept.length
  const notes = []
  if (shortened) notes.push(`${shortened} long matching line${shortened === 1 ? " was" : "s were"} shortened to ${MAX_LINE} characters around the match; read the file at that line for the rest`)
  if (cut) notes.push(`the last ${cut} of ${lines.length} lines were left out; narrow the path or pattern`)
  return `${kept.join("\n")}\n\n[subagent-guard: this ${tool} result had ${source.length} characters; ${notes.join("; ")}.]`
}

/** Shorten an oversized grep or glob result in place (the after-hook's result is what the model reads). */
function trimResult(call) {
  const content = call.result?.content
  const parts = typeof content === "string" ? [{ type: "text", text: content }] : Array.isArray(content) ? content : null
  if (!parts) return
  let changed = false
  const next = parts.map((part) => {
    const text = part?.type === "text" ? trimSearch(call.tool, part.text, call.input ?? {}) : null
    if (text === null) return part
    changed = true
    return { ...part, text }
  })
  if (changed) call.result = { ...call.result, content: next }
}

/** The worktree an Implementer prompt is assigned to: `task:ID` or `integration:ID`. */
export function worktreeKey(prompt) {
  const match = String(prompt ?? "").match(/\/(tasks|integrations)\/([A-Za-z0-9](?:[\w.-]*[A-Za-z0-9])?)/)
  return match ? `${match[1] === "tasks" ? "task" : "integration"}:${match[2]}` : undefined
}

/** Task IDs named by --source in an opencode-parallel integrate command. */
export function integrationSources(prompt) {
  return new Set([...String(prompt ?? "").matchAll(/--source[=\s]+["']?([A-Za-z0-9](?:[\w.-]*[A-Za-z0-9])?)/g)].map((m) => m[1]))
}

/** The integration's name when the command gives no RUN-ID; the same as opencode-parallel's default_run_id. */
export function integrationName(sources) {
  const names = [...new Set(sources)].sort()
  const digest = createHash("sha256").update(names.join("\0")).digest("hex").slice(0, 8)
  return `${names[0].slice(0, 40).replace(/[._-]+$/, "")}-${digest}`
}

async function running(records, isRunning) {
  const flags = await Promise.all(records.map((record) => isRunning(record.id)))
  return records.filter((_, index) => flags[index])
}

/** Decide one subagent call. Returns a refusal message, or null to allow. */
export async function decide(input, records, isRunning) {
  const agent = normalize(input.agent)
  const prompt = String(input.prompt ?? "")
  if (input.sessionID) {
    const target = records.find((record) => record.id === input.sessionID)
    if (target && (await isRunning(target.id))) {
      return `session ${short(target)} is still running. Its completion arrives as a notification on its own; ` +
        "do not poll or re-prompt it. End this response or launch other independent work."
    }
    if (ACK_ONLY.test(prompt)) {
      return "this follow-up only acknowledges the child; it would wake it for nothing. Send a child a message only " +
        "when it has more work."
    }
    const started = events.stepStarted.get(input.messageID), finished = events.finished.get(input.sessionID)
    if (target && started !== undefined && finished !== undefined && finished > started) {
      return `session ${short(target)} finished after this response began; its result arrives as a notification. ` +
        "Read it before sending this session anything."
    }
    return null
  }
  const trimmed = prompt.trim()
  if (trimmed.length < MIN_TASK_CHARS || (trimmed.length < 80 && EMPTY_TASK.test(trimmed))) {
    return `this ${agent} launch carries no task ("${trimmed.slice(0, 60)}"). To wait for running children, end this response.`
  }
  const identical = await running(records.filter((r) => r.agent === agent && normalize(r.prompt) === normalize(prompt)), isRunning)
  if (identical.length) return `an identical ${agent} launch is already running as ${short(identical[0])}.`
  if (agent === "implementer") {
    const key = worktreeKey(prompt)
    const busy = key ? await running(records.filter((r) => r.agent === "implementer" && r.key === key), isRunning) : []
    if (busy.length) {
      return `${key} already has a running Implementer, ${short(busy[0])}. Wait for its notification, then continue that ` +
        `session (subagent with sessionID ${busy[0].id}) instead of starting another.`
    }
  }
  const integration = prompt.match(INTEGRATE)
  const sources = integration ? [...integrationSources(prompt)] : []
  if (integration && (integration[1] || sources.length)) {
    const keys = new Set(sources.map((id) => `task:${id}`)).add(`integration:${integration[1] ?? integrationName(sources)}`)
    const busy = await running(records.filter((r) => r.agent === "implementer" && keys.has(r.key)), isRunning)
    if (busy.length) {
      return `${busy.map(short).join(", ")} is still working on this integration's code. Integrate in the response to its ` +
        "completion notification."
    }
  }
  return null
}

function record(call) {
  const id = call.result?.metadata?.sessionID
  if (call.status !== "completed" || typeof id !== "string") return
  let known = children.get(call.sessionID)
  if (!known) children.set(call.sessionID, (known = new Map()))
  const prompt = String(call.input?.prompt ?? "")
  if (known.has(id)) {
    known.get(id).more.push(prompt) // a continued child: its new prompt may run another integrate
    return
  }
  const agent = normalize(call.input?.agent)
  known.set(id, { id, agent, prompt, more: [], description: String(call.input?.description ?? ""),
    key: agent === "implementer" ? worktreeKey(prompt) : undefined })
}

/** The worktrees a run's integrate commands named, per project: [{ project, names }], each name
 * `integrations/RUN-ID` or `tasks/ID`. */
export function runWorktrees(records) {
  const projects = new Map()
  for (const record of records) {
    for (const prompt of [record.prompt, ...(record.more ?? [])]) {
      const starts = [...String(prompt).matchAll(INTEGRATE_AT)]
      starts.forEach((match, index) => {
        const command = prompt.slice(match.index, starts[index + 1]?.index ?? prompt.length).split(/(?<!\\)\n/)[0]
        const project = match[1].replace(/^["']|["']$/g, "").replace(/^(?:~|\$HOME|\$\{HOME\})(?=\/|$)/, os.homedir())
        const sources = [...integrationSources(command)]
        const run = command.match(INTEGRATE)?.[1] ?? (sources.length ? integrationName(sources) : undefined)
        if (!path.isAbsolute(project) || !run) return
        if (!projects.has(project)) projects.set(project, new Set())
        for (const name of [`integrations/${run}`, ...sources.map((id) => `tasks/${id}`)]) projects.get(project).add(name)
      })
    }
  }
  return [...projects].map(([project, names]) => ({ project, names: [...names] }))
}

function launchPrune({ project, names }) {
  if (!HELPER) return
  const child = spawn(HELPER, ["prune", project, "--log", "the end of an OpenCode run",
    ...names.flatMap((name) => ["--finished", name])], { detached: true, stdio: "ignore" })
  child.on("error", () => {}) // best effort
  child.unref()
}

/** At the end of an Orchestrator response with no child still running, the run is over: prune the
 * worktrees its integrations named (only the landed ones go). Returns what it launched. */
export async function finishRun(sessionID, isRunning, launch = launchPrune) {
  const records = [...(children.get(sessionID)?.values() ?? [])]
  if (process.env.OPENCODE_AUTO_PRUNE === "0" || !records.length || (await running(records, isRunning)).length) return []
  const runs = runWorktrees(records)
  for (const run of runs) launch(run)
  return runs
}

function log(entry) {
  try {
    const dir = path.join(process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local", "state"), "opencode")
    fs.mkdirSync(dir, { recursive: true })
    fs.appendFileSync(path.join(dir, "subagent-guard.jsonl"), JSON.stringify({ at: new Date().toISOString(), ...entry }) + "\n")
  } catch { /* best effort */ }
}

export function createGuard(ctx, { probeMs = PROBE_MS } = {}) {
  // A running child's wait() stays pending; an idle one resolves at once.
  const isRunning = async (sessionID) => {
    let timer
    try {
      const busy = new Promise((resolve) => { timer = setTimeout(() => resolve(true), probeMs) })
      const idle = Promise.resolve(ctx.session.wait({ sessionID })).then(() => false, () => false)
      return await Promise.race([idle, busy])
    } catch {
      return false
    } finally {
      clearTimeout(timer)
    }
  }
  return {
    isRunning,
    async before(call) {
      let refusal = null
      try {
        if (call.tool === "shell" && BOUNDED.has(call.agent)) refusal = unboundedTest(call.input?.command)
        else if (call.tool === "question" && call.agent === "orchestrator") refusal = continueOnly(call.input)
        else if (call.tool === "subagent" && call.agent === "orchestrator") {
          refusal = await decide({ ...call.input, messageID: call.messageID }, [...(children.get(call.sessionID)?.values() ?? [])], isRunning)
        }
      } catch {
        return // fail open
      }
      if (!refusal) return
      log({ parent: call.sessionID, agent: call.input?.agent ?? call.agent, tool: call.tool, refusal })
      const what = { shell: "command", question: "question" }[call.tool] ?? "launch"
      throw new Error(`subagent-guard refused this ${what}: ${refusal}`)
    },
    async after(call) {
      if ((call.tool === "grep" || call.tool === "glob") && call.status === "completed" && SUBAGENTS.has(normalize(call.agent))) {
        try { trimResult(call) } catch { /* fail open */ }
        return
      }
      if (call.tool !== "subagent" || call.agent !== "orchestrator") return
      try { record(call) } catch { /* fail open */ }
    },
  }
}

export default {
  id: "subagent-guard",
  async setup(ctx) {
    if (typeof ctx.tool?.hook !== "function" || typeof ctx.session?.wait !== "function") return
    const guard = createGuard(ctx)
    try {
      const stream = ctx.event?.subscribe?.({ types: ["session.step.started", ...FINISHED] })
      if (stream?.[Symbol.asyncIterator]) {
        ;(async () => {
          try {
            for await (const event of stream) {
              noteEvent(event)
              if (event?.type === "session.execution.succeeded" && typeof event.data?.sessionID === "string") {
                finishRun(event.data.sessionID, guard.isRunning).catch(() => {})
              }
            }
          } catch { /* rule fails open */ }
        })()
      }
    } catch { /* rule fails open */ }
    await ctx.tool.hook("execute.before", guard.before)
    await ctx.tool.hook("execute.after", guard.after)
  },
}
