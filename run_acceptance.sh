#!/usr/bin/env bash
# Top-level entry point — the actual project lives in crack-spatial-engine/.
# Delegates to the cold-build + tests + chain demo + benchmark acceptance flow.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec bash "$ROOT/crack-spatial-engine/run_acceptance.sh" "$@"
