#!/usr/bin/env bash
# Installs the OpenCode parallel orchestrator workflow into the global OpenCode config.
# The first install copies the whole config directory to a backup; uninstall.sh restores it.
set -euo pipefail

VERSION="1.4.3"
NAME="opencode-parallel-workflow"
PKG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/$NAME"
BACKUP_DIR="$STATE_DIR/backup"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/opencode"
MODEL_ROUTING_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/$NAME"
MODEL_ROUTING_FILE="$MODEL_ROUTING_DIR/model-routing.json"
FILES=(lib/quota-failure.mjs lib/go-usage.mjs agents/orchestrator.md agents/implementer.md agents/reviewer.md agents/scribe.md plugins/subagent-guard.js plugins/parallel-model-routing.js scripts/opencode-parallel scripts/opencode-bounded scripts/opencode-parallel-launch scripts/opencode-parallel-routing lib/model_routing.py scripts/opencode-parallel-usage lib/usage_report.py)
ASSUME_YES=0
ENABLE_MODEL_ROUTING=0
COMPACT_FLAGS=()

usage() {
  cat <<EOF
Usage: ./install.sh [--yes] [--enable-model-routing] [--compact-large-models]

Installs the parallel orchestrator workflow $VERSION into $CONFIG_DIR.
The first install backs up that whole directory to $BACKUP_DIR;
$STATE_DIR/uninstall.sh puts the backup back.

  -y, --yes   do not ask for confirmation
  --enable-model-routing
              enable model routing in the workflow routing config; creates it with
              recommended defaults if missing, or sets enabled true if an existing
              config is present while preserving its preferences
  --compact-large-models
              set compaction.buffer to 750000 unless you have set one, so models with a
              1M-token input limit compact near 250k instead of 850k
  -h, --help  show this help
EOF
}

say() { printf '%s\n' "$*"; }
die() { printf 'install: %s\n' "$*" >&2; exit 1; }
helper() { python3 -I "$PKG_DIR/lib/workflow_config.py" "$@"; }

while [ $# -gt 0 ]; do
  case "$1" in
    -y|--yes) ASSUME_YES=1 ;;
    --enable-model-routing) ENABLE_MODEL_ROUTING=1 ;;
    --compact-large-models) COMPACT_FLAGS=(--compact-large-models) ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done

# Requirements.
command -v git >/dev/null 2>&1 || die "git is required"
command -v python3 >/dev/null 2>&1 || die "python3 3.9 or newer is required"
python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 9))' || die "python3 3.9 or newer is required"
for rel in "${FILES[@]}" AGENTS.block.md config.json model-routing.json; do
  [ -f "$PKG_DIR/files/$rel" ] || die "package file missing: files/$rel (unzip the whole package)"
done

# The config directory, following a symlink (for example into a dotfiles repo) to the real one.
# Checked before running opencode, which creates the directory when it is missing.
if [ -L "$CONFIG_DIR" ] || [ -e "$CONFIG_DIR" ]; then
  [ -d "$CONFIG_DIR" ] || die "$CONFIG_DIR exists but is not a directory"
  CONFIG_REAL="$(cd "$CONFIG_DIR" && pwd -P)"
  EXISTED=1
else
  CONFIG_REAL="$CONFIG_DIR"
  EXISTED=0
fi
case "$CONFIG_DIR" in *[[:space:]]*) say "warning: the config path contains whitespace; the agent prompts use it unquoted" ;; esac

OPENCODE_BIN="$(command -v opencode 2>/dev/null || true)"
if [ -z "$OPENCODE_BIN" ] && [ -x "$HOME/.opencode/bin/opencode" ]; then OPENCODE_BIN="$HOME/.opencode/bin/opencode"; fi
if [ -n "$OPENCODE_BIN" ]; then
  OPENCODE_VERSION="$("$OPENCODE_BIN" --version 2>/dev/null | grep -Eo '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1 || true)"
  if [ -n "$OPENCODE_VERSION" ] && [ "${OPENCODE_VERSION%%.*}" -lt 2 ]; then
    die "found OpenCode $OPENCODE_VERSION; this workflow needs OpenCode 2.x (run: opencode upgrade)"
  fi
else
  say "warning: opencode was not found; this workflow needs OpenCode 2.x"
fi
for var in OPENCODE_CONFIG OPENCODE_CONFIG_CONTENT; do
  if [ -n "${!var:-}" ]; then say "warning: $var is set; settings in it can override the ones installed here"; fi
done

REINSTALL=0
if [ -f "$BACKUP_DIR/INFO" ]; then
  REINSTALL=1
  BACKED_UP="$(sed -n 's/^created=//p' "$BACKUP_DIR/INFO" | head -n 1)"
  RECORDED="$(sed -n 's/^config_real=//p' "$BACKUP_DIR/INFO" | head -n 1)"
  if [ "$RECORDED" != "$CONFIG_REAL" ]; then
    die "an earlier install backed up a different config directory ($RECORDED); run $STATE_DIR/uninstall.sh first"
  fi
fi

# Check that the config parses and merges and that the routing config can be initialized
# before anything is copied or changed.
if [ "$EXISTED" = 1 ]; then
  CONFIG_FILE="$(helper merge-config "$CONFIG_REAL" "$PKG_DIR/files/config.json" --dry-run ${COMPACT_FLAGS[@]+"${COMPACT_FLAGS[@]}"} | sed -n 's/^config //p')" \
    || die "nothing was changed"
else
  CONFIG_FILE="$CONFIG_REAL/opencode.json"
fi
ROUTING_FLAGS=(--dry-run)
if [ "$ENABLE_MODEL_ROUTING" = 1 ]; then ROUTING_FLAGS+=(--enable); fi
helper init-model-routing "$MODEL_ROUTING_FILE" "$PKG_DIR/files/model-routing.json" "${ROUTING_FLAGS[@]}" >/dev/null \
  || die "nothing was changed"

say "OpenCode parallel workflow $VERSION"
say "  config directory: $CONFIG_DIR"
if [ "$REINSTALL" = 1 ]; then
  say "  backup:           keeping the backup from the first install ($BACKED_UP)"
elif [ "$EXISTED" = 1 ]; then
  say "  backup:           full copy of the config directory to $BACKUP_DIR"
else
  say "  backup:           none needed (no config yet); uninstall removes $CONFIG_DIR"
fi
if [ "$ENABLE_MODEL_ROUTING" = 1 ]; then
  say "  model routing:    $MODEL_ROUTING_FILE (outside the config backup; enabled by this run)"
else
  say "  model routing:    $MODEL_ROUTING_FILE (outside the config backup; edit to enable)"
fi
say "  adds:             ${FILES[*]}"
say "  edits:            AGENTS.md (adds a workflow section), $(basename "$CONFIG_FILE") (default agent"
say "                    and agent permissions; everything else in it stays)"
if [ "$ASSUME_YES" != 1 ]; then
  [ -t 0 ] || die "not a terminal; rerun with --yes to install without the prompt"
  read -r -p "Continue? [y/N] " answer
  case "$answer" in y|Y|yes|YES) ;; *) say "Nothing was changed."; exit 0 ;; esac
fi

mkdir -p "$STATE_DIR"
if [ "$REINSTALL" != 1 ]; then
  rm -rf "$STATE_DIR/backup.partial"
  mkdir "$STATE_DIR/backup.partial"
  if [ "$EXISTED" = 1 ]; then cp -a "$CONFIG_REAL" "$STATE_DIR/backup.partial/config"; fi
  {
    printf 'version=%s\n' "$VERSION"
    printf 'created=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    printf 'config_dir=%s\n' "$CONFIG_DIR"
    printf 'config_real=%s\n' "$CONFIG_REAL"
    printf 'existed=%s\n' "$EXISTED"
  } > "$STATE_DIR/backup.partial/INFO"
  mv "$STATE_DIR/backup.partial" "$BACKUP_DIR"
  say "Backed up $CONFIG_DIR to $BACKUP_DIR"
fi
cp "$PKG_DIR/uninstall.sh" "$STATE_DIR/uninstall.sh"
chmod 755 "$STATE_DIR/uninstall.sh"
cp "$PKG_DIR/README.md" "$STATE_DIR/README.md" 2>/dev/null || true

trap 'say "install: stopped before finishing. Your original config is in $BACKUP_DIR; restore it with $STATE_DIR/uninstall.sh" >&2' ERR

mkdir -p "$CONFIG_REAL/agents" "$CONFIG_REAL/plugins" "$CONFIG_REAL/scripts" "$CONFIG_REAL/lib"
NOTES="$(helper merge-config "$CONFIG_REAL" "$PKG_DIR/files/config.json" ${COMPACT_FLAGS[@]+"${COMPACT_FLAGS[@]}"})"

REPLACED=()
for rel in "${FILES[@]}"; do
  if [ "$REINSTALL" != 1 ] && [ -e "$CONFIG_REAL/$rel" ] && ! cmp -s "$PKG_DIR/files/$rel" "$CONFIG_REAL/$rel"; then
    REPLACED+=("$rel")
  fi
  cp "$PKG_DIR/files/$rel" "$CONFIG_REAL/$rel"
done
chmod 755 "$CONFIG_REAL/scripts/opencode-parallel" "$CONFIG_REAL/scripts/opencode-bounded" \
  "$CONFIG_REAL/scripts/opencode-parallel-launch" "$CONFIG_REAL/scripts/opencode-parallel-routing" \
  "$CONFIG_REAL/scripts/opencode-parallel-usage"

ROUTING_FLAGS=()
if [ "$ENABLE_MODEL_ROUTING" = 1 ]; then ROUTING_FLAGS+=(--enable); fi
ROUTING_NOTES="$(helper init-model-routing "$MODEL_ROUTING_FILE" "$PKG_DIR/files/model-routing.json" ${ROUTING_FLAGS[@]+"${ROUTING_FLAGS[@]}"})"

BLOCK="$STATE_DIR/AGENTS.block.md"
cp "$PKG_DIR/files/AGENTS.block.md" "$BLOCK"
if [ "$CONFIG_DIR" != "$HOME/.config/opencode" ]; then
  helper rewrite-paths "$CONFIG_DIR" "$BLOCK" "$CONFIG_REAL/agents/orchestrator.md" \
    "$CONFIG_REAL/agents/implementer.md" \
    "$CONFIG_REAL/agents/reviewer.md" "$CONFIG_REAL/agents/scribe.md" "$CONFIG_REAL/plugins/subagent-guard.js"
fi
helper agents-md "$CONFIG_REAL" "$BLOCK" >/dev/null
rm -f "$BLOCK"
trap - ERR

say ""
say "Installed. The default agent is now 'orchestrator'."
printf '%s\n' "$NOTES" | sed -n 's/^note /  note: /p'
printf '%s\n' "$ROUTING_NOTES" | sed -n 's/^note /  note: /p'
for rel in ${REPLACED[@]+"${REPLACED[@]}"}; do say "  note: replaced your $rel (the original is in the backup)"; done
for name in orchestrator implementer reviewer scribe; do
  if [ -e "$CONFIG_REAL/agent/$name.md" ]; then say "  note: agent/$name.md also defines '$name'; remove it if the workflow's version does not load"; fi
done
say ""
say "Restart OpenCode to load it. If the background service is running: opencode service restart"
say "To go back to your previous config: $STATE_DIR/uninstall.sh"
