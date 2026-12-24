# Changelog

## 1.5.0 (2026-12-24)

- New: `scripts/opencode-parallel-usage` reports tokens, estimated cost, cache misses on large contexts, compactions and guard refusals by role, model and parent session. It reads OpenCode's database read-only and runs no inference.
- New, opt-in: `install.sh --compact-large-models` makes models with a 1M-token input limit compact near 250k instead of 850k. Savings are not measured.
- Changed: agents are asked to make independent tool calls together. In three runs of each benchmark task on DeepSeek V4.1 Flash High, all 18 runs passed on both versions; requests went from 363 to 314 in total and estimated cost from $0.18 to $0.16. Tool calls per request barely moved (0.96 to 1.01) and run-to-run spread was large, so this does not show that the instruction caused the drop.
- New: benchmark tasks and a runner with a cost limit in `bench/`.
- Known: the orchestrator prompt is over its 1,500-word target (since 1.4.2).
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.4.3 (2026-12-20)

- Fixed OpenCode Go weekly, rolling and monthly usage-limit failures (`provider.go-limit`). Routing now checks the connected Go account's usage before selecting Go, fails safely to the next preference if a meter is limited or unknown, and rechecks approximately every five minutes without paid inference. Once all Go meters report available, new subagents select Go again. A later follow-up to an idle child using one of the configured preferences also updates that child's selected model; explicit model overrides and unrelated models are preserved.
- Changed the suggested fallback for new installs to `openai/gpt-6-luna` high. Existing routing configurations are preserved exactly; upgrading a Luna-only configuration does **not** automatically re-enable Go.
- The usage check requires a supported OpenCode connection and does not assume that a listed model has usable allowance. It remains conservative when optional Use balance is enabled. The routing CLI remains catalog-only; see the README for scope, failure and cost limitations.
- Tested with the original structured `GoUsageLimitError` shape, simulated allowance reset, the existing guard, and local mock providers; no paid inference was used for the integration test.

## 1.4.2 (2026-12-20)

- Added conservative subagent credit-exhaustion recovery. A terminal, explicitly recognized credit failure temporarily skips that provider in the affected server location for 30 minutes. On an orchestrator follow-up to the same child, the plugin verifies ownership and switches that child to the next eligible configured provider. The orchestrator handles the error and decides whether to resume; the plugin never launches a competing retry.
- This is not general runtime failover. Generic rate limits, context overflow and unrecognized errors do not trigger it. The cooldown is in memory per server location and resets on reload; no quota check is performed and fallback availability is not guaranteed. The catalog-only routing diagnostic does not report runtime cooldowns. Fallback providers may charge.
- Added isolated unit and OpenCode integration tests, including the existing subagent guard and a local mock 402 provider; no paid inference is used.

## 1.4.1 (2026-12-20)

- Fixed: model routing is no longer limited to processes started through `scripts/opencode-parallel-launch`. A new server plugin, `plugins/parallel-model-routing.js`, applies the resolved model inside every OpenCode server, so all sessions — including plain `opencode` and the shared background `serve --service` server — route the five subagents by default without an environment overlay or static config pins. The plugin applies the model only to Explore, General, Implementer, Reviewer and Scribe; the Orchestrator keeps the model and reasoning variant you select in OpenCode, and the Build agent and all other agents are untouched.
- The plugin resolves the first-available chain (`opencode-go/deepseek-v4.1-flash` → `openai/gpt-6-luna-fast` → native inheritance) from `${XDG_CONFIG_HOME:-$HOME/.config}/opencode-parallel-workflow/model-routing.json`, and re-resolves on plugin load/reload and on model/provider update events (reloading agents only when the selected model changes). A missing, malformed or disabled config leaves the plugin as a pure no-op with native inheritance.
- Changed: the default routing config now ships with `"enabled": true`, so new installs route by default. Reinstalling or upgrading preserves an existing routing config unchanged, including a disabled one; enable it with `"enabled": true` or `install.sh --enable-model-routing`. The preferred model order, variants and fallback are unchanged.
- Unchanged: `scripts/opencode-parallel-launch` keeps its process-scoped `OPENCODE_CONFIG_CONTENT` overlay and `--standalone` behavior; it applies the same resolved model to the process it launches.
- Installer/upgrade/uninstall: the installer adds `plugins/parallel-model-routing.js` to the OpenCode config directory; uninstall restores the config backup as before, removing the plugin with the other installed files, and leaves the routing config file in place.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.4.0 (2026-12-19)

- New: optional, deterministic, pre-launch subagent model routing. When enabled and OpenCode is launched through the workflow launcher, Explore, General, Implementer, Reviewer and Scribe share one resolved model; the Orchestrator keeps the model and reasoning variant you select in OpenCode, and the Build agent and all other agents are untouched. There is no role-specific model selection, runtime switching, LLM-based routing, task classification, or change to delegation, worktrees or permissions.
- Routing is opt-in and off by default, so existing installs behave as in 1.3.5 unless enabled. The installer creates a workflow-owned config at `${XDG_CONFIG_HOME:-$HOME/.config}/opencode-parallel-workflow/model-routing.json`, or you can enable it with `install.sh --enable-model-routing`. The suggested default order is `opencode-go/deepseek-v4.1-flash` (variant `high`) then `openai/gpt-6-luna-fast` (variant `high`), falling back to `inherit`. Identifiers must be exact `provider/model` IDs; you can reorder the list or supply other IDs, and `variant` is optional per entry; when specified it must exactly match an exposed model variant, and when omitted no explicit variant is requested (OpenCode's default handling applies). The suggested defaults set `"variant": "high"` explicitly. There is no fuzzy matching; unknown or unsupported candidates are skipped with diagnostics, and a malformed config gives an actionable error and launcher exit status 1. The config stores no credentials or tokens.
- New: `scripts/opencode-parallel-launch`, which forwards normal OpenCode arguments and execs the real `opencode`. On each launch, when routing is enabled, the resolver discovers effective models through a private temporary `opencode serve` (`/api/model` and `/api/provider`) with no inference or paid API checks and no network quota checks, then checks exact model presence, model and provider availability and disabled state, and exact variant support. It applies the result through a process-scoped `OPENCODE_CONFIG_CONTENT` overlay for the five agents' `model` entries in object form, merging with any existing overlay and preserving unrelated settings. When the overlay is applied for a command that accepts `--standalone` (root TUI, `run`, `mini`, `api`, `debug agents`, `debug config`), the launcher prepends `--standalone` so a private per-launch server inherits the overlay instead of the shared background service ignoring the client's environment; it does not duplicate an existing `--standalone`, does not inject for commands that reject the flag, applies the overlay directly for `serve`, and for `--server`/`--server=URL` warns and launches with the original environment and arguments unchanged. It does not modify your global `opencode.json`, project files or agent prompts. Fallback, inheritance and malformed existing content leave the environment and arguments untouched; simultaneous launches are independent and cwd, environment, terminal, exit status and signals are preserved. No persistent workflow model overrides are written.
- New: `scripts/opencode-parallel-routing [--json] [--config PATH]`, a diagnostic command reporting the configured preference order, per-candidate eligibility and reason, selected model, requested variant, discovery and model counts, and fallback reason without exposing secrets. It exits 0 for a completed diagnostic (including disabled routing or fallback), 1 for malformed config and 2 for a usage error, with the resolver in `lib/model_routing.py`.
- Changed: routing uses effective discovery evidence and does not run paid inference to prove a model is executable or has remaining quota; catalog or effective-list presence does not guarantee execution or quota. It never silently downgrades High to another variant, substitutes another model from the same provider, or switches providers during an active session due to rate limits, quota, network or inference errors. If discovery fails or returns insufficient information, or an existing `OPENCODE_CONFIG_CONTENT` is malformed, the launcher warns or logs a diagnostic and launches with native inheritance/original environment rather than injecting an invalid model reference.
- Fixed: session continuity is explicit and not overclaimed. Existing Implementer and Reviewer sessions are still reused without creating replacement sessions to change models. Child subagent sessions store their own `agent` and `model` (including variant) when created; continuing an existing session keeps its stored model and variant where OpenCode supports it, reports a model-unavailable error if that stored model is unavailable rather than silently falling back, and reads current effective agent config only when no stored model exists. Changing preferred models affects new launches and new child sessions, not already-stored session models.
- Installer/upgrade/uninstall: the installer adds `lib/model_routing.py`, `scripts/opencode-parallel-launch` and `scripts/opencode-parallel-routing`, creates the routing config disabled by default, and preserves existing `opencode.json` provider, model, agent, plugin, MCP and permission settings (no agent model keys are written into it). Reinstalls and upgrades preserve an existing routing config; upgrading from 1.3.5 runs the new `install.sh`, keeps the existing backup and preserves routing preferences. Uninstall restores the OpenCode config directory backup as before and leaves the routing config file in place.
- Tests and docs: added unit tests in `tests/test_model_routing.py` (`python3 -I tests/test_model_routing.py`) and installer-test coverage for routing config default, enable, preserve, upgrade and uninstall behavior, plus README documentation of routing, troubleshooting and session continuity.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.3.5 (2026-12-12)

- Fixed: an Implementer could report that it had no shell access and stop the run. It opened its task with a check that included `git merge-base --is-ancestor`, which only reads history, but the rule that blocks merges (`git merge*`) matched it too. OpenCode refuses the whole line when one part is denied, and says only "Permission denied: shell". Merges are still blocked; `git merge-base` now runs.
- Fixed: the Implementer, Reviewer and Scribe were also denied `git worktree list`, and commands that named a path under `.opencode-worktrees/`, where the workflow keeps its own worktrees. Both are allowed now. Adding, removing and pruning worktrees and running the workflow's helpers are still blocked. Checked against 2,090 recorded shell commands from these agents: all 49 that were denied are now allowed, and nothing new is blocked.
- These agents are now told that a denial blocks only that command line, so they rerun its allowed parts instead of giving up.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.3.4 (2026-12-10)

- Fixed: 1.3.3 refused the orchestrator's waiting questions, but each refusal came back at once and it asked again seconds later: one run asked twenty "Wait for result (Recommended) / Stop now" questions in twelve minutes while a single test run went on, and each showed up in the session. A call the guard refuses while one of the orchestrator's children is running is now held until a child finishes (at most 10 minutes; `OPENCODE_GUARD_HOLD_MINUTES` changes it). The refusal then arrives together with that child's result, so there is nothing left to retry.
- Fixed: a question that only reports it is waiting still reached you when its options looked like a choice, for example "I'm waiting for the captured details before creating the ZIP. Continue (Recommended) / Package summary only". `subagent-guard` now refuses a question whose text only reports waiting on running work ("I'm waiting for its result", "The run is still active", "has not returned yet"). It matches 42 of 116 recorded questions, all of them status updates.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.3.3 (2026-12-10)

- Fixed: the orchestrator asked you questions that were only status updates. When it was waiting for the last step (a Scribe's ZIP, a final review), it asked things like "The ZIP is still being prepared. Continue waiting (Recommended) / Close without ZIP" instead of ending its response, and each question held the run until you clicked. One run asked eight of them, after being told to stop asking. `subagent-guard` now refuses a question with an option that only waits or acknowledges ("Wait for ZIP", "Continue waiting", "Understood"). Checked against 84 recorded questions, it refuses only those eight; real decisions such as "Authorize isolated migration" or "Approve these artifacts / Hold ZIP" are still asked.
- A refused question now ends with the children still running, or says none is, like a refused launch. The refusal for re-prompting a running child also says not to ask you to wait for it.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.3.2 (2026-12-09)

- Fixed: the orchestrator could stall a run with launches that do nothing. In one run it made over 100 launches like "Stop.", "No action; the original is already running." and "When General reports, review it; if not yet, pending." in a single response, as if a launch could cancel or wait for another child. About half got past the empty-launch check and became real sessions that replied "Understood". It then ended its turn saying work was still running when no child was, and nothing woke it again. `subagent-guard` now refuses a launch that asks for no work, one that waits on another child's result (a new child sees only its prompt), and one that speaks to a new child as if it had an earlier task ("complete your existing review"). It also refuses a follow-up to a child that carries no task. Checked against 2,190 recorded launches, it matched nothing outside that run that was not already refused.
- The refusal now names the children still running, or says none is and the next step should be launched. It used to say "end this response" every time, which is how that run ended with nothing left to wait for.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.3.1 (2026-12-04)

- New: finished worktrees are removed. Task and integration worktrees were never removed, and on one project 207 of them held 19 GB, mostly linked-dependency caches and copies. `opencode-parallel prune PROJECT` removes worktrees whose commits all landed in one of your branches (cherry-picked commits included) and deletes their branches. Worktrees that never landed or never got a commit go after 7 days idle, and their branches are kept. A worktree with uncommitted or untracked work, a Git operation in progress, a lock, a running process, or a directory owned by another user is kept, and the report says why. `--dry-run` shows what would go.
- `subagent-guard` prunes a run's integration and task worktrees as soon as the orchestrator ends a response with no subagent running, after review, fixes, apply and records. `prepare` also starts a background prune of anything that landed and sat idle for 2 hours (`OPENCODE_PRUNE_HOURS`); the 7-day limit is `OPENCODE_PRUNE_STALE_DAYS`. Set `OPENCODE_AUTO_PRUNE=0` to turn both off. Automatic prunes write their report to `.git/opencode-prune.log` in your project.
- Fixed: Docker created a missing bind-mount source in a worktree (an ignored directory a Compose file mounts) as root, which kept the worktree from being removed. `prepare` and `integrate` now create such directories empty, owned by you. If Docker already did this in old worktrees, `prune` keeps them and prints the `sudo chown` command that frees them.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.3.0 (2026-12-03)

- New: a Reviewer agent (`agents/reviewer.md`) checks finished work against the requirements it is given. It is read-only (no edits, and no `git add`, `commit`, `checkout`, `switch`, `restore` or history rewrites) and reports only unmet requirements, each with its file and line. Extras the request did not ask for are not gaps, a requirement is never called met without being seen in the work, and suites are not rerun. There is one Reviewer per task, and a later look continues it, so it knows which gaps are still open. It replaces the Explore spec checks one for one. In the run that prompted it, 12 review or check jobs ran for 3 tasks, each a fresh agent that re-read the work.
- Split rule: generated or mirrored files (coverage, catalogs, counts) and any export that must carry a new artifact belong, with their tests, to the task that changes their source. An integration had failed on coverage owned by a different task than the source it counts.
- Verify rule: when the change feeds a requested export, the export's tests or validation go in `--verify`. An exporter that missed new artwork was found only after the apply, which cost a rerun of every final suite.
- Implementers run `git status --ignored` before committing. A file the change needs that git ignores is added with `git add -f` when the project already commits files like it, and reported otherwise. An integration had failed because a demo's `.mp4` was ignored and never committed.
- `subagent-guard` applies the search cap and the bounded-test rule to the Reviewer.
- The installer adds `agents/reviewer.md` and defines the `reviewer` agent in your config.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.2.2 (2026-12-03)

- New: task and integration worktrees get the checkout's Python virtualenv (any ignored directory with a `pyvenv.cfg`, such as `.venv`), as they already get `node_modules`, so a Python project's tests can import their dependencies in a worktree.
- The virtualenv is not linked as-is: editable installs, script shebangs and `direct_url.json` name the checkout's absolute path, so the worktree would run the checkout's code instead of its own. It is recreated as real directories with one link per file, so an installer that removes a package in the worktree (`uv run` syncs on its own) deletes only the worktree's links, never the checkout's files. Its top-level files are copied, because git does not read a `.gitignore` through a link. Small files that name the checkout (scripts in `bin`, `.pth` files and editable-install finders, `direct_url.json`) become copies that name the worktree.
- Checked with a real `uv` editable install: the worktree imports its own code, and `uv run` in the worktree reinstalled the project there while the checkout's virtualenv stayed unchanged. A 60,000-file virtualenv links in about 2 seconds.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.2.1 (2026-12-03)

- Fixed: a test that computes for a long time without printing was stopped as hung. `opencode-bounded` stopped any command that printed nothing for 2 minutes, so a suite whose tests each compute for close to a minute in silence failed integration twice, and a fixer spent 9 minutes looking for a defect that did not exist. It now stops a command for silence only when its processes also use no CPU. A silent command using at least a fifth of a CPU is still working, so its idle limit starts again and only the 10-minute total stops it. A stop for the total limit now says so instead of calling the command hung.
- Fixed: a `--verify` command that runs `opencode-bounded` itself with its own limits (for example `--idle 360`) still got `integrate`'s 2-minute idle limit around it, so the longer limit had no effect. Such a command now keeps the limits it sets, and `integrate` applies only its 15-minute total.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.2.0 (2026-12-02)

- New: a Scribe agent (`agents/scribe.md`) writes the project's records and review packages: worklog, roadmap and status entries, `REVIEW.md`, review pages and handoffs, with the project's own tools and from facts the orchestrator gives it. It is launched with the Implementers and drafts outside the checkout while they work. After the last apply it is continued to fill in commit SHAs, test results and evidence paths, write the records, and build any review package once, last. It replaces the Implementer that recorded the applied commits after the apply.
- Why: General jobs that rendered, exported and packaged handoffs were the only thing running for 20% of the active time, and across 105 such jobs the model spent 548 minutes working out the steps against 70 minutes running commands. The records and handoff waited for everything else, and each time General worked out the project's handoff rules from scratch.
- The Scribe never changes code. It edits only `.md`, `.html` and `.txt` files; Git push, merge, rebase, reset, clean, stash and worktree commands and the integration helper are denied; it cannot start subagents or ask you anything; and `subagent-guard` sends its test runs through `opencode-bounded`. Like the other subagents, it skips a project's session routines.
- The installer adds `agents/scribe.md` and defines the `scribe` agent in your config.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.1.9 (2026-12-02)

Most of this release is speed. In three measured runs, a single agent was running alone for 76% of the active time, and 17 of 21 integrations failed their first run.

- Faster: failures are caught inside each task. Implementer prompts now carry the combined checks, which each task runs before it commits, and an Explore checks each task against its requirements as soon as it reports. Before, most integrations failed their first run on full-suite tests no task had run, and a fresh fixer had to rebuild context at the end of every round. The combined check still runs at integration.
- Fixed: fresh worktrees had no `node_modules`, so JavaScript tests failed ("react not found") until General linked packages by hand, three times in one run. `opencode-parallel prepare` and `integrate` now link the checkout's installed `node_modules` into every task and integration worktree: a real directory with one link per package, its own `.cache`, and workspace packages linked to the worktree's own copies. Nothing is installed and the checkout is not changed.
- Implementers finish the whole assignment; its size is never a blocker.
- Renders, exports and review packages start after the final spec check's fixes, independent ones together and the package once, last. Before, they ran one after another ahead of the final check, and one run exported the same package twice.
- Smaller subagent context: subagents compacted 30 times in 15 sessions, mostly after oversized search results (one grep returned 433k characters) and whole worklog reads. `subagent-guard` now shortens a subagent's grep or glob result over 30,000 characters, long lines to 300 characters around the match, with a note on how to see the rest. Replayed over 5,183 recorded searches, it touched 425 and removed 35% of all search output. Each Explore answers one narrow question, and the `AGENTS.md` section says to search a status doc for the entry needed instead of reading it whole.
- `subagent-guard` also refuses "Continue as confirmed / Stop after tests" check-ins that 1.1.8 let through.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.1.8 (2026-12-02)

- Fixed: the orchestrator asked whether to continue. Told in 1.1.6 to ask every question with the question tool, it turned progress updates into "Continue (Recommended) / Pause" questions, 13 times in one run, and each one stalled the run until you clicked. Questions are now limited to decisions the orchestrator cannot make (a missing authorization, a destructive step, the uncommitted-changes and stash choices, a requirement that changes what gets built), and every option names an outcome.
- `subagent-guard` refuses an orchestrator question whose options all name no outcome (Continue, Pause, Keep going, Yes, ...). The refusal tells it to report progress as text and keep working, or to ask a real decision with named outcomes. Replayed over 74 recorded questions, it refuses only those 13 and two single-option "Yes" questions.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.1.7 (2026-12-01)

- Fixed: moving code out of a file looked like deleting it. The rewrite guard in `opencode-parallel integrate` counted only deleted lines, so extracting two modules into shared files (leaving re-export shims) looked like losing nearly all of both files. In the run that surfaced it, the orchestrator then had a fixer restore both files, which put back the code the request said to remove, and the integration ran four times before it applied. A removed line that the same change adds to another file now counts as moved; lines with no word character (`}`, `);`) never do. The guard's message and the orchestrator now allow `--allow-rewrite` when the request asks to replace a file or to move, extract or remove its content, and never restore code the request asked to remove.
- Fixed: verify commands the orchestrator wrote itself failed for reasons unrelated to the change. The system `python3` lacked a package the project installs in its dev container, and a temporary virtualenv put first on `PATH` for the whole command hid a package from another test suite. Each check is now copied exactly as the project documents it, including its container or environment; an undocumented one is looked up first; a setting one check needs stays inside that `--verify`; and a missing tool is installed the documented way, with a temporary environment only when the project has none.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.1.6 (2026-12-01)

- Fixed: the orchestrator could not use OpenCode's question tool. Its permissions denied every tool except starting subagents, so it asked about uncommitted changes (commit, stash, or continue without them) and about restoring a stash as plain text ending in WAITING FOR USER, which was easy to miss. The installer now allows it the question tool, and it asks every question through it, with the facts in the question and the recommended option first.
- `opencode run` cancels a question and tells the model to assume an answer. The orchestrator never assumes one for your uncommitted changes or a missing authorization: it says what it needs and ends with WAITING FOR USER, as before.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.1.5 (2026-11-29)

- Fixed: every subagent ran the project's per-session routine. Each Explore, General and Implementer is its own OpenCode session, so a project rule like "every session reads the roadmap and worklog first" ran in all of them. In the run that surfaced it, that pulled about 320k tokens of roadmap and worklog text into subagents that never needed it and pushed the long tasks into compaction, after which they re-read their files. Subagents now skip a project's session routines (a start-of-session briefing, reading status or history docs, progress reports) and still follow its coding, testing and Git rules. Projects without such routines are unaffected.
- Fixed: the orchestrator could get around "never poll a running child" by launching a new General to look at a running job's progress, processes or partial output. A render phase launched 114 Generals in 55 minutes that way, each also costing the orchestrator a turn. It no longer does, and a job that produces files (renders, builds, exports) checks them and reports the evidence itself.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.1.4 (2026-11-29)

- Fixed: the first integration in a session usually missed. The orchestrator had to make up a RUN-ID, and it kept using the hash from the worktree folder name (for example `my-app-4f1c2a9e7b30`), so every session shared one integration worktree. Up to 1.1.2 that could replay an earlier run's history; with 1.1.3 the helper refuses it, which still cost a refused call and a retry with a new ID. `opencode-parallel integrate` now names each integration after its tasks when no RUN-ID is given, and the orchestrator no longer passes one. Rerunning the identical command continues the same integration, and an explicit RUN-ID still works.
- `subagent-guard` works out the same name, so a rerun still waits for a fixer working in that integration worktree.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.1.3 (2026-11-29)

- Fixed: one Implementer could end up with nearly all of the code. The orchestrator split work by file ownership and asked an Implementer to design the new data contract, so every feature that touched the same few files landed in one task, and the tasks that needed only the contract (fixtures, the authoring kit) waited for a later round. The orchestrator now writes every shared contract itself, splits by feature into tasks of similar size, gives each new component its own file, and runs everything that only needs the contract in the same round.
- Fixed: parallel tasks all appended to the project's worklog or changelog, so their commits conflicted with each other at integration, and the SHAs they recorded changed when the commits were cherry-picked. Tasks no longer edit such logs; after the apply, one Implementer records the applied commits.
- Fixed: `opencode-parallel integrate` reused any integration worktree named after the RUN-ID, including one an earlier run left on an older base. It then replayed that base's history (123 commits for a one-commit task in the case that surfaced it), stopping on conflict after conflict in files no task touched, and could apply the earlier run's unapplied work. It now refuses such a worktree (exit 2), and the orchestrator picks a new RUN-ID for each integration instead of reusing a hash from a path.
- Fixed: a conflict while `--apply` rebased onto a checkout that had moved on left the integration worktree detached, so the rerun refused it instead of continuing the rebase. The rerun now resumes the rebase once the files are resolved.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.1.2 (2026-11-27)

- Fixed: a subagent could stop a run to ask you a question directly. OpenCode denies the question tool to General and Explore by default, but a global allow-all permission rule overrides that, and a General integration run stopped on "should --apply fast-forward the checkout?". The installer now denies `question` for General and Explore, so only the Orchestrator asks you anything. A conflict a subagent cannot settle goes back to the Orchestrator.
- Fixed: the Orchestrator could tell General to run the integrate command with `--apply` and also to keep the checkout unchanged. The integrate step now says the checkout moves only through `--apply`, and that General is never told to keep it unchanged.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.1.1 (2026-11-27)

- Fixed: a run could stall after `prepare`. If an unrelated job was still running when the worktrees became ready, the Orchestrator waited for it instead of launching the Implementers. When that job finished, it believed preparation had not returned yet and stopped until you asked what was happening. It now acts on each notification as soon as everything the next step needs has arrived, and launches the Implementers in the response that receives `prepare`'s `ready` lines.
- A response that leaves work unfinished now names the running subagents it is waiting for. If none is running, it launches the next step or asks you, so a run cannot go quiet with nothing running.
- Upgrading: run the new `install.sh`, then restart OpenCode once no session is running.

## 1.1.0 (2026-11-27)

- Uncommitted changes in the checkout are settled before any work starts. `opencode-parallel prepare` now refuses (exit 5) and prepares nothing while tracked files have uncommitted changes. The orchestrator asks whether to commit them, stash them, or continue without them (`--allow-dirty`). Before, the run did all the work and was then refused at apply when the change touched those files.
- New `opencode-parallel stash PROJECT` and `opencode-parallel unstash PROJECT`. When the run is done, the orchestrator asks whether to restore the stash or keep it. `unstash` restores staged changes as staged and leaves your own stashes alone. If the restore conflicts with the applied change, it keeps the stash and leaves the conflict markers for you. It changes nothing if it would overwrite newer edits.
- Upgrading: run the new `install.sh`. It refreshes the workflow files and keeps the backup from your first install, so `uninstall.sh` still restores your original config.

## 1.0.0 (2026-11-26)

- First release: orchestrator, Implementer, `subagent-guard`, `opencode-parallel`, `opencode-bounded`, and an installer that backs up the global OpenCode config and an uninstaller that restores it.
