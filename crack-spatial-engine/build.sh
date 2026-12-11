#!/usr/bin/env bash
# Cold build of the native crack spatial engine shared library.
# No cached artifacts are reused: callers (run_acceptance.sh) remove build/
# first; this script itself always relinks the single translation unit.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

mkdir -p build
CXX="${CXX:-g++}"
if ! command -v "$CXX" >/dev/null 2>&1; then
    CXX="clang++"
fi
if ! command -v "$CXX" >/dev/null 2>&1; then
    echo "ERROR: no C++ compiler found (set CXX=g++|clang++)" >&2
    exit 1
fi

echo "[build] compiler: $($CXX --version | head -1)"
echo "[build] compiling src/crack_engine.cpp -> build/libcrackengine.so"
$CXX -std=c++17 -O3 -Wall -Wextra -Wpedantic -fPIC \
    -shared src/crack_engine.cpp \
    -o build/libcrackengine.so

# The exported C ABI symbols must be present even with hidden visibility.
if command -v nm >/dev/null 2>&1; then
    if nm -D build/libcrackengine.so | grep -q ' T ce_query_batch$'; then
        echo "[build] ABI symbol ce_query_batch exported"
    else
        echo "ERROR: ce_query_batch not exported" >&2
        exit 1
    fi
fi
ls -lh build/libcrackengine.so
echo "[build] OK"
