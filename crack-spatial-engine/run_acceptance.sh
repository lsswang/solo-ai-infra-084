#!/usr/bin/env bash
#
# run_acceptance.sh — 从无缓存冷编译起步的完整验收：
#   1) 删除 build/ 并重新编译原生引擎（不使用任何缓存产物）
#   2) 运行准确性 + 签发台业务单元测试（19 项）
#   3) 运行单片叶片连环核验演示
#   4) 运行全量压测/对拍/五回打包并执行硬阈值判定
#
# 任何一步失败即非零退出；完整日志写入 results/acceptance.log。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
mkdir -p results
LOG="results/acceptance.log"
: > "$LOG"

export PYTHONPATH="$ROOT/python${PYTHONPATH:+:$PYTHONPATH}"
# 压测进程内也会尝试 sched_setaffinity 绑核；这里再用 taskset 兜底一核。
PIN_CMD=""
if command -v taskset >/dev/null 2>&1 && [ -r /proc/self/status ]; then
    PIN_CMD="taskset -c 0"
fi

{
    echo "############################################################"
    echo "# crack-spatial-engine acceptance $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "# host: $(uname -a)"
    echo "# python: $(python3 --version 2>&1)"
    echo "############################################################"

    echo; echo "== [1/4] 冷编译原生引擎（rm -rf build） =="
    rm -rf build
    bash build.sh

    echo; echo "== [2/4] 单元/验收测试（准确性 + 签发台业务） =="
    python3 -m unittest discover -s tests -t "$ROOT" -v

    echo; echo "== [3/4] 单片叶片连环核验演示 =="
    python3 scripts/chain_demo.py

    echo; echo "== [4/4] 全量压测：40k + 8 轮 + 12k 查询，五回打包 P50/长尾 =="
    # shellcheck disable=SC2086
    $PIN_CMD python3 bench/benchmark.py

    echo; echo "############################################################"
    echo "# ACCEPTANCE ALL GREEN"
    echo "# 报告: results/benchmark_report.json / results/benchmark_summary.md"
    echo "############################################################"
} 2>&1 | tee "$LOG"

# pipefail 已开启；若 tee 之外的管道前段失败，脚本以非零退出。
