#!/usr/bin/env bash
# deploy/box-install.sh
# Installs taskhub systemd units on the worker host without enabling them.
# Usage:
#   bash deploy/box-install.sh [--dry-run] [--dest-dir <path>]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DRY_RUN=0
DEST_DIR="/etc/systemd/system"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run|-n)
      DRY_RUN=1
      shift
      ;;
    --dest-dir)
      DEST_DIR="$2"
      shift 2
      ;;
    --help|-h)
      echo "Usage: $0 [--dry-run] [--dest-dir <path>]"
      echo "Installs unit files without enabling them."
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

UNIT_FILES=()
for f in "$SCRIPT_DIR"/*.service "$SCRIPT_DIR"/*.timer; do
  if [[ -f "$f" ]]; then
    name="$(basename "$f")"
    UNIT_FILES+=("$name")
  fi
done

if [[ ${#UNIT_FILES[@]} -eq 0 ]]; then
  echo "No unit files found in $SCRIPT_DIR" >&2
  exit 1
fi

if [[ $DRY_RUN -eq 1 ]]; then
  echo "[box-install] Dry-run mode: listing units to install without enabling any:"
  for unit in "${UNIT_FILES[@]}"; do
    echo "  - $unit -> $DEST_DIR/$unit"
  done
  echo "[box-install] Total units: ${#UNIT_FILES[@]}"
  echo "[box-install] Units enabled: 0 (dry-run: enabled none)"
  exit 0
fi

echo "[box-install] Installing units to $DEST_DIR (without enabling)..."
mkdir -p "$DEST_DIR"
for unit in "${UNIT_FILES[@]}"; do
  cp "$SCRIPT_DIR/$unit" "$DEST_DIR/$unit"
  chmod 644 "$DEST_DIR/$unit"
  echo "  installed: $unit"
done

if command -v systemctl >/dev/null 2>&1; then
  systemctl daemon-reload || true
fi

echo "[box-install] Successfully installed ${#UNIT_FILES[@]} units."
echo "[box-install] Units enabled: 0 (units are installed but NOT enabled; enable them yourself with systemctl)"
exit 0
