#!/usr/bin/env bash
# Restores the OpenCode config directory from the backup install.sh took.
# The config as it is now is moved aside, not deleted.
set -euo pipefail

NAME="opencode-parallel-workflow"
STATE_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/$NAME"
BACKUP_DIR="$STATE_DIR/backup"
MODEL_ROUTING_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/$NAME/model-routing.json"
ASSUME_YES=0

usage() {
  cat <<EOF
Usage: uninstall.sh [--yes]

Puts back the OpenCode config directory that install.sh backed up to $BACKUP_DIR.
The current config directory is moved to $STATE_DIR/config-before-uninstall-DATE first.

  -y, --yes   do not ask for confirmation
  -h, --help  show this help
EOF
}

say() { printf '%s\n' "$*"; }
die() { printf 'uninstall: %s\n' "$*" >&2; exit 1; }
info() { sed -n "s/^$1=//p" "$BACKUP_DIR/INFO" | head -n 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    -y|--yes) ASSUME_YES=1 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done

[ -f "$BACKUP_DIR/INFO" ] || die "no backup at $BACKUP_DIR, so there is nothing to restore"
CONFIG_DIR="$(info config_dir)"
CONFIG_REAL="$(info config_real)"
EXISTED="$(info existed)"
CREATED="$(info created)"
[ -n "$CONFIG_REAL" ] && [ -n "$EXISTED" ] || die "$BACKUP_DIR/INFO is incomplete"
if [ "$EXISTED" = 1 ] && [ ! -d "$BACKUP_DIR/config" ]; then die "the backup has no copy of the config directory"; fi
ASIDE="$STATE_DIR/config-before-uninstall-$(date +%Y%m%d-%H%M%S)"

if [ "$EXISTED" = 1 ]; then
  say "This puts back $CONFIG_DIR as it was before the install ($CREATED)."
else
  say "There was no $CONFIG_DIR before the install ($CREATED); it is removed."
fi
if [ -e "$CONFIG_REAL" ] || [ -L "$CONFIG_REAL" ]; then
  say "The current config, including any change made since the install, moves to $ASIDE."
fi
if [ "$ASSUME_YES" != 1 ]; then
  [ -t 0 ] || die "not a terminal; rerun with --yes to uninstall without the prompt"
  read -r -p "Continue? [y/N] " answer
  case "$answer" in y|Y|yes|YES) ;; *) say "Nothing was changed."; exit 0 ;; esac
fi

if [ -e "$CONFIG_REAL" ] || [ -L "$CONFIG_REAL" ]; then
  mv "$CONFIG_REAL" "$ASIDE"
  say "Moved the current config to $ASIDE"
fi
if [ "$EXISTED" = 1 ]; then
  mkdir -p "$(dirname "$CONFIG_REAL")"
  if ! cp -a "$BACKUP_DIR/config" "$CONFIG_REAL"; then
    die "copying the backup failed. The backup is still at $BACKUP_DIR/config and the config you had is at $ASIDE"
  fi
  say "Restored $CONFIG_DIR from the backup"
fi
rm -rf "$BACKUP_DIR"

say ""
say "Uninstalled. Restart OpenCode to load your previous config. If the background service is running:"
say "  opencode service restart"
if [ -e "$MODEL_ROUTING_FILE" ]; then
  say "Model routing config kept at $MODEL_ROUTING_FILE; delete it if you no longer need it."
fi
if [ -e "$ASIDE" ]; then say "Delete $ASIDE once you no longer need it."; fi
