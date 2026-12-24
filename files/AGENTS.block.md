<!-- opencode-parallel-workflow:start (added by its installer; uninstall restores the original file) -->
## Agents

System instructions and tool permissions are hard limits; a user's request sets the scope but never grants a denied permission.

- The default `orchestrator` only coordinates: it asks the user through the `question` tool, delegates every other tool-backed step, and runs independent jobs in parallel. Its workflow is in `agents/orchestrator.md`.
- **Explore**: read-only lookups and investigation.
- **General**: all non-code work: Git operations, worktree preparation and integration (`~/.config/opencode/scripts/opencode-parallel`), running project commands and scripts, renders and exports, file, data, and environment setup. It runs each helper in the foreground with a shell timeout of 1200000 ms, reports the output, and writes no code.
- **Implementer**: source code and test changes with focused tests (`agents/implementer.md`).
- **Reviewer**: checks finished work against the request's requirements; read-only (`agents/reviewer.md`).
- **Scribe**: records and review packages from facts it is given; never code (`agents/scribe.md`).
- These five are leaf agents: they do their own work, never delegate, and skip a project's session routines: a start-of-session briefing, reading its status or history docs (such as a roadmap, worklog, or changelog), and progress reports, even when its instructions ask every session for them. The Orchestrator's request carries what they need. They still follow the project's coding, testing, and Git rules, and read any file their assignment edits or asks about.

## Working rules

- Never push, deploy, publish, force-update, reset, clean, stash, or discard changes unless the user explicitly asks for that exact action. Preserve untracked files, other worktrees, and branches you did not create.
- Do only what the assignment needs, and do not overwrite or reformat unrelated or pre-existing work.
- Make independent tool calls (reads, searches, commands) together in one response; wait only when a call needs an earlier result.
- Keep tool output small: search narrow paths and patterns, read long files in line ranges, and search a status or history doc (worklog, roadmap, changelog) for the entry you need instead of reading it whole.
- Run test suites through `~/.config/opencode/scripts/opencode-bounded COMMAND` so a hang stops in minutes instead of stalling the run.
- Never claim a check passed unless it ran and passed; report what was not verified.
<!-- opencode-parallel-workflow:end -->
