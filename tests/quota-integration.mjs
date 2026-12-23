// Isolated OpenCode parent/child experiment, using only loopback mock models.
import { createServer as httpServer } from "node:http"
import { createServer as netServer } from "node:net"
import { spawn } from "node:child_process"
import { mkdtemp, mkdir, writeFile, readFile, copyFile } from "node:fs/promises"
import { setTimeout as delay } from "node:timers/promises"
import path from "node:path"
import os from "node:os"
import { fileURLToPath } from "node:url"

process.env.RUN_ORCHESTRATOR = "1"
process.env.REAL_PLUGIN = "1"
const goMode = process.env.OPW_TEST_GO_LIMIT === "1"
const startLimited = goMode && process.env.OPW_TEST_START_LIMITED === "1"
const primaryProvider = goMode ? "opencode-go" : "mock-primary"
const root = await mkdtemp(path.join(process.env.TMPDIR || os.tmpdir(), "opencode-quota-test-"))
const mode = process.env.PARENT_TEST_MODE === "parent-controlled" ? "parent-controlled" : "listener"
const realPlugin = process.env.REAL_PLUGIN === "1"
const home = path.join(root, "home"), work = path.join(root, "work")
const log = path.join(root, "events.jsonl"), plugin = path.join(work, "observer")
await mkdir(path.join(home, ".config", "opencode"), { recursive: true })
await mkdir(plugin, { recursive: true })
await writeFile(log, "")
const requests = []
const resumedIDs = new Set()
let goFailureSent = startLimited
let postResetFollowupSent = false
const mock = httpServer(async (req, res) => {
  let text = ""
  for await (const chunk of req) text += chunk
  let body = {}
  try { body = JSON.parse(text) } catch {}
  requests.push({ path: req.url, model: body.model, messages: body.messages, tools: body.tools })
  if (req.url.startsWith("/primary/") && !(goMode && goFailureSent)) {
    if (goMode) {
      goFailureSent = true
      res.writeHead(429, { "content-type": "application/json", "retry-after": "300" })
      res.end(JSON.stringify({
        type: "error", status: 429, code: "GoUsageLimitError",
        message: "OpenCode Go usage limit reached (weekly, resets in 5m).",
        metadata: { limitName: "weekly", product: "go" },
        error: { type: "GoUsageLimitError", code: "GoUsageLimitError", message: "OpenCode Go usage limit reached (weekly, resets in 5m)." },
      }))
    } else {
      res.writeHead(402, { "content-type": "application/json" })
      res.end(JSON.stringify({ error: { message: "insufficient credits", type: "insufficient_quota", code: "insufficient_quota" } }))
    }
    return
  }
  if (process.env.RUN_ORCHESTRATOR === "1" && body.tools?.some(t => t.function?.name === "subagent") &&
      JSON.stringify(body.messages).includes("Use a subagent to perform the original task.")) {
    const messages = JSON.stringify(body.messages)
    const failure = messages.match(/background-result kind=\\?"subagent\\?" sessionID=\\?"(ses_[A-Za-z0-9]+)\\?" state=\\?"error/)
    const completed = /background-result kind=\\?"subagent\\?".*?state=\\?"completed/.test(messages)
    const alreadyLaunched = /"role":"tool"/.test(messages)
    let args
    const completedChild = messages.match(/background-result kind=\\?"subagent\\?" sessionID=\\?"(ses_[A-Za-z0-9]+)\\?" state=\\?"completed/)
    if (goMode && messages.includes("Resume the same child after the allowance reset") && completedChild && !postResetFollowupSent) {
      postResetFollowupSent = true
      args = { agent: "general", description: "Check restored allowance", prompt: "Verify the task is complete from the existing history.", sessionID: completedChild[1] }
    } else if (failure && !completed && !resumedIDs.has(failure[1])) {
      resumedIDs.add(failure[1])
      args = { agent: "general", description: "Resume failed task", prompt: "Continue the original task from recorded history; do not repeat side effects.", sessionID: failure[1] }
    }
    else if (!alreadyLaunched && !failure && !completed) args = { agent: "general", description: "Run original task", prompt: "Perform the original task.", ...(startLimited ? {} : { model: primaryProvider + "/primary-model#high" }) }
    if (args) {
      const make = (delta, finish_reason = null) => JSON.stringify({ id:"parent-mock", object:"chat.completion.chunk", created:1, model:"fallback-model", choices:[{index:0,delta,finish_reason}] })
      res.writeHead(200, { "content-type":"text/event-stream" })
      res.write(`data: ${make({role:"assistant",tool_calls:[{index:0,id:"call_test",type:"function",function:{name:"subagent",arguments:JSON.stringify(args)}}]})}\n\n`)
      res.write(`data: ${make({},"tool_calls")}\n\n`)
      res.end("data: [DONE]\n\n")
      return
    }
  }
  const chunk = (delta, finish_reason = null) => JSON.stringify({
    id: "mock", object: "chat.completion.chunk", created: 1,
    model: "fallback-model", choices: [{ index: 0, delta, finish_reason }],
  })
  res.writeHead(200, { "content-type": "text/event-stream" })
  res.write(`data: ${chunk({ role: "assistant", content: "MOCK_COMPLETED" })}\n\n`)
  res.write(`data: ${chunk({}, "stop")}\n\n`)
  res.end("data: [DONE]\n\n")
})
await new Promise(resolve => mock.listen(0, "127.0.0.1", resolve))
const mockPort = mock.address().port
await writeFile(path.join(plugin, "index.js"), `
import { appendFileSync } from "node:fs"
const out = (v) => appendFileSync(${JSON.stringify(log)}, JSON.stringify({ at:Date.now(), ...v })+"\\n")
export default {
  id:"recovery-experiment",
  async setup(ctx) {
    if (${JSON.stringify(goMode)}) {
      const nativeFetch = globalThis.fetch
      const nativeSetTimeout = globalThis.setTimeout
      const nativeNow = Date.now
      let goAvailable = !${JSON.stringify(startLimited)}
      let clockAdvance = 0
      Date.now = () => nativeNow() + clockAdvance
      if (${JSON.stringify(startLimited)}) {
        nativeSetTimeout(() => { goAvailable = true; clockAdvance += 31000 }, 2500)
      }
      // Accelerate only the workflow's five-minute allowance rechecks; this
      // isolated server uses no real providers or credentials.
      globalThis.setTimeout = (fn, ms, ...args) => nativeSetTimeout(fn, ms === 300000 ? 250 : ms, ...args)
      await ctx.session.hook("retry", (event) => {
        if (event.error?.type === "provider.go-limit") {
          goAvailable = false
          clockAdvance += 31000
          nativeSetTimeout(() => { goAvailable = true; clockAdvance += 31000 }, 2500)
        }
      })
      globalThis.fetch = (url, options) => String(url) === "https://opencode.ai/zen/go/v1/usage"
        ? Promise.resolve(new Response(JSON.stringify({usage:{
            rolling:{status:"ok"},
            weekly:{status:goAvailable?"ok":"rate-limited",resetsAt:"2030-01-07T00:00:00Z"},
            monthly:{status:"ok"}
          }}), {status:200,headers:{"content-type":"application/json"}}))
        : nativeFetch(url, options)
      const router = await import(${JSON.stringify(path.join(work, "router", "parallel-model-routing.js"))})
      await router.default.setup({ ...ctx, integration:{ connection:{
        async active(){return {type:"credential",id:"test-only"}},
        async resolve(){return {type:"key",key:"dummy",metadata:{orgID:"dummy"}}},
      } } })
    }
    const controller = new AbortController()
    const pending = new Map()
    if (!${JSON.stringify(realPlugin)}) {
    await ctx.tool.hook("execute.before", async (call) => {
      if (call.tool === "subagent" && call.input?.sessionID && pending.has(call.input.sessionID)) {
        out({kind:"parent-wait-for-switch",sessionID:call.input.sessionID})
        await pending.get(call.input.sessionID)
      }
    })
    }
    void (async () => {
      try {
        for await (const e of ctx.event.subscribe({types:["session.execution.started","session.execution.failed","session.execution.succeeded","session.model.selected","session.inbox.enqueued","session.inbox.delivered"],signal:controller.signal})) {
          out({kind:"event",type:e.type,data:e.data})
          if (${JSON.stringify(realPlugin)}) continue
          if((${JSON.stringify(mode)} !== "listener" && ${JSON.stringify(process.env.RUN_ORCHESTRATOR === "1")} !== true) || e.type !== "session.execution.failed" || e.data?.error?.type !== "provider.quota") continue
          const id = e.data.sessionID
          const task = (async () => {
            try {
              out({kind:"switch-start",sessionID:id})
              await ctx.session.switchModel({sessionID:id,model:{providerID:"mock-fallback",id:"fallback-model"}})
              out({kind:"switch-ok",sessionID:id})
              if (${JSON.stringify(process.env.RUN_ORCHESTRATOR !== "1")}) {
                await ctx.session.prompt({sessionID:id,text:"Continue the prior task; do not repeat completed actions."})
                out({kind:"prompt-ok",sessionID:id})
              }
            } catch(error) { out({kind:"recovery-error",sessionID:id,error:String(error)}) }
          })()
          pending.set(id, task)
        }
      } catch(error) { out({kind:"stream-error",error:String(error)}) }
    })()
    return () => controller.abort()
  }
}
`)
const provider = (endpoint, model) => ({
  name: endpoint, env: ["MOCK_API_KEY"], package: "@opencode/ai/providers/openai-compatible",
  settings: { baseURL: `http://127.0.0.1:${mockPort}/${endpoint}/v1` },
  models: { [model]: { name: model, variants: [{ id: "high" }], limit: { context: 32000, output: 2048 } } },
})
if (realPlugin) {
  const configRoot = path.join(home, ".config", "opencode")
  await mkdir(path.join(configRoot, "plugins"), { recursive: true })
  await mkdir(path.join(configRoot, "lib"), { recursive: true })
  await mkdir(path.join(home, ".config", "opencode-parallel-workflow"), { recursive: true })
  const src = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "files")
  if (goMode) {
    await mkdir(path.join(work, "router"), { recursive: true })
    await mkdir(path.join(work, "lib"), { recursive: true })
    await copyFile(path.join(src, "plugins", "parallel-model-routing.js"), path.join(work, "router", "parallel-model-routing.js"))
    await copyFile(path.join(src, "lib", "quota-failure.mjs"), path.join(work, "lib", "quota-failure.mjs"))
    await copyFile(path.join(src, "lib", "go-usage.mjs"), path.join(work, "lib", "go-usage.mjs"))
  } else {
    await copyFile(path.join(src, "plugins", "parallel-model-routing.js"), path.join(configRoot, "plugins", "parallel-model-routing.js"))
  }
  await copyFile(path.join(src, "plugins", "subagent-guard.js"), path.join(configRoot, "plugins", "subagent-guard.js"))
  await copyFile(path.join(src, "lib", "quota-failure.mjs"), path.join(configRoot, "lib", "quota-failure.mjs"))
  await copyFile(path.join(src, "lib", "go-usage.mjs"), path.join(configRoot, "lib", "go-usage.mjs"))
  await writeFile(path.join(home, ".config", "opencode-parallel-workflow", "model-routing.json"), JSON.stringify({
    modelRouting: { enabled: true, strategy: "first-available", fallback: "inherit", preferredModels: [
      { model: primaryProvider + "/primary-model", variant: "high" }, { model: "mock-fallback/fallback-model", variant: "high" },
    ] },
  }))
}
await writeFile(path.join(home, ".config", "opencode", "opencode.json"), JSON.stringify({
  $schema: "https://opencode.ai/config.json",
  plugins: [plugin],
  ...(realPlugin ? { agents: { orchestrator: { mode: "primary", permissions: [{ action: "*", resource: "*", effect: "deny" }, { action: "subagent", resource: "*", effect: "allow" }] } } } : {}),
  providers: {
    [primaryProvider]: provider("primary", "primary-model"),
    "mock-fallback": provider("fallback", "fallback-model"),
  },
}))
const socket = netServer()
await new Promise(resolve => socket.listen(0, "127.0.0.1", resolve))
const port = socket.address().port
await new Promise(resolve => socket.close(resolve))
const env = {
  HOME: home, XDG_CONFIG_HOME: path.join(home, ".config"),
  XDG_DATA_HOME: path.join(home, ".local", "share"),
  XDG_STATE_HOME: path.join(home, ".local", "state"),
  XDG_CACHE_HOME: path.join(home, ".cache"), PATH: process.env.PATH,
  MOCK_API_KEY: "test-only", OPENCODE_PASSWORD: "isolated-test", NO_COLOR: "1",
}
const server = spawn(process.env.OPENCODE_BIN || "opencode", ["serve", "--hostname", "127.0.0.1", "--port", String(port)], { cwd: work, env, stdio: "ignore" })
const auth = "Basic " + Buffer.from("opencode:isolated-test").toString("base64")
async function api(route, method = "GET", data) {
  const response = await fetch(`http://127.0.0.1:${port}${route}`, {
    method, headers: { authorization: auth, "content-type": "application/json" },
    ...(data === undefined ? {} : { body: JSON.stringify(data) }),
  })
  const text = await response.text()
  if (!response.ok) throw Error(`${route}: ${response.status} ${text.slice(0, 500)}`)
  return text ? JSON.parse(text) : null
}
try {
  let ready = false
  for (let i = 0; i < 80; i++) {
    try { await api("/api/info"); ready = true; break } catch { await delay(100) }
  }
  if (!ready) throw Error("isolated server did not start")
  const parent = (await api("/api/session", "POST", { title: "test parent", agent: realPlugin ? "orchestrator" : "build", model: { providerID: "mock-fallback", id: "fallback-model" } })).data
  if (process.env.RUN_ORCHESTRATOR === "1") {
    if (startLimited) {
      let ready = false
      for (let i = 0; i < 20; i++) {
        try {
          const agent = await api("/api/agent/general")
          if (agent.data?.model?.providerID === "mock-fallback" && agent.data?.model?.variant === "high") { ready = true; break }
        } catch {}
        await delay(50)
      }
      if (!ready) throw Error("Limited-start fallback agent did not become ready")
    }
    await api(`/api/session/${parent.id}/prompt`, "POST", { text: "Use a subagent to perform the original task. If it fails due to credits, resume the same child." })
    let events = []
    for (let i = 0; i < 160; i++) {
      events = (await readFile(log, "utf8")).trim().split("\n").filter(Boolean).map(JSON.parse)
      if ((startLimited || events.some(e => realPlugin ? e.type === "session.model.selected" : e.kind === "switch-ok")) &&
          events.some(e => e.type === "session.execution.succeeded" && e.data?.sessionID !== parent.id)) break
      await delay(100)
    }
    await delay(500)
    const messages = await api(`/api/session/${parent.id}/message?limit=100`)
    const children = await api(`/api/session?parentID=${parent.id}`)
    const general = realPlugin ? await api("/api/agent/general") : null
    let restoredAgent = null
    let restoredChild = null
    if (goMode) {
      await delay(3500)
      restoredAgent = await api("/api/agent/general")
      await api(`/api/session/${parent.id}/prompt`, "POST", { text: "Resume the same child after the allowance reset." })
      const firstChildID = children.data[0]?.id
      for (let i = 0; i < 100; i++) {
        const fresh = await api(`/api/session/${firstChildID}`)
        if (fresh.data?.model?.providerID === "opencode-go" &&
            requests.filter(r => r.path.startsWith("/primary/")).length >= (startLimited ? 1 : 2)) { restoredChild = fresh; break }
        await delay(100)
      }
    }
    console.log(JSON.stringify({ root, parentID:parent.id, events, messages, children, general, restoredAgent, restoredChild, requests: requests.map(r => ({path:r.path,model:r.model,messages:r.messages})) }, null, 2))
    const calls = messages.data.flatMap(m => m.content ?? []).filter(c => c.type === "tool" && c.name === "subagent")
    const childIDs = children.data.map(c => c.id)
    if (childIDs.length !== 1 || calls.filter(c => c.state?.input?.sessionID === childIDs[0]).length !== (startLimited ? 0 : 1) ||
        (!startLimited && !events.some(e => realPlugin ? e.type === "session.model.selected" && e.data?.sessionID === childIDs[0] : e.kind === "switch-ok" && e.sessionID === childIDs[0])) ||
        (goMode && !startLimited && !events.some(e => e.type === "session.execution.failed" && e.data?.sessionID === childIDs[0] && e.data?.error?.type === "provider.go-limit")) ||
        !events.some(e => e.type === "session.execution.succeeded" && e.data?.sessionID === childIDs[0]) ||
        (realPlugin && (general?.data?.model?.providerID !== "mock-fallback" || general?.data?.model?.variant !== "high" || children.data[0].model?.variant !== "high")) ||
        (goMode && (restoredAgent?.data?.model?.providerID !== "opencode-go" || restoredAgent?.data?.model?.variant !== "high")) ||
        (goMode && (restoredChild?.data?.model?.providerID !== "opencode-go" || restoredChild?.data?.model?.variant !== "high")) ||
        !requests.some(r => r.path.startsWith("/fallback/") && JSON.stringify(r.messages).includes("Perform the original task."))) {
      throw Error("Orchestrator-driven child recovery or exactly-one constraints were not verified")
    }
  } else if (process.env.INSPECT_TOOLS === "1") {
    await api(`/api/session/${parent.id}/prompt`, "POST", { text: "Use a subagent to perform a task." })
    await delay(1200)
    console.log(JSON.stringify(requests.map(r => r.tools), null, 2))
    process.exitCode = 0
  } else {
  const child = (await api("/api/session", "POST", { parentID: parent.id, title: "test child", agent: "general", model: { providerID: "mock-primary", id: "primary-model" } })).data
  await api(`/api/session/${child.id}/prompt`, "POST", { text: "Perform the original task." })
  let events = []
  if (mode === "parent-controlled") {
    let delivered = false
    for (let i = 0; i < 150; i++) {
      events = (await readFile(log, "utf8")).trim().split("\n").filter(Boolean).map(JSON.parse)
      if (events.some(e => e.type === "session.inbox.delivered" && e.data?.sessionID === parent.id)) {
        delivered = true
        break
      }
      await delay(100)
    }
    if (!delivered) throw Error("parent did not receive failure")
    // Test driver stands in for the parent making one recovery decision.
    await api(`/api/session/${child.id}/model`, "POST", { model: { providerID: "mock-fallback", id: "fallback-model" } })
    await api(`/api/session/${child.id}/prompt`, "POST", { text: "Continue the prior task; do not repeat completed actions." })
  }
  for (let i = 0; i < 150; i++) {
    events = (await readFile(log, "utf8")).trim().split("\n").filter(Boolean).map(JSON.parse)
    if (events.some(e => e.type === "session.execution.succeeded" && e.data?.sessionID === child.id) || events.some(e => e.kind === "recovery-error")) break
    await delay(100)
  }
  // Allow the parent's background-result message to settle in this sandbox.
  await delay(500)
  const parentMessages = await api(`/api/session/${parent.id}/message?limit=100`)
  const childMessages = await api(`/api/session/${child.id}/message?limit=100`)
  const relevant = events.filter(e => e.data?.sessionID === parent.id || e.data?.sessionID === child.id || e.sessionID === child.id)
  const parentContent = JSON.stringify(parentMessages)
  const states = parentMessages.data.filter(m => m.type === "synthetic" && m.metadata?.childID === child.id).map(m => m.metadata.state)
  const resumed = relevant.some(e => e.type === "session.execution.succeeded" && e.data?.sessionID === child.id)
  console.log(JSON.stringify({
    mode, root, parentID: parent.id, childID: child.id,
    recovered: resumed,
    events: relevant,
    parentHasBackgroundResult: parentContent.includes("background-result"),
    parentMessages,
    childHasOriginalPrompt: JSON.stringify(childMessages).includes("Perform the original task."),
    requestSummary: requests.map(r => ({path:r.path, model:r.model, containsOriginal:JSON.stringify(r.messages).includes("Perform the original task.")})),
  }, null, 2))
  if (!resumed || !states.includes("error") || !states.includes("completed") ||
      !requests.some(r => r.path.startsWith("/fallback/") && JSON.stringify(r.messages).includes("Perform the original task."))) {
    throw Error("Expected failure, resumed child, and both parent notifications were not observed")
  }
  }
} finally {
  server.kill("SIGTERM")
  await new Promise(resolve => server.once("close", resolve))
  await new Promise(resolve => mock.close(resolve))
}
