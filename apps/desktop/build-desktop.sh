#!/usr/bin/env bash
# Build the Clinic Agent desktop app: dashboard SPA first (the Tauri
# frontend is its production build), then the Tauri bundle.
# Windows is the target (NSIS installer); on Linux it builds the Linux
# bundle instead. Run from apps/desktop/.
set -euo pipefail
cd "$(dirname "$0")"

echo "== dashboard build =="
npm --prefix ../dashboard run build

echo "== tauri build =="
export PATH="$HOME/.cargo/bin:$PATH"
cargo tauri build

echo "done — see src-tauri/target/release/bundle/"
