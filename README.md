# OpenCode parallel workflow

An orchestrator for [OpenCode](https://opencode.ai) 2.x. It splits a request into independent tasks, has subagents implement them at the same time in separate git worktrees, then combines the results, runs your tests on the combined change, and applies it only if they pass.

The installer backs up your whole global OpenCode config first, and the uninstaller puts that backup back.

## How it works

The default agent becomes `orchestrator`. It never touches files itself; it hands every step to one of five subagents:

| Agent | Does |
| --- | --- |
| **Explore** | Read-only lookups and investigation |
| **General** | Git, worktrees, integration, running commands and scripts |
| **Implementer** | Source and test changes, with focused tests |
| **Reviewer** | Checks finished work against your request's requirements; read-only |
| **Scribe** | Worklog, changelog and status entries, review pages and handoffs, from facts it is given; never code |

A small change goes to a single Implementer in your checkout. For a larger change with independent parts:

1. **Split.** The orchestrator first writes the shared contract (signatures, record fields, enums, ranges), then splits the work by feature into tasks of similar size that own distinct files. The contract goes into every prompt that implements or uses it, so the tasks run at the same time, including data, fixtures and docs written against it.
2. **Prepare.** `opencode-parallel prepare` creates one branch and worktree per task, outside your project (`../.opencode-worktrees/`). Each worktree gets your checkout's installed `node_modules` and Python virtualenv (such as `.venv`) as links, so tests run without installing anything and still run the worktree's own code. If your checkout has uncommitted changes, it prepares nothing. The orchestrator then asks you, before any work starts, whether to commit them, stash them until the run is done, or continue without them.
3. **Implement.** All Implementers run in parallel. Each one works only in its own worktree, runs its focused tests and the combined checks, and commits. A Reviewer checks each finished task against its requirements as soon as it reports, and a later look continues the same Reviewer.
4. **Integrate.** `opencode-parallel integrate` cherry-picks every task's commits into an integration worktree and runs the combined test commands there. Only if they pass does it fast-forward your checkout.
5. **Fix.** A failing test, a conflict or a missed requirement goes to one Implementer in the integration worktree, then integration runs again.
6. **Record and restore.** A Scribe drafts your project's records (worklog, changelog or status entries, review packages) while the tasks run, and after the apply fills in the commit SHAs and test results. Parallel tasks never append to those files, so they cannot conflict on them. If your changes were stashed, the orchestrator asks whether to restore them now or keep them stashed. If a restore conflicts with the applied change, the conflict markers are left for you to resolve and the stash is kept.
7. **Clean up.** When the run is over (reviewed, applied and recorded), its task and integration worktrees are removed, along with the branches whose commits landed. `prepare` also removes worktrees from earlier runs once they landed and sat idle for 2 hours; ones that never landed go after 7 days, and their branches are kept. `opencode-parallel prune PROJECT --dry-run` shows what would go, and `OPENCODE_AUTO_PRUNE=0` turns the automatic cleanup off.

Safety rules:

- Nothing is ever pushed, reset, cleaned or force-updated. Your changes are stashed only if you choose that.
- Git refuses to overwrite your uncommitted or untracked files in the checkout.
- A worktree with uncommitted or untracked work, a running process, or a Git operation in progress is never removed.
- Integration fails if the combined change deletes most of an existing file (for example, a README rewritten instead of extended). Lines the same change moves to another file do not count as deleted.
- Each integration is named after its tasks, and one left by an earlier run is never reused, so its old history is never replayed into your checkout.
- Implementers and the Scribe cannot push, merge, reset, clean or create worktrees. The Scribe edits only `.md`, `.html` and `.txt` files.
- Every test command goes through `opencode-bounded`. It stops a command that prints nothing and uses no CPU for 2 minutes, or runs 10 minutes in total, and kills everything that command started. A hanging test cannot stall the run, and a long silent computation is not mistaken for one.

The `subagent-guard` plugin refuses orchestrator calls that would waste a round trip:

- re-prompting a child that is still running
- empty or duplicate launches, and launches that only stop or wait for another child, or that speak to a new child as if it had an earlier task (no launch can stop, cancel, or wait for another child). The refusal names the children still running, or says none is
- a second Implementer on the same worktree
- integrating while a task is still being written
- an Implementer running tests outside `opencode-bounded`
- a question to you whose options name no outcome (Continue, Pause, Yes), that offers to wait for a running child or asks you to acknowledge a status (Continue waiting, Understood), or that only reports it is waiting ("I'm waiting for the ZIP", "the run is still active"): questions are only for decisions the orchestrator cannot make, and a child's result arrives without one

A call refused while one of the orchestrator's children is running is held until a child finishes (at most 10 minutes; set `OPENCODE_GUARD_HOLD_MINUTES` to change it), so the refusal arrives with that child's result instead of prompting another try seconds later.

It also shortens a subagent's search result over 30,000 characters and says how to see the rest, so one broad search cannot fill a subagent's context.

New installs enable model routing by default. When it is on, the five subagents use one resolved shared model in every OpenCode session — plain `opencode` runs and the shared background service included — while the Orchestrator keeps the model and reasoning variant you select in OpenCode.

## Subagent model routing

Model routing is deterministic and enabled by default for new installs. When it is on, Explore, General, Implementer, Reviewer and Scribe share one resolved model chosen from a preference list. The Orchestrator keeps whichever model and reasoning variant you select in OpenCode, the Build agent and all other agents are untouched, and delegation, worktrees and permissions do not change. There is no role-specific model selection, no LLM-based routing and no task classification.

A server plugin (`plugins/parallel-model-routing.js`) applies the resolved model inside every OpenCode server, so all sessions — including plain `opencode` and the shared background `serve --service` server — get it without launching through a wrapper. It re-resolves on plugin load/reload, on model/provider update events and after Go usage checks, following the first-available chain `opencode-go/deepseek-v4.1-flash` → `openai/gpt-6-luna` → native inheritance. `scripts/opencode-parallel-launch` keeps its process-scoped environment-overlay behavior; the server plugin makes the final runtime selection.

The installer creates a workflow-owned config at `${XDG_CONFIG_HOME:-$HOME/.config}/opencode-parallel-workflow/model-routing.json` with routing enabled. Existing installs keep their current config: upgrading from 1.4.0 leaves a disabled config disabled, and you can enable it by setting `"enabled": true` or running `install.sh --enable-model-routing`. Reinstalling or upgrading keeps an existing routing config and never overwrites your preferences. Uninstall restores the OpenCode config directory backup as before (removing the plugin with the rest of the installed files) and leaves the routing config file in place; delete that file if you do not want it kept.

The suggested default preference order uses exact model identifiers and variant lists checked against OpenCode 2.6.4's catalog and interfaces:

1. `opencode-go/deepseek-v4.1-flash` — DeepSeek V4.1 Flash 1214, variant `high` (catalog name `DeepSeek V4.1 Flash 1214`; exposed variants low/high/max).
2. `openai/gpt-6-luna` — GPT-6 Luna, variant `high` (exposed variants none/low/medium/high/xhigh/max).
3. Fallback: native inheritance (`"fallback": "inherit"`), where the subagents use OpenCode's normal effective model.

The config schema:

```json
{
  "modelRouting": {
    "enabled": true,
    "strategy": "first-available",
    "preferredModels": [
      { "model": "opencode-go/deepseek-v4.1-flash", "variant": "high" },
      { "model": "openai/gpt-6-luna", "variant": "high" }
    ],
    "fallback": "inherit"
  }
}
```

Routing is on by default for new installs; enable an existing disabled config by setting `"enabled": true` or by running `install.sh --enable-model-routing`. Model identifiers must be exact `provider/model` IDs; the list is provider-agnostic, and you can reorder it or supply other exact IDs. `variant` is optional per entry; when specified it must exactly match an exposed model variant, and when omitted no explicit variant is requested (the model's/OpenCode's default handling applies). The recommended default entries above set `"variant": "high"` explicitly. There is no fuzzy matching: unknown or unsupported candidates are skipped with diagnostics. A malformed config produces an actionable error and the launcher exits 1; the server plugin is a no-op (native inheritance) when the config is missing, malformed or disabled. The only supported `strategy` is `first-available` and the only `fallback` is `inherit`. The routing config stores no credentials or tokens.

When Go is in the configured preference list, the plugin checks the connected account's Go allowance before selecting it, then rechecks approximately every five minutes. If any rolling, weekly or monthly meter is limited—or its status cannot be verified—it skips Go and selects the next eligible configured provider. A terminal `provider.go-limit` error also switches the affected account's locations in that server to the next candidate. Once a usage check confirms all three Go meters are available again, Go becomes eligible for **new** subagents. On a subsequent orchestrator follow-up, an idle existing child already using a configured preference is switched to the then-selected model. Explicit tool model overrides and children using a model outside the preference list are preserved.

The usage check uses the active OpenCode account's credential in memory to query the OpenCode Go usage endpoint. It does not persist or log credentials and does not run paid inference. Unavailable credentials, unsupported custom Console endpoints, malformed responses and network errors fail safe to the next candidate. If no fallback is eligible, native inheritance still applies, but a configured Go model is blocked from dispatch while its allowance is limited or unverified—even when inherited or explicitly requested. This is conservative: Go's optional **Use balance** feature may allow requests even when an allowance meter is limited, but the workflow still chooses the fallback. Separately, explicitly recognized non-Go credit-exhaustion errors use the existing 30-minute per-location cooldown.

The parent receives the original failure and later the resumed result; the plugin does not launch a competing retry. The orchestrator is a model and may not choose to resume the child; inspect recorded work and avoid repeating uncertain side effects. Generic rate limits, context limits, unrecognized errors and outages are not automatic credit failures. The `opencode-parallel-routing` CLI is catalog-only: it does **not** report the live Go usage decision. Check the effective agent model in the active server as well. Switching providers may incur charges.

Launching through the workflow launcher also applies the same routing to that process through a process-scoped overlay:

```sh
~/.config/opencode/scripts/opencode-parallel-launch [normal opencode args...]
```

On each launch, when routing is enabled, the resolver reads the settled effective model list from `opencode models --standalone`, then polls a private temporary `opencode serve` through its `/api/model` and `/api/provider` APIs until the catalog matches that effective model set and remains stable; an early partial catalog is never accepted. No inference requests or paid API checks are made and no network quota is checked; the model catalog is fetched with discovery disabled. The resolver checks exact model presence, model and provider availability and disabled state, and exact variant support, then chooses the first eligible candidate.

Routing is applied only to that process through an `OPENCODE_CONFIG_CONTENT` overlay containing `agents.{explore,general,implementer,reviewer,scribe}.model` in object form (`{providerID, model, variant}`). The overlay merges with any existing `OPENCODE_CONFIG_CONTENT` and preserves unrelated settings. It never modifies your global `opencode.json`, project files or agent prompts. The launcher then execs the real `opencode` binary (skipping itself if PATH resolves to the launcher). For client commands that accept it (the root TUI, `run`, `mini`, `api`, `debug agents` and `debug config`), when the overlay is applied it prepends `--standalone` as the first argument so OpenCode spawns a private per-launch server that inherits the overlay, instead of reusing the shared background service that ignores client environment overlays. All other user arguments keep their order and values, and cwd, environment, terminal, exit status and signals are preserved. If your arguments already contain `--standalone` before `--`, no duplicate is added. Commands that reject `--standalone` (such as `serve`, `service`, `debug paths`, `debug heap-dump`, `upgrade`, `auth`, `models`, `session`, `mcp` and `plugin`) are run without injection; `serve` reads the overlay environment directly. If your arguments contain `--server` (or `--server=URL`) before `--`, model routing cannot apply to that external server, so the launcher prints a warning and starts OpenCode with your original environment and arguments unchanged, preserving any existing `OPENCODE_CONFIG_CONTENT` byte for byte. When fallback or inheritance applies, the environment and arguments are left untouched. Simultaneous launches are independent, and there are no persistent workflow model overrides. If an existing `OPENCODE_CONFIG_CONTENT` is malformed, the launcher warns and starts with the original environment unchanged, adding no routing overlay or `--standalone`. If discovery fails or returns insufficient information, the launcher fails safely to native inheritance with a diagnostic and injects no invalid model reference.

Eligibility is based on effective discovery evidence: the model appears in the effective model list, is enabled, its provider is available, the requested variant is supported, and it is not disabled. Catalog presence, presence in the effective list, authenticated providers, actual execution and remaining subscription quota are different things; the resolver does not run paid inference to prove a model is executable or has quota. A model in the catalog or effective list does not guarantee execution or remaining quota. Routing never silently downgrades High to another variant. The server plugin's narrowly scoped, parent-controlled credit-exhaustion recovery is described above; the launcher resolver alone does not handle inference errors.

To inspect routing without launching OpenCode:

```sh
~/.config/opencode/scripts/opencode-parallel-routing [--json] [--config PATH]
```

It reports the configured preference order, each candidate's eligibility and reason, the selected model, the requested variant, discovery and model counts, and any fallback reason, without exposing secrets. It exits 0 for a completed diagnostic (including disabled routing or fallback), 1 for a malformed config and 2 for a usage error.

### Session continuity

Existing Implementer and Reviewer sessions are still reused by the workflow; no replacement sessions are created to change models. OpenCode 2.6.4 stores each child subagent session's own `agent` and `model` (including variant) when the session is created. Continuing an existing session or child keeps its stored model and variant where OpenCode supports it rather than re-reading the current agent config. If a stored model is unavailable, OpenCode reports a model-unavailable error instead of silently falling back; if a session has no stored model, continuation reads the current effective agent config and model. Changing preferred models affects new launches and new child sessions, not already-stored session models.

### Model routing troubleshooting

- Routing is enabled by default for new installs; existing configs keep their value. To turn it off, set `"enabled": false`.
- The server plugin applies the resolved model to all sessions (including the shared background service); restart OpenCode (`opencode service restart` if the background service is running) after editing the config to reload it immediately. It also re-resolves on model/provider update events.
- Run `opencode-parallel-routing` to see the configured order, each candidate's eligibility or reason, the selected model and variant, discovery counts, and the fallback reason.
- If discovery is unavailable, for example on an older OpenCode version, the launcher falls back safely to native inheritance with a diagnostic. The recommended model identifiers and variant lists were checked against OpenCode 2.6.4's catalog and interfaces. Live non-inference checks against OpenCode 2.6.4 confirmed that `debug agents` through the launcher receives the routed subagent models via `--standalone` auto-injection, that non-injectable commands such as `debug paths` start without an unrecognized flag, and that `run --help` works; actual model execution and quota are not checked without inference.
- Running through `opencode-parallel-launch` with `--server URL` or `--server=URL` warns that model routing cannot apply and launches with your original environment unchanged, because an already-running external server cannot receive this client's environment overlay.
- Routing injection adds `--standalone` only for commands that accept it and only when it is not already present before `--`; commands that reject the flag (such as `debug paths`, `upgrade`, `service`, `auth`, `models` and `session`) are left without it.
- A malformed config gives an actionable error and exit status 1; fix the config file or the path passed to `--config PATH`.
- If `OPENCODE_CONFIG_CONTENT` is already set but malformed, the launcher warns and launches with your original environment unchanged, without a routing overlay.
- A model can be present in discovery but still not executable or out of quota; routing does not check paid inference or remaining subscription quota. Only explicitly recognized terminal credit-exhaustion errors trigger the parent-controlled recovery described above; generic rate limits and network errors do not.
- To turn routing off, set `"enabled": false` in the routing config. To remove the routing config, delete `${XDG_CONFIG_HOME:-$HOME/.config}/opencode-parallel-workflow/model-routing.json`.
- Upgrades preserve your routing preferences. Uninstall restores the OpenCode config directory backup and leaves the routing config file in place; delete that file if you do not want it kept.

## Compaction on large-window models

OpenCode compacts a session when a request nears the model's input limit minus a 15% reserve, so a 1M-token model carries up to 850k before it compacts, and every later step pays for that context again. `install.sh --compact-large-models` sets `compaction.buffer` to 750000 in your OpenCode config, unless you already set one:

- A model with a 1M limit compacts near 250k.
- Models with a limit of 750k or less keep OpenCode's default.
- A limit just above 750k compacts very early (limit minus 750k), so check your models before enabling it.

It is off by default, and a later install without the flag leaves it in place. To undo it, remove `compaction.buffer`. Compaction summarises older history, so an agent may have to read something again. Savings have not been measured.

## Usage report

`scripts/opencode-parallel-usage` reports what your sessions used: steps, uncached, cached and output tokens, estimated cost, cache misses on large contexts, compactions and guard refusals, by role, model and parent session.

```sh
~/.config/opencode/scripts/opencode-parallel-usage [--days N] [--json | --csv]
```

It reads OpenCode's database read-only, runs no inference and stores nothing, so there is nothing to disable or clean up. Its output holds session and project identifiers and counts, never prompts, titles, paths or tool inputs.

- The window (30 days by default, `--days 0` for all) applies to when each step ran.
- Cost is an estimate from the list prices in OpenCode's model catalog, including fast modes but without tiered pricing. Steps on models the catalog does not price are counted separately.
- Compaction calls count toward tokens and cost, not steps.
- "cold" counts steps after a session's first that read over 50,000 uncached tokens and more than they read from cache.
- A step records only its latest retry, so retried attempts are undercounted and carry no tokens. Subscription allowance and provider request identifiers are not in the database.

## Requirements

- OpenCode 2.x
- git, bash, and Python 3.9 or newer
- Linux or macOS

## Install

Download `opencode-parallel-workflow-v1.4.3.zip` from [Releases](../../releases), then:

```sh
unzip opencode-parallel-workflow-v1.4.3.zip
cd opencode-parallel-workflow
./install.sh
```

The installer shows what it will change and asks before it changes anything. Pass `--yes` to skip the question. New installs write the routing config with routing enabled; pass `--enable-model-routing` to enable an existing disabled config. OpenCode watches plugin and configuration files; use `/reload` if a full reload is needed.

Upgrading from 1.4.0: run the new `install.sh`. The installer keeps the existing backup and preserves any existing routing config; enable a previously disabled config with `--enable-model-routing` or by setting `"enabled": true`.

What the installer does to `~/.config/opencode` (or `$XDG_CONFIG_HOME/opencode`):

- **Backs it up.** The first install copies the whole directory to `~/.local/share/opencode-parallel-workflow/backup/`. Running the installer again, for example to upgrade, refreshes the workflow files and keeps that first backup.
- **Adds files:** `agents/orchestrator.md`, `agents/implementer.md`, `agents/reviewer.md`, `agents/scribe.md`, `plugins/subagent-guard.js`, `plugins/parallel-model-routing.js`, `scripts/opencode-parallel`, `scripts/opencode-bounded`, `lib/model_routing.py`, `lib/quota-failure.mjs`, `lib/go-usage.mjs`, `scripts/opencode-parallel-launch`, `scripts/opencode-parallel-routing`, `scripts/opencode-parallel-usage` and `lib/usage_report.py`.
- **Creates the routing config** at `${XDG_CONFIG_HOME:-$HOME/.config}/opencode-parallel-workflow/model-routing.json`, with routing enabled by default for new installs; `--enable-model-routing` sets `"enabled": true` on an existing config. An existing routing config is preserved on reinstall or upgrade. Uninstall leaves this file in place.
- **Adds a section to `AGENTS.md`**, between `opencode-parallel-workflow` markers. The rest of the file is kept. Among its rules: subagents skip a project's per-session routines (a start-of-session briefing, reading a roadmap or worklog), because the orchestrator's request already carries what they need; they still follow the project's coding, testing and Git rules.
- **Edits `opencode.json` or `opencode.jsonc`:**
  - sets `default_agent` to `orchestrator`
  - defines the `orchestrator`, `implementer`, `reviewer` and `scribe` agents
  - stops `build`, `general` and `explore` from starting subagents, and stops `explore` from editing files
  - lets the orchestrator ask you questions through OpenCode's question tool, and stops `general` and `explore` from asking you directly, so only the orchestrator asks you anything

  Your existing `opencode.json` provider, model, agent, plugin, MCP and permission settings stay as they are; no agent model keys are written into it. Agents written in the older `agent` format get the new rules in that same format. Comments in a `.jsonc` file are not kept in the edited file; the original is in the backup.

## Uninstall

```sh
~/.local/share/opencode-parallel-workflow/uninstall.sh
```

This restores the backup, so your config is exactly what it was before the first install. The config as it is at uninstall time, including anything you changed after installing, is moved to `~/.local/share/opencode-parallel-workflow/config-before-uninstall-DATE/`, not deleted. The routing config at `${XDG_CONFIG_HOME:-$HOME/.config}/opencode-parallel-workflow/model-routing.json` is left in place; delete it if you do not want it kept. Restart OpenCode afterwards.

## Tests

`tests/install-test.sh` installs, reinstalls and uninstalls into temporary home directories and checks that the original config comes back byte for byte. Its cases cover:

- no existing config
- a v2 `opencode.json` with your own agents and files
- a v1-format `opencode.jsonc` with comments
- a symlinked config directory
- a custom `XDG_CONFIG_HOME`
- a config file that cannot be parsed
- routing config creation with routing enabled by default
- enabling routing with `--enable-model-routing`
- preserving an existing routing config on reinstall and upgrade
- leaving the routing config in place on uninstall

It never touches your real config.

```sh
tests/install-test.sh
```

Unit tests for model routing live in `tests/test_model_routing.py`:

```sh
python3 -I tests/test_model_routing.py
python3 -I tests/test_usage_report.py
python3 -I tests/test_bench.py     # benchmark tasks check what they claim
```

Credit-recovery unit tests and an isolated OpenCode integration test (requires
Node.js and OpenCode 2.6.4; uses only a loopback mock provider):

```sh
node --test tests/go-usage.test.mjs tests/quota-failure.test.mjs tests/quota-plugin.test.mjs
node tests/quota-integration.mjs
OPW_TEST_GO_LIMIT=1 node tests/quota-integration.mjs
```

## License

MIT
