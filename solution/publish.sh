#!/bin/bash
set -euo pipefail

# Reference solution entrypoint. The base image ships publisher/ empty by
# design (see environment/Dockerfile); this materializes the reference
# publisher at the path instruction.md defines and runs it once as a smoke
# check. tests/test.sh (run separately by the harness) is the actual grader —
# it re-runs `npm run report` itself and checks the full set of functional
# criteria — so this script only needs to prove the reference solution is in
# place and executes end-to-end.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_ROOT="${APP_ROOT:-/app}"

mkdir -p "$APP_ROOT/publisher"
cp "$SCRIPT_DIR/release-publisher.mjs" "$APP_ROOT/publisher/release-publisher.mjs"

cd "$APP_ROOT"
npm run report
