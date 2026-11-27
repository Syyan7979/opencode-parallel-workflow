# Changelog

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
