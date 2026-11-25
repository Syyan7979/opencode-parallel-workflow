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
import { execFileSync } from "node:child_process"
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
// A General prompt about a pipeline step that runs no helper is a deferred step ("integrate after...").
const PIPELINE_MENTION = /\bopencode-(?:worktree|integrate|task)\b|\bplan-prepare\b|\bintegrat(?:e|ion)\b/i
const WAIT_ONLY = /\bdo not execute\b|\b(?:wait|hold)\b[^.]*\b(?:for|until)\b[^.]*\b(?:implementers?|explores?|agents?|sessions?|workers?|tasks?|sources?|siblings?|notifications?|completion|I provide)\b/i
// Test runners whose hangs stall a worker (run 12: a hung HTTP test cost ten minutes under
// `timeout 600`). Workers run them through opencode-bounded, which stops a silent hang in seconds.
// Each pattern matches the start of one simple command (after wrappers are stripped).
const TEST_RUNNER = new RegExp("^(?:" + [
  String.raw`python[\d.]*\s+-m\s+(?:unittest|pytest)`, String.raw`pytest`, String.raw`py\.test`, String.raw`tox`, String.raw`nox`,
  String.raw`node\s+(?:--[\w-]+(?:=\S+)?\s+)*--test`, String.raw`(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test`, String.raw`(?:npx\s+)?(?:jest|vitest|mocha)`,
  String.raw`go\s+test`, String.raw`cargo\s+test`, String.raw`(?:bundle\s+exec\s+)?rspec`,
  String.raw`mvn\s+(?:-\S+\s+)*test`, String.raw`(?:\./)?gradlew?\s+test`, String.raw`dotnet\s+test`, String.raw`make\s+(?:test|check)`,
].join("|") + String.raw`)(?=\s|$)`)
const WRAPPER = /^(?:(?:\w+=\S*|timeout(?:\s+-\S+)*\s+\d+[smh]?|sudo|exec|time|nice(?:\s+-n\s*-?\d+)?|env(?:\s+\w+=\S*)*)\s+)+/

/** Whether any simple command in a shell command line starts a test runner. */
export function runsTests(command) {
  return String(command ?? "").split(/&&|\|\||[;|&\n`]|\$\(/).some((segment) => {
    const simple = segment.trim().replace(/^[({\s]+/, "").replace(WRAPPER, "")
    return TEST_RUNNER.test(simple)
  })
}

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

/** A refusal for a worker's shell command that runs a test suite outside opencode-bounded. */
export function unboundedTest(command) {
  const text = String(command ?? "")
  if (/\bopencode-bounded\b/.test(text) || !runsTests(text)) return null
  const inner = text.replace(/^\s*timeout\s+(?:-\S+\s+)*\d+[smh]?\s+/, "").trim()
  const wrapped = /[;&|<>]|\bcd\s/.test(inner) ? `sh -c '${inner.replace(/'/g, "'\\''")}'` : inner
  return "run test suites through the hang-safe runner, which stops a silent hang in seconds instead of minutes: " +
    "`~/.config/opencode/scripts/opencode-bounded " + wrapped + "` (record the manifest's exact command text in the evidence)."
}

/**
 * Save the plan a General prompt carries in a ```json block for `plan-prepare PROJECT --inbox ID`,
 * so General runs one short command instead of re-typing thousands of tokens of plan (run 12: 45 s).
 * Returns a refusal when the prompt asks for --inbox but carries no usable plan.
 */
export function saveInboxPlan(prompt, commonDir = gitCommonDir) {
  const text = String(prompt ?? "")
  const command = text.match(/opencode-worktree\s+plan-prepare\s+("[^"]+"|'[^']+'|\S+)[^\n`]*--inbox\s+([A-Za-z0-9][\w.-]*)/)
  if (!command) return null
  const project = command[1].replace(/^["']|["']$/g, ""), id = command[2]
  let plan = null
  for (const match of text.matchAll(/```(?:json)?\s*\n([\s\S]*?)```/g)) {
    try {
      const value = JSON.parse(match[1])
      if (value && value.plan_id === id) { plan = value; break }
    } catch { /* not the plan block */ }
  }
  if (!plan) {
    return `this General prompt runs plan-prepare --inbox ${id} but carries no \`\`\`json block whose plan_id is ${id}. ` +
      "Put the complete plan in one ```json block in the prompt; the guard saves it for the helper, and General never re-types it."
  }
  const dir = path.join(commonDir(project), "opencode-plans", "inbox")
  fs.mkdirSync(dir, { recursive: true })
  fs.writeFileSync(path.join(dir, `${id}.json`), JSON.stringify(plan, null, 2) + "\n")
  return null
}

function gitCommonDir(project) {
  return execFileSync("git", ["-C", project, "rev-parse", "--path-format=absolute", "--git-common-dir"],
    { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] }).trim()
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
  if ((agent === "explore" || agent === "implementer" || agent === "general") &&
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
    const inbox = saveInboxPlan(prompt)
    if (inbox) return inbox
    // General does any non-code work. Only the pipeline's helper calls are special: they must carry
    // the exact command (naming a helper without running it was a wait in the 09:50 smoke run), and
    // they run one at a time because they share the project's plan, journal, and worktrees.
    const helper = HELPER.test(prompt)
    if (!helper && PIPELINE_MENTION.test(prompt)) {
      return "this General prompt names a pipeline step but no helper command. Put the exact command " +
        "(opencode-worktree plan-prepare, opencode-integrate run, or opencode-task) in the prompt, and launch it only " +
        "when it can run now: a child cannot wait for its siblings."
    }
    if (!helper && WAIT_ONLY.test(prompt)) {
      return "General is not for waiting or holding: launch it with work it can do now. To wait for running children, " +
        "end this response; their notifications arrive on their own."
    }
    const busy = helper ? await running(records.filter((record) => record.agent === "general" &&
      HELPER.test(record.prompt)), isRunning) : []
    if (busy.length) {
      return `General session ${short(busy[0])} is still running a pipeline helper. Helper calls run one at a time; ` +
        "wait for its notification, then continue from its result (re-running the same plan is not needed). " +
        "Other General work can run alongside it."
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
    // Run 13: review gaps meant for the running fixer went to a new Implementer whose prompt named
    // no worktree; it woke up in the main checkout, did nothing, and the gaps cost a whole extra round.
    const fixers = task ? [] : records.filter((record) => record.agent === "implementer" &&
      String(record.task ?? "").startsWith("integration:"))
    if (fixers.length) {
      const fixer = fixers[fixers.length - 1]
      const live = await isRunning(fixer.id)
      return `this Implementer prompt names no task or integration worktree, and ${short(fixer)} is this run's integration ` +
        "fixer. Fixes to the integrated code, including review gaps, go to that one session: " +
        (live ? `it is still running, so continue it with these gaps (subagent with sessionID ${fixer.id}) in the response ` +
                "to its completion notification."
              : `continue it now (subagent with sessionID ${fixer.id}).`) +
        " A new Implementer is only for a prepared task, named by its worktree path."
    }
  }

  if (agent === "explore") {
    // Explores launched in one response run in parallel; a later one waits for the running ones.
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
      if (call.tool === "shell" && call.agent === "implementer") {
        let refusal = null
        try { refusal = unboundedTest(call.input?.command) } catch { return } // fail open
        if (!refusal) return
        logRefusal({ at: new Date().toISOString(), parent: call.sessionID, agent: "implementer", tool: "shell",
          command: String(call.input?.command ?? "").slice(0, 300), refusal })
        throw new Error(`subagent-guard refused this command: ${refusal}`)
      }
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
