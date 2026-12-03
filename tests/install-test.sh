#!/usr/bin/env bash
# Installs, reinstalls and uninstalls into throwaway home directories, and checks that uninstall
# brings the original config back byte for byte. It never touches the real config.
set -euo pipefail

PKG="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/opw-test.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
FILES=(agents/orchestrator.md agents/implementer.md agents/reviewer.md agents/scribe.md plugins/subagent-guard.js scripts/opencode-parallel scripts/opencode-bounded)
FAILS=0
CASE=""
EXTRA_ENV=()

# A stand-in opencode that, like the real one, creates the config directory when it runs.
mkdir -p "$WORK/bin"
cat > "$WORK/bin/opencode" <<'EOF'
#!/bin/sh
mkdir -p "${XDG_CONFIG_HOME:-$HOME/.config}/opencode"
echo "opencode v${OPENCODE_STUB_VERSION:-2.3.2}"
EOF
chmod 755 "$WORK/bin/opencode"
TEST_PATH="$WORK/bin:$PATH"

fail() { printf 'FAIL [%s] %s\n' "$CASE" "$*"; FAILS=$((FAILS + 1)); }
check() { local message="$1"; shift; "$@" || fail "$message"; }
start() { CASE="$1"; H="$WORK/$1"; mkdir -p "$H"; EXTRA_ENV=(); C="$H/.config/opencode"; S="$H/.local/share/opencode-parallel-workflow"; }
in_sandbox() { env -i PATH="$TEST_PATH" HOME="$H" TERM=dumb ${EXTRA_ENV[@]+"${EXTRA_ENV[@]}"} "$@"; }
install() { in_sandbox "$PKG/install.sh" --yes > "$H/install.out" 2>&1 || { fail "install exited $?: $(cat "$H/install.out")"; return 1; }; }
uninstall() { in_sandbox "$S/uninstall.sh" --yes > "$H/uninstall.out" 2>&1 || { fail "uninstall exited $?: $(cat "$H/uninstall.out")"; return 1; }; }
py() { python3 -I -c "$1" "${@:2}"; }
value() { py 'import json, sys; from functools import reduce; d = json.load(open(sys.argv[1])); print(json.dumps(reduce(lambda o, k: o[k], sys.argv[2:], d), sort_keys=True))' "$@"; }
markers() { grep -c 'opencode-parallel-workflow:start' "$1"; }
snapshot() {
  py '
import hashlib, os, stat, sys
root = sys.argv[1]
for base, dirs, files in os.walk(root):
    dirs.sort()
    for name in sorted(dirs + files):
        path = os.path.join(base, name)
        st = os.lstat(path)
        rel = os.path.relpath(path, root)
        if stat.S_ISLNK(st.st_mode):
            print("link", rel, os.readlink(path))
        elif stat.S_ISDIR(st.st_mode):
            print("dir", oct(st.st_mode & 0o7777), rel)
        else:
            print("file", oct(st.st_mode & 0o7777), rel, hashlib.sha256(open(path, "rb").read()).hexdigest())
' "$1"
}
installed_files_match() { for rel in "${FILES[@]}"; do cmp -s "$PKG/files/$rel" "$1/$rel" || return 1; done; }

# 1. No config at all: install, reinstall, uninstall removes the directory again.
start fresh
install
check "workflow files installed" installed_files_match "$C"
check "default agent is orchestrator" [ "$(value "$C/opencode.json" default_agent)" = '"orchestrator"' ]
check "AGENTS.md has one workflow section" [ "$(markers "$C/AGENTS.md")" = 1 ]
check "backup records that no config existed" grep -qx 'existed=0' "$S/backup/INFO"
check "opencode-parallel is executable" [ -x "$C/scripts/opencode-parallel" ]
check "opencode-bounded is executable" [ -x "$C/scripts/opencode-bounded" ]
install
check "reinstall keeps one AGENTS.md section" [ "$(markers "$C/AGENTS.md")" = 1 ]
check "reinstall kept the first backup" grep -qx 'existed=0' "$S/backup/INFO"
uninstall
check "uninstall removed the config it created" [ ! -e "$C" ]
check "uninstall removed the backup" [ ! -e "$S/backup" ]

# 2. A v2 config with the user's own settings, agents, files and modes.
start v2
mkdir -p "$C/agents" "$C/plugins" "$C/node_modules/dep"
cat > "$C/opencode.json" <<'EOF'
{
    "$schema": "https://opencode.ai/config.json",
    "provider": { "acme": { "options": { "apiKey": "{env:ACME_KEY}" } } },
    "mcp": { "docs": { "type": "remote", "url": "https://example.invalid/mcp" } },
    "permissions": [ { "action": "edit", "resource": "*", "effect": "ask" } ],
    "default_agent": "build",
    "agents": {
        "build": { "permissions": [ { "action": "shell", "resource": "rm *", "effect": "deny" } ] },
        "reviewer": { "mode": "subagent" }
    }
}
EOF
printf '# My rules\n\nBe brief.\n' > "$C/AGENTS.md"
printf 'my own orchestrator\n' > "$C/agents/orchestrator.md"
printf 'export default {}\n' > "$C/plugins/mine.js"
printf 'module.exports = 1\n' > "$C/node_modules/dep/index.js"
printf '{"password": "x"}\n' > "$C/private.json"
chmod 600 "$C/private.json"
before="$(snapshot "$C")"
install
check "provider kept" [ "$(value "$C/opencode.json" provider acme options apiKey)" = '"{env:ACME_KEY}"' ]
check "mcp kept" [ "$(value "$C/opencode.json" mcp docs type)" = '"remote"' ]
check "top-level permissions kept" [ "$(value "$C/opencode.json" permissions)" = '[{"action": "edit", "effect": "ask", "resource": "*"}]' ]
check "other agents kept" [ "$(value "$C/opencode.json" agents reviewer mode)" = '"subagent"' ]
check "build keeps its rule and cannot delegate" [ "$(value "$C/opencode.json" agents build permissions)" = '[{"action": "shell", "effect": "deny", "resource": "rm *"}, {"action": "subagent", "effect": "deny", "resource": "*"}]' ]
check "general cannot delegate or ask the user" [ "$(value "$C/opencode.json" agents general permissions)" = '[{"action": "subagent", "effect": "deny", "resource": "*"}, {"action": "question", "effect": "deny", "resource": "*"}]' ]
check "explore cannot delegate, edit or ask the user" [ "$(value "$C/opencode.json" agents explore permissions)" = '[{"action": "subagent", "effect": "deny", "resource": "*"}, {"action": "edit", "effect": "deny", "resource": "*"}, {"action": "question", "effect": "deny", "resource": "*"}]' ]
check "orchestrator only delegates" grep -q '"subagent"' "$C/opencode.json"
check "four-space indent kept" grep -q '^    "provider"' "$C/opencode.json"
check "AGENTS.md keeps the user's rules first" [ "$(head -n 1 "$C/AGENTS.md")" = '# My rules' ]
check "AGENTS.md has one workflow section" [ "$(markers "$C/AGENTS.md")" = 1 ]
check "workflow files installed" installed_files_match "$C"
check "reports the replaced orchestrator.md" grep -q 'replaced your agents/orchestrator.md' "$H/install.out"
check "reports the default agent change" grep -q "default agent changed from 'build'" "$H/install.out"
install
check "reinstall adds no duplicate rules" [ "$(value "$C/opencode.json" agents build permissions | grep -o subagent | wc -l | tr -d ' ')" = 1 ]
check "reinstall keeps one AGENTS.md section" [ "$(markers "$C/AGENTS.md")" = 1 ]
uninstall
check "uninstall restores the original byte for byte" [ "$(snapshot "$C")" = "$before" ]
check "the installed config was set aside, not deleted" ls -d "$S"/config-before-uninstall-* >/dev/null

# 3. A v1-format opencode.jsonc with comments and trailing commas.
start v1
mkdir -p "$C"
cat > "$C/opencode.jsonc" <<'EOF'
// my config
{
  "$schema": "https://opencode.ai/config.json", /* schema */
  "agent": {
    "build": { "permission": { "bash": "ask" } },
    "general": { "permission": "ask" },
    "orchestrator": { "prompt": "old // not a comment" },
  },
}
EOF
before="$(snapshot "$C")"
install
check "v1 build gets task deny and keeps bash ask" [ "$(value "$C/opencode.jsonc" agent build permission)" = '{"bash": "ask", "task": "deny"}' ]
check "v1 string permission becomes an object" [ "$(value "$C/opencode.jsonc" agent general permission)" = '{"*": "ask", "question": "deny", "task": "deny"}' ]
check "no v2 build entry shadows the v1 one" py 'import json, sys; sys.exit("build" in json.load(open(sys.argv[1]))["agents"])' "$C/opencode.jsonc"
check "string with // survives" [ "$(value "$C/opencode.jsonc" agent orchestrator prompt)" = '"old // not a comment"' ]
check "workflow orchestrator defined" [ "$(value "$C/opencode.jsonc" agents orchestrator mode)" = '"primary"' ]
check "notes the dropped comments" grep -q 'comments in opencode.jsonc were not kept' "$H/install.out"
uninstall
check "uninstall restores the commented file" [ "$(snapshot "$C")" = "$before" ]

# 4. The config directory is a symlink into a dotfiles checkout.
start symlink
mkdir -p "$H/dotfiles/opencode" "$H/.config"
printf '{}\n' > "$H/dotfiles/opencode/opencode.json"
ln -s ../dotfiles/opencode "$C"
before="$(snapshot "$H/dotfiles/opencode")"
install
check "symlink kept" [ -L "$C" ]
check "files written through the symlink" installed_files_match "$H/dotfiles/opencode"
uninstall
check "symlink still in place" [ -L "$C" ]
check "symlink target unchanged" [ "$(readlink "$C")" = ../dotfiles/opencode ]
check "dotfiles copy restored" [ "$(snapshot "$H/dotfiles/opencode")" = "$before" ]

# 5. XDG_CONFIG_HOME points elsewhere: prompts get the real helper paths.
start xdg
EXTRA_ENV=(XDG_CONFIG_HOME="$H/xdg")
C="$H/xdg/opencode"
install
check "orchestrator points at the helper" grep -q "$C/scripts/opencode-parallel prepare" "$C/agents/orchestrator.md"
check "implementer points at the runner" grep -q "$C/scripts/opencode-bounded" "$C/agents/implementer.md"
check "no ~/.config/opencode path left" sh -c '! grep -l "~/.config/opencode" "$@"' _ "$C/agents/orchestrator.md" "$C/agents/implementer.md" "$C/agents/reviewer.md" "$C/agents/scribe.md" "$C/AGENTS.md" "$C/plugins/subagent-guard.js"
check "nothing written to ~/.config" [ ! -e "$H/.config/opencode/opencode.json" ]
uninstall
check "uninstall removed the config it created" [ ! -e "$C" ]

# 6. A config that does not parse: nothing changes and no backup is taken.
start broken
mkdir -p "$C"
printf '{ "agents": \n' > "$C/opencode.json"
before="$(snapshot "$C")"
if in_sandbox "$PKG/install.sh" --yes > "$H/install.out" 2>&1; then fail "install accepted an unparseable config"; fi
check "explains the parse error" grep -q 'cannot parse' "$H/install.out"
check "config untouched" [ "$(snapshot "$C")" = "$before" ]
check "no backup taken" [ ! -e "$S/backup" ]

# 7. OpenCode 1.x is refused before anything changes.
start old-opencode
mkdir -p "$C"
printf '{}\n' > "$C/opencode.json"
before="$(snapshot "$C")"
EXTRA_ENV=(OPENCODE_STUB_VERSION=1.4.7)
if in_sandbox "$PKG/install.sh" --yes > "$H/install.out" 2>&1; then fail "install accepted OpenCode 1.x"; fi
check "says OpenCode 2.x is needed" grep -q 'needs OpenCode 2.x' "$H/install.out"
check "config untouched" [ "$(snapshot "$C")" = "$before" ]

# 8. Without a terminal and without --yes, nothing happens.
start no-tty
mkdir -p "$C"
printf '{}\n' > "$C/opencode.json"
before="$(snapshot "$C")"
if in_sandbox "$PKG/install.sh" < /dev/null > "$H/install.out" 2>&1; then fail "install ran without confirmation"; fi
check "asks for --yes" grep -q 'rerun with --yes' "$H/install.out"
check "config untouched" [ "$(snapshot "$C")" = "$before" ]
check "no backup taken" [ ! -e "$S/backup" ]

if [ "$FAILS" -gt 0 ]; then
  printf '%s check(s) failed\n' "$FAILS"
  exit 1
fi
printf 'all install tests passed\n'
