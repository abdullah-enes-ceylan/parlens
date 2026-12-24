#!/usr/bin/env bash
# Parlens service starter for macOS and Linux.
# - Run with no arguments: starts the service in the background and opens the viewer;
#   if it is already running, shows a short menu to open, restart or stop it.
# - Run with arguments: ./parlens-service.sh start | stop | restart | status
# - To start it at every login: ./parlens-service.sh autostart (and autostart --remove)
# Tip (macOS): duplicate or symlink this file as Parlens-Service.command to double-click from Finder.

set -u

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

SUB=service
run_parlens() {
  if [ -x "$DIR/.venv/bin/python" ]; then
    "$DIR/.venv/bin/python" -m parlens "$SUB" "$@"
  elif [ -x "$DIR/.venv/bin/python3" ]; then
    "$DIR/.venv/bin/python3" -m parlens "$SUB" "$@"
  elif command -v parlens >/dev/null 2>&1; then
    parlens "$SUB" "$@"
  elif command -v python3 >/dev/null 2>&1; then
    python3 -m parlens "$SUB" "$@"
  else
    echo "Parlens / Python 3 was not found."
    echo "How to install it: https://pypi.org/project/parlens/"
    echo "Or keep this script next to your .venv folder."
    return 1
  fi
}

if [ -z "${PARLENS_CONFIG:-}" ] && [ -f "$DIR/config.json" ]; then
  export PARLENS_CONFIG="$DIR/config.json"
fi

if [ "$#" -gt 0 ]; then
  if [ "$1" = "autostart" ]; then
    SUB=autostart
    shift
  fi
  run_parlens "$@"
  exit $?
fi

if ! run_parlens status >/dev/null 2>&1; then
  echo "Starting the Parlens service..."
  run_parlens start --open
  exit $?
fi

run_parlens status
echo ""
echo "  1  Open the viewer"
echo "  2  Restart the service"
echo "  3  Stop the service"
echo "  4  Close"
echo ""
printf "Choose 1-4: "
read -r choice

case "$choice" in
  1)
    run_parlens start --open
    ;;
  2)
    run_parlens restart --open
    ;;
  3)
    run_parlens stop
    ;;
  4|"")
    exit 0
    ;;
  *)
    echo "Invalid choice: $choice"
    exit 1
    ;;
esac
