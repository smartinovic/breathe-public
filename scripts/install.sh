#!/usr/bin/env bash
# Install breathe as a launchd user agent. Safe to re-run.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL="com.stefan.breathe"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [[ ! -x "$ROOT/.venv/bin/breathe" ]]; then
  echo "no venv yet -- creating one"
  command -v uv >/dev/null || { echo "install uv first: brew install uv"; exit 1; }
  uv venv --python 3.12 --managed-python --directory "$ROOT" >/dev/null
  uv pip install --directory "$ROOT" -e "$ROOT" >/dev/null
fi

if [[ ! -f "$HOME/.config/breathe/config.toml" ]]; then
  echo "no config yet. Run:"
  echo "   $ROOT/.venv/bin/breathe init --phone-mac <iphone-mac>"
  echo "   $ROOT/.venv/bin/breathe tokens"
  exit 1
fi

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
sed -e "s|__ROOT__|$ROOT|g" -e "s|__HOME__|$HOME|g" \
    "$ROOT/launchd/$LABEL.plist.template" > "$PLIST"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
launchctl enable "gui/$(id -u)/$LABEL"

echo "loaded $LABEL"
echo "   logs:   tail -f $HOME/Library/Logs/breathe.log"
echo "   status: $ROOT/.venv/bin/breathe status"
