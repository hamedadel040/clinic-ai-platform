#!/usr/bin/env bash
# Build the Clinic Agent desktop app: dashboard SPA first (the Tauri
# frontend is its production build), then the plain Tauri binary.
# Windows is the target (plain unsigned .exe, no installer — Hamed
# 2026-12-06); on Linux it builds the Linux binary instead. The macOS
# .dmg is built by CI. Run from apps/desktop/.
set -euo pipefail
cd "$(dirname "$0")"

echo "== dashboard build =="
npm --prefix ../dashboard run build

echo "== tauri build =="
export PATH="$HOME/.cargo/bin:$PATH"
cargo tauri build --no-bundle

echo "done — see src-tauri/target/release/clinic-agent-desktop(.exe)"
