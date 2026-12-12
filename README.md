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

No agent pins a model. Every agent uses the model you pick in OpenCode.

## Requirements

- OpenCode 2.x
- git, bash, and Python 3.9 or newer
- Linux or macOS

## Install

Download `opencode-parallel-workflow-v1.3.5.zip` from [Releases](../../releases), then:

```sh
unzip opencode-parallel-workflow-v1.3.5.zip
cd opencode-parallel-workflow
./install.sh
```

The installer shows what it will change and asks before it changes anything. Pass `--yes` to skip the question. Then restart OpenCode (`opencode service restart` if the background service is running).

What the installer does to `~/.config/opencode` (or `$XDG_CONFIG_HOME/opencode`):

- **Backs it up.** The first install copies the whole directory to `~/.local/share/opencode-parallel-workflow/backup/`. Running the installer again, for example to upgrade, refreshes the workflow files and keeps that first backup.
- **Adds files:** `agents/orchestrator.md`, `agents/implementer.md`, `agents/reviewer.md`, `agents/scribe.md`, `plugins/subagent-guard.js`, `scripts/opencode-parallel`, `scripts/opencode-bounded`.
- **Adds a section to `AGENTS.md`**, between `opencode-parallel-workflow` markers. The rest of the file is kept. Among its rules: subagents skip a project's per-session routines (a start-of-session briefing, reading a roadmap or worklog), because the orchestrator's request already carries what they need; they still follow the project's coding, testing and Git rules.
- **Edits `opencode.json` or `opencode.jsonc`:**
  - sets `default_agent` to `orchestrator`
  - defines the `orchestrator`, `implementer`, `reviewer` and `scribe` agents
  - stops `build`, `general` and `explore` from starting subagents, and stops `explore` from editing files
  - lets the orchestrator ask you questions through OpenCode's question tool, and stops `general` and `explore` from asking you directly, so only the orchestrator asks you anything

  Your providers, models, MCP servers, plugins and other agents stay as they are. Agents written in the older `agent` format get the new rules in that same format. Comments in a `.jsonc` file are not kept in the edited file; the original is in the backup.

## Uninstall

```sh
~/.local/share/opencode-parallel-workflow/uninstall.sh
```

This restores the backup, so your config is exactly what it was before the first install. The config as it is at uninstall time, including anything you changed after installing, is moved to `~/.local/share/opencode-parallel-workflow/config-before-uninstall-DATE/`, not deleted. Restart OpenCode afterwards.

## Tests

`tests/install-test.sh` installs, reinstalls and uninstalls into temporary home directories and checks that the original config comes back byte for byte. Its cases cover:

- no existing config
- a v2 `opencode.json` with your own agents and files
- a v1-format `opencode.jsonc` with comments
- a symlinked config directory
- a custom `XDG_CONFIG_HOME`
- a config file that cannot be parsed

It never touches your real config.

```sh
tests/install-test.sh
```

## License

MIT
