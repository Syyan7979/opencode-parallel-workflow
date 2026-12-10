// Refuses the few Orchestrator subagent calls that waste a whole round trip, and Implementer test
// commands that could hang the run:
//   - re-prompting a child that is still running, or that finished after this response began (its
//     notification is on its way; a follow-up makes it answer twice),
//   - a launch that asks for no work ("Stop.", "No action; the original is already running."), waits on
//     another child's result ("When General reports, review it; if not yet, pending."), or speaks to a new
//     child as if it had an earlier task ("Complete your existing review."), or an identical launch that is
//     already running. Its refusal says which children, if any, are still running,
//   - a second Implementer for a task or integration worktree whose Implementer is still running,
//   - integrating while one of the run's sources (or its integration worktree) is still being worked on,
//   - an Implementer, Reviewer, or Scribe running a test suite outside opencode-bounded,
//   - an Orchestrator question that asks for no decision: its only options are to continue or pause (or go
//     on versus stop), or one of them only waits or acknowledges ("Continue waiting", "Understood"). It
//     stalls the run until the user clicks, and a running child's result arrives without it. Its refusal
//     says which children, if any, are still running. A question whose text only reports waiting on running
//     work ("I'm waiting for the Scribe's ZIP", "The run is still active") is refused the same way.
// A refused Orchestrator call made while one of its children runs is held until a child finishes (at most
// OPENCODE_GUARD_HOLD_MINUTES, default 10), so the refusal arrives with that child's result instead of
// inviting another try seconds later.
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
const HOLD_MS = (Number(process.env.OPENCODE_GUARD_HOLD_MINUTES) || 10) * 60_000
const MIN_TASK_CHARS = 12
// A new child sees only its prompt, and a launch cannot stop, cancel, or wait for another child. On
// 2026-12-09 one Orchestrator response made over 100 launches like these, then ended its turn believing
// work was still running when none was.
// A prompt that opens by asking for no work: "Stop;", "Cancel this duplicate", "No action needed.", "Do nothing".
const NO_WORK_LEAD = new RegExp("^(?:please\\s+)?(?:" + [
  String.raw`(?:stop|cancel|abort|halt)(?:\s*(?:[,;.:!]|$)|\s+(?:immediately|now|here|working|without)\b|\s+(?:this|that)\s+(?:[\w-]+\s+)?(?:duplicate|redundant|extra|request|message|prompt|task|launch|call)\b)`,
  String.raw`(?:no|nothing)\s+(?:(?:further|additional|extra|more|new|other)\s+)?(?:action|work|task|follow-?up)s?(?:\s+(?:is\s+)?(?:needed|required|necessary))?\s*(?:[,;.:!]|$)`,
  String.raw`do\s+nothing\b`,
  String.raw`this\s+(?:is|was)\s+(?:an?\s+)?(?:accidental\s+|mistaken\s+)?(?:duplicate|redundant)\b`,
].join("|") + ")", "i")
// A clause that asks for nothing: a constraint, a stop or wait, a note that the work is already running.
// A prompt made only of these carries no task.
const INERT = new RegExp("^(?:" + [
  String.raw`(?:please\s+)?(?:stop|cancel|abort|halt|end)\b(?:\s+(?:here|now|immediately|working|this|that|it|(?:the\s+|this\s+|that\s+)?(?:duplicate|redundant|extra|unneeded|unnecessary|mistaken|pending)\b|without\b).*)?`,
  String.raw`(?:no|not|nothing|never|none|without|don't|do not|avoid)\b.*`,
  String.raw`(?:wait|hold|stand by|await|remain|keep waiting)\b.*`,
  String.raw`(?:this is\s+(?:a\s+)?)?(?:duplicate|redundant|extra)\b.*`,
  String.raw`(?:the\s+|your\s+|its\s+)?(?:original|prior|previous|existing|current|first)\b.*\b(?:already|still)\b.*`,
  String.raw`.*\bpending`,
  String.raw`(?:understood|thanks|thank you|ok|okay|noted|acknowledged)\b.*`,
].join("|") + ")$", "i")
const CLAUSE = /[.;!?:]+\s*|,\s*(?:then|and then|otherwise)\s+|\s+(?:then|and)\s+/i
// Waiting on another child: "if none has arrived, return pending", "When General reports X, review it",
// "the completion notification". The new child never receives that result.
const AFTER = "(?:" + "when|once|as soon as|after|until".split("|").map((w) => `[${w[0].toUpperCase()}${w[0]}]${w.slice(1)}`).join("|") + ")"
const WAITS_ON_CHILD = [
  /\b(?:return|report|state|say|reply|answer|remain|respond)\s+(?:(?:only|with|as|that it is|its|the|status)\s+){0,3}["'`*]*pending["'`*]*(?=\s*(?:[.;,:)!]|$|\s+(?:until|unless|if|otherwise|when)\b))/i,
  /(?:\bif\b[^.;]{0,120}?,|\botherwise,?|\belse,?)\s*["'`*]*pending["'`*]*(?=\s*(?:[.;,:)!]|$))/i,
  // Agent names are matched capitalized, so "after general cleanup completes" is left alone.
  new RegExp(String.raw`\b${AFTER}\s+(?:[Tt]he\s+|[Aa]\s+)?(?:[\w-]+\s+){0,3}?(?:General|Explore|Implementer|Reviewer|Scribe)(?:'s|’s)?\b[^.;]{0,100}?\b(?:reports?|returns?|arrives?|completes?|finishe?s|delivers?|provides?|gives?)\b`),
  /\b(?:completion|result)\s+notification\b|\bnotification\s+(?:arrives|reports|has arrived)\b/i,
]
// Speaking to a new child as if it were an earlier one: "complete your existing review", "when your
// running command returns". A new child has no earlier task; an existing one is continued by its sessionID.
const EARLIER_TASK = /\byour\s+(?:(?:existing|current|original|assigned|prior|previous|ongoing|active|earlier|running)\s+(?:(?!(?:and|or|then|to|in|on|of|for|with)\s)[\w-]+\s+){0,3}?(?:assignment|task|review|audit|update|report|work|inspection|check|run|command|job|session|exploration|scope|fix|implementation)\b|(?:[\w-]+\s+){0,3}?(?:run|command|task|assignment|retry|job)\s+(?:naturally\s+)?(?:completes?|finishe?s|returns?|concludes?)\b)/i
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
// An option that only waits for a running child or acknowledges a status: "Wait for ZIP", "Continue waiting", "Understood".
const WAIT_OPTION = /^(?:(?:continue|keep|just)\s+waiting|wait(?:ing)?|await(?:ing)?|understood|acknowledged?|noted|got it|ok(?:ay)?)\b/i
// Question text that only reports waiting on a running job: "I'm waiting for its result", "The run is still active".
const WAITING_TEXT = new RegExp([
  String.raw`\b(?:I['’]m|I am|I['’]ll keep|I will keep)\s+(?:still\s+)?(?:waiting|holding)\b`,
  String.raw`\bwaiting (?:for|on) (?:the|its|their|this|that|a|an)\b`,
  String.raw`\bstill\s+(?:running|active|in progress|underway|working|pending|completing|validating|processing|preparing|being\s+\w+)\b`,
  String.raw`\b(?:has|have)\s+not\s+(?:yet\s+)?(?:returned|reported|finished|completed|arrived)\b`,
  String.raw`\bnot\s+(?:returned|reported|arrived)\s+yet\b`,
  String.raw`\b(?:remains?|is)\s+(?:active|underway|in progress|running)\b`,
  String.raw`\bawaiting\s+(?:its|the|their)\b`,
].join("|"), "i")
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

const labelsOf = (question) => (Array.isArray(question?.options) ? question.options : [])
  .map((option) => String(option?.label ?? "").replace(/\(recommended\)/i, "").trim())
const questionsOf = (input) => (Array.isArray(input?.questions) ? input.questions : [])
const quote = (question) => `"${String(question?.question ?? question?.header ?? "").slice(0, 80)}"`

/** The refusal for a question that only asks whether to go on (every option names no outcome), or null. */
export function continueOnly(input) {
  const idle = questionsOf(input).find((q) => {
    const labels = labelsOf(q)
    if (!labels.length) return false
    if (labels.every((label) => NO_OUTCOME.test(label))) return true
    const go = labels.filter((label) => GO_ON.test(label)), halt = labels.filter((label) => HALT.test(label))
    return go.length > 0 && halt.length > 0 && go.length + halt.length === labels.length
  })
  if (!idle) return null
  return `${quote(idle)} only asks whether to continue; its options name no outcome. If this is a progress update, ` +
    "report it as plain text. If the user must decide something (an authorization, a destructive step, a choice " +
    "between results), ask again with options that name each outcome."
}

/** The refusal for an Orchestrator question that asks for no decision, or null: one whose options only go on or
 * stop, one with an option that only waits or acknowledges, or one whose text only reports waiting on running
 * work. It ends with what is still running. */
export async function questionRefusal(input, records, isRunning) {
  let refusal = continueOnly(input)
  for (const question of refusal ? [] : questionsOf(input)) {
    const label = labelsOf(question).find((text) => WAIT_OPTION.test(text))
    if (!label) continue
    refusal = `${quote(question)} offers "${label}", which only waits or acknowledges: the user has no decision to ` +
      "make, and a question cannot wait for a child. Report progress as plain text."
    break
  }
  const waiting = refusal ? undefined : questionsOf(input).find((question) => WAITING_TEXT.test(String(question?.question ?? "")))
  if (waiting) {
    refusal = `${quote(waiting)} reports that you are waiting on running work: the user has no decision to make, and a ` +
      "question cannot wait for a child. Report progress as plain text."
  }
  return refusal && `${refusal} ${await waitHint(records, isRunning)}`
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

/** Why a prompt gives its child nothing to do: "no task", "waits" (on another child's result), or
 * "earlier task" (it speaks to a new child as if it had one); null for a real task. */
export function idleLaunch(prompt) {
  const text = String(prompt ?? "").trim()
  const clauses = text.split(CLAUSE).map((clause) => clause.trim().replace(/^[-*`"'(]+|[`"')]+$/g, "")).filter(Boolean)
  if (text.length < MIN_TASK_CHARS) return "no task"
  if (WAITS_ON_CHILD.some((rule) => rule.test(text))) return "waits"
  if (NO_WORK_LEAD.test(text) || clauses.every((clause) => INERT.test(clause))) return "no task"
  if (EARLIER_TASK.test(text)) return "earlier task"
  return null
}

/** What there is to wait for: the children still running, or that none is. Records cover the launches
 * since the server started, so with none it says nothing about what runs. */
export async function waitHint(records, isRunning) {
  if (!records.length) return "Results of running children arrive as notifications: end this response to wait for them."
  const busy = await running(records, isRunning)
  if (!busy.length) {
    return "No child of this session is running, so there is nothing to wait for: every result has arrived (one " +
      "that just finished comes with this reply). Launch the next step with a real task, or give the final report " +
      "if the work is done or blocked."
  }
  const names = busy.slice(0, 3).map(short).join(", ") + (busy.length > 3 ? ` and ${busy.length - 3} more` : "")
  return `Still running: ${names}. Each result arrives as a notification: end this response to wait for them.`
}

/** Decide one subagent call. Returns a refusal message, or null to allow. */
export async function decide(input, records, isRunning) {
  const agent = normalize(input.agent)
  const prompt = String(input.prompt ?? "")
  if (input.sessionID) {
    const target = records.find((record) => record.id === input.sessionID)
    if (target && (await isRunning(target.id))) {
      return `session ${short(target)} is still running. Its completion arrives as a notification on its own; ` +
        "do not poll or re-prompt it, and do not ask the user to wait for it. End this response, naming it, or " +
        "launch other independent work."
    }
    if (ACK_ONLY.test(prompt) || idleLaunch(prompt) === "no task") {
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
  const idle = idleLaunch(prompt)
  if (idle) {
    const quoted = `("${prompt.trim().slice(0, 60)}")`
    const why = {
      "no task": `this ${agent} launch carries no task ${quoted}. A launch cannot stop, cancel, or wait for another ` +
        "child: a duplicate just runs, so let it finish and ignore its result.",
      waits: `this ${agent} launch waits on another child's result ${quoted}, but a new child sees only its prompt and ` +
        "never receives another child's report. Launch it once that result has arrived, with the facts it needs in its prompt.",
      "earlier task": `this launch starts a new ${agent}, which has no earlier task ${quoted}. To give an existing child ` +
        "more work, continue it with its sessionID after its notification has arrived.",
    }[idle]
    return `${why} ${await waitHint(records, isRunning)}`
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

export function createGuard(ctx, { probeMs = PROBE_MS, holdMs = HOLD_MS } = {}) {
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
  // The first of these sessions to go idle, or null once ms have passed.
  const firstIdle = async (ids, ms) => {
    let timer
    try {
      return await Promise.race([
        ...ids.map((id) => Promise.resolve(ctx.session.wait({ sessionID: id })).then(() => id, () => id)),
        new Promise((resolve) => { timer = setTimeout(() => resolve(null), ms) }),
      ])
    } finally {
      clearTimeout(timer)
    }
  }
  const check = async (call) => {
    const records = [...(children.get(call.sessionID)?.values() ?? [])]
    if (call.tool === "shell" && BOUNDED.has(call.agent)) return unboundedTest(call.input?.command)
    if (call.tool === "question" && call.agent === "orchestrator") return questionRefusal(call.input, records, isRunning)
    if (call.tool === "subagent" && call.agent === "orchestrator") {
      return decide({ ...call.input, messageID: call.messageID }, records, isRunning)
    }
    return null
  }
  return {
    isRunning,
    async before(call) {
      let refusal = null
      let held
      try {
        refusal = await check(call)
        // Refused at once, the Orchestrator tries again seconds later (one run asked twenty status questions in
        // twelve minutes). Held until a child finishes, the refusal arrives together with that child's result.
        if (refusal && call.agent === "orchestrator" && (call.tool === "question" || call.tool === "subagent")) {
          const records = [...(children.get(call.sessionID)?.values() ?? [])]
          const busy = await running(records, isRunning)
          const started = Date.now()
          const done = busy.length ? await firstIdle(busy.map((record) => record.id), holdMs) : null
          if (busy.length) held = Date.now() - started
          if (done) {
            const finished = records.find((record) => record.id === done)
            refusal = `held until ${short(finished)} finished; its result arrives as a notification right after this ` +
              `reply. ${(await check(call)) ?? "Act on that result before sending anything that depends on it."}`
          }
        }
      } catch {
        if (!refusal) return // fail open
      }
      if (!refusal) return
      log({ parent: call.sessionID, agent: call.input?.agent ?? call.agent, tool: call.tool, refusal, ...(held === undefined ? {} : { heldMs: held }) })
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
