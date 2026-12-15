#!/usr/bin/env bash
# Runs the factory board as a launchd service on this Mac: it starts at login, restarts when it
# dies and keeps running when the terminal that started it closes. Run it again after moving the
# repository; `--remove` takes the service away.
#
# Run it from a clean clone of main that only the board uses, not from the checkout you develop in:
# the board updates itself from its app bar (git merge --ff-only origin/main, then a restart), and it
# does that only for a clean checkout of main.
set -euo pipefail

LABEL="com.software-factory.board"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/software-factory-board.log"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON="$(command -v python3)"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
if [ "${1:-}" = "--remove" ]; then
  rm -f "$PLIST"
  echo "Board-Dienst entfernt."
  exit 0
fi

# gh (GitHub CLI) and git must be found from inside launchd, which starts with a bare PATH.
SERVICE_PATH="$(dirname "$(command -v gh)"):$(dirname "$(command -v git)"):/usr/bin:/bin:/usr/sbin:/sbin"

mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"
cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$PYTHON</string><string>-m</string><string>factory</string><string>board</string></array>
  <key>WorkingDirectory</key><string>$REPO</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$SERVICE_PATH</string>
    <key>HOME</key><string>$HOME</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
PLIST

# Spotlight would index the self-hosted runners' checkouts and build output, which change with every job (on a Mac
# with 15 runners mds_stores took a quarter of a CPU). A .metadata_never_index file in each runner's _work folder
# keeps it out, without sudo. The board does the same at every start and for every runner it adds.
if [ "$(uname)" = "Darwin" ]; then
  (cd "$REPO" && "$PYTHON" -c 'from factory import runners
done = runners.spotlight_off_everywhere()
if done:
    print("Spotlight indexiert die Arbeitsordner dieser Runner nicht mehr: " + ", ".join(done))') || true
fi

launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Board läuft als Dienst $LABEL (Log: $LOG)."

# The board can only update itself in a clean checkout of main: say so now, not when an update is due.
BRANCH="$(git -C "$REPO" symbolic-ref --short -q HEAD || true)"
MAIN="$(git -C "$REPO" symbolic-ref --short -q refs/remotes/origin/HEAD 2>/dev/null | sed 's|^origin/||' || true)"
MAIN="${MAIN:-main}"
if [ "$BRANCH" != "$MAIN" ] || [ -n "$(git -C "$REPO" status --porcelain --untracked-files=no 2>/dev/null)" ]; then
  echo "Hinweis: $REPO ist kein sauberer Checkout von $MAIN (Branch: ${BRANCH:-keiner})."
  echo "Das Board zeigt dann an, wenn es veraltet ist, kann sich aber nicht selbst aktualisieren."
  echo "Am einfachsten läuft es aus einem eigenen Klon: git clone <url> ~/software-factory-board"
fi
