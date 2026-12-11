#!/usr/bin/env python3
"""
benchmark.py — Hard-performance and full-parity acceptance driver.

Workload (defaults match the acceptance brief):
    40,000 initial points -> 8 add/hide rounds -> 12,000 batch radius queries.

Measured, with the process pinned to one CPU core when the platform allows:
  * build cost   : native library load + initial load + version-0 KD build;
  * update cost  : per-round marshalling + ingestion + snapshot rebuild;
  * query cost   : KD-tree batch kernel samples (forward + negative-stride
                   reverse) and the C++ full-table-scan contrast;
  * packaged pass (the acceptance metric): parameter marshalling + one
                   ctypes batch call + Python business decision loop +
                   SQLite sealed-order bulk commit, run 5 times per layout;
  * P50 / P95 / max tail per layout;
  * exact parity of the FULL 12k batch against the pure-Python oracle
    (forward, reversed-stride mapping and C++ scan);
  * pure-Python full-scan reference time for the speed-up ratio;
  * peak resident memory (must stay <= 128 MiB).

Outputs:
    results/benchmark_report.json   machine-readable
    results/benchmark_summary.md   human-readable verdict
Exit code 0 only when every acceptance threshold holds.
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import sqlite3
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

from crackdesk.native import NativeEngine, marshal_queries  # noqa: E402
from crackdesk.baseline import baseline_batch  # noqa: E402
from crackdesk.scenario import Scenario, SEED, INITIAL_N, ROUNDS, QUERY_N  # noqa: E402
from crackdesk.desk import ReleaseDesk  # noqa: E402

RESULTS_DIR = ROOT / "results"
# Per-pass ledgers are disposable benchmark artifacts.  /workspace is a
# virtiofs shared mount in this environment (SQLite commit is several x
# slower there), so the stress DBs live on the local filesystem by default;
# set CRACK_BENCH_DB_DIR to override (e.g. a directory under the repo).
DB_DIR = Path(os.environ.get("CRACK_BENCH_DB_DIR", "/tmp/crack-spatial-bench-dbs"))
EVIDENCE_DIR = RESULTS_DIR / "bench_dbs"
REPORT_JSON = RESULTS_DIR / "benchmark_report.json"
REPORT_MD = RESULTS_DIR / "benchmark_summary.md"

PASS_LIMIT_S = 0.15
SPEEDUP_MIN = 50.0
RSS_LIMIT_KIB = 128 * 1024  # 128 MiB


def perf() -> float:
    return time.perf_counter()


def percentile_linear(sorted_values: list[float], p: float) -> float:
    """Linear-interpolated percentile (p in [0,100]); input gets sorted."""
    if not sorted_values:
        return 0.0
    xs = sorted(sorted_values)
    if len(xs) == 1:
        return xs[0]
    pos = (len(xs) - 1) * (p / 100.0)
    lo = int(pos)
    hi = min(lo + 1, len(xs) - 1)
    frac = pos - lo
    return xs[lo] + (xs[hi] - xs[lo]) * frac


def pin_one_core() -> int | None:
    """Best-effort single-core pinning for the '一核' measurement."""
    try:
        os.sched_setaffinity(0, {0})
        return 0
    except (AttributeError, OSError):
        try:
            os.sched_setaffinity(0, {os.cpu_count() - 1})
            return os.cpu_count() - 1
        except (AttributeError, OSError):
            return None


def rows_of(c, s, i) -> list[tuple[int, int, int]]:
    return [(int(c[k]), int(s[k]), int(i[k])) for k in range(len(c))]


def first_mismatch(actual, expected):
    for k, (a, e) in enumerate(zip(actual, expected)):
        if a != e:
            return {"index": k, "actual": a, "expected": e}
    if len(actual) != len(expected):
        return {"length": (len(actual), len(expected))}
    return None


def remove_db_artifacts(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        try:
            p.unlink()
        except FileNotFoundError:
            pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--initial-n", type=int, default=INITIAL_N)
    ap.add_argument("--rounds", type=int, default=ROUNDS)
    ap.add_argument("--query-n", type=int, default=QUERY_N)
    ap.add_argument("--passes", type=int, default=5)
    ap.add_argument("--seed", type=int, default=SEED)
    args = ap.parse_args()

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    DB_DIR.mkdir(parents=True, exist_ok=True)
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)

    pinned = pin_one_core()
    report: dict = {"schema": "crack-spatial-engine-benchmark/v1",
                    "seed": args.seed,
                    "thresholds": {"pass_limit_s": PASS_LIMIT_S,
                                   "speedup_min": SPEEDUP_MIN,
                                   "rss_limit_kib": RSS_LIMIT_KIB},
                    "machine": {
                        "platform": sys.platform,
                        "python": sys.version.split()[0],
                        "machine_arch": os.uname().machine,
                        "cpu_count_system": os.cpu_count(),
                        "pinned_core": pinned,
                        "pid": os.getpid(),
                    }}

    # ------------------------------------------------------------------
    # 1) Deterministic scenario (data generation is not part of the
    #    engine build/update/query timings).
    # ------------------------------------------------------------------
    t0 = perf()
    sc = Scenario(seed=args.seed, initial_n=args.initial_n,
                  rounds=args.rounds, query_n=args.query_n)
    report["scenario_generate_s"] = perf() - t0
    report["workload"] = sc.counts()
    nq = sc.query_n

    # ------------------------------------------------------------------
    # 2) 建库: library load + initial scan marshalling + version-0 tree.
    # ------------------------------------------------------------------
    t_lib0 = perf()
    eng = NativeEngine()
    library_load_s = perf() - t_lib0
    report["machine"]["engine_version"] = eng.version_string()

    t_build0 = perf()
    eng.load_initial(
        [p.x for p in sc.initial_points],
        [p.y for p in sc.initial_points],
        [p.z for p in sc.initial_points],
        [p.id for p in sc.initial_points],
        [p.sev for p in sc.initial_points],
    )
    initial_build_s = perf() - t_build0
    report["build"] = {
        "library_load_s": library_load_s,
        "initial_load_and_index_s": initial_build_s,
        "build_total_s": library_load_s + initial_build_s,
        "note": "initial_load includes Python->int64 marshalling and the "
                "version-0 widest-spread KD-tree build",
    }

    # ------------------------------------------------------------------
    # 3) 更新: eight rounds of add/hide ingestion + per-version rebuild.
    # ------------------------------------------------------------------
    round_timings = []
    update_total = 0.0
    for ev in sc.rounds:
        t = perf()
        eng.apply_round(ev.round, ev.adds, ev.hide_ids)
        dt = perf() - t
        update_total += dt
        round_timings.append({
            "round": ev.round, "adds": len(ev.adds),
            "hides": len(ev.hide_ids), "seconds": dt,
        })
    report["update"] = {"rounds": round_timings, "update_total_s": update_total}
    report["engine_stats"] = eng.stats()

    # Canonical query buffers (marshal once for kernel/parity sections).
    t = perf()
    Q = marshal_queries(sc.queries)
    canonical_marshal_s = perf() - t
    report["marshal_canonical_12k_s"] = canonical_marshal_s

    # ------------------------------------------------------------------
    # 4) Exact pure-Python reference over the FINAL active table, plus the
    #    full-batch parity check for every native path/layout.
    # ------------------------------------------------------------------
    active_latest = sc.active_at(sc.round_count)
    t = perf()
    base_res = baseline_batch(active_latest, sc.queries)
    baseline_s = perf() - t
    report["reference"] = {
        "implementation": "pure-python full-table scan, arbitrary-precision ints",
        "queries": nq,
        "active_points_scanned_per_query": len(active_latest),
        "point_checks_total": len(active_latest) * nq,
        "seconds": baseline_s,
        "checks_per_second": len(active_latest) * nq / baseline_s,
    }

    # Forward contiguous KD path + parity.
    t = perf()
    cf, cs, ci = eng.query_batch(*Q)
    kd_fwd_once_s = perf() - t
    native_fwd = rows_of(cf, cs, ci)
    mism_fwd = first_mismatch(native_fwd, base_res)

    # Reverse negative-stride slice path; outputs map back to logical order.
    t = perf()
    cr, rs, ri = eng.query_batch(
        *Q, strides=(-1, -1, -1, -1), origins=(nq - 1, nq - 1, nq - 1, nq - 1))
    kd_rev_once_s = perf() - t
    rev_rows = rows_of(cr, rs, ri)
    native_rev_logical = [rev_rows[nq - 1 - k] for k in range(nq)]
    mism_rev = first_mismatch(native_rev_logical, base_res)

    # C++ full-table-scan contrast + parity (timed as one sample).
    t = perf()
    cc, cse, cid = eng.query_batch(*Q, use_scan=True)
    scan_once_s = perf() - t
    native_scan = rows_of(cc, cse, cid)
    mism_scan = first_mismatch(native_scan, base_res)

    report["parity_full_batch"] = {
        "queries": nq,
        "baseline_vs_kdtree_forward": mism_fwd is None,
        "baseline_vs_kdtree_reverse_stride": mism_rev is None,
        "baseline_vs_cpp_scan": mism_scan is None,
        "first_mismatch_fwd": mism_fwd,
        "first_mismatch_rev": mism_rev,
        "first_mismatch_scan": mism_scan,
    }

    # ------------------------------------------------------------------
    # 5) Query kernel micro-benchmark (pre-marshalled buffers).
    # ------------------------------------------------------------------
    def timed_calls(fn, iters: int, warmup: int = 2):
        for _ in range(warmup):
            fn()
        samples = []
        for _ in range(iters):
            t = perf()
            fn()
            samples.append(perf() - t)
        return samples

    kd_fwd_samples = timed_calls(lambda: eng.query_batch(*Q), iters=21)
    kd_rev_samples = timed_calls(
        lambda: eng.query_batch(*Q, strides=(-1, -1, -1, -1),
                                origins=(nq - 1, nq - 1, nq - 1, nq - 1)),
        iters=21,
    )
    scan_samples = [scan_once_s] + timed_calls(
        lambda: eng.query_batch(*Q, use_scan=True), iters=2, warmup=0)

    def kernel_block(samples):
        return {
            "samples_s": samples,
            "p50_s": percentile_linear(samples, 50),
            "p95_s": percentile_linear(samples, 95),
            "min_s": min(samples), "max_s": max(samples),
            "batch_queries": nq,
            "queries_per_second_p50": nq / percentile_linear(samples, 50),
        }

    kf = kernel_block(kd_fwd_samples)
    kr = kernel_block(kd_rev_samples)
    ks = kernel_block(scan_samples)
    report["query_kernel"] = {
        "kdtree_forward_contig": kf,
        "kdtree_reverse_stride": kr,
        "cpp_full_scan_contrast": ks,
        "kdtree_vs_scan_p50_speedup": ks["p50_s"] / kf["p50_s"],
        "baseline_vs_kdtree_p50_speedup": baseline_s / kf["p50_s"],
    }

    # ------------------------------------------------------------------
    # 6) Packaged end-to-end passes: marshal + FFI + desk + SQLite commit.
    #    Five repeats per layout, fresh sealed ledger DB each pass.
    # ------------------------------------------------------------------
    def packaged_pass(layout: str, k: int) -> dict:
        db_path = DB_DIR / f"{layout}_pass{k}.db"
        remove_db_artifacts(db_path)

        t_all0 = perf()
        # (a) parameter marshalling: canonical int64 SoA buffers rebuilt from
        #     the Python query queue on every pass.
        qarr = marshal_queries(sc.queries)
        t_marshal = perf()

        # (b) one cross-language batch call; reverse layout is a negative
        #     stride view over the same canonical buffers (zero copy).
        if layout == "forward":
            strides = (1, 1, 1, 1)
            origins = (0, 0, 0, 0)
            canonical_index = lambda i: i
        else:
            strides = (-1, -1, -1, -1)
            origins = (nq - 1, nq - 1, nq - 1, nq - 1)
            canonical_index = lambda i: nq - 1 - i
        oc, om, oid = eng.query_batch(*qarr, strides=strides, origins=origins)
        t_ffi = perf()

        # Align business attributes to the ENGINE INPUT order: for the
        # reversed stride layout row i reads canonical query n-1-i.
        index_map = [canonical_index(i) for i in range(nq)]
        in_queries = [sc.queries[ci] for ci in index_map]
        in_blades = [sc.blade_sn[ci] for ci in index_map]
        in_cycles = [sc.fatigue_cycles[ci] for ci in index_map]
        in_locks = [sc.isolation_lock[ci] for ci in index_map]

        # (c) upper desk: open ledger (schema + sealing triggers), evaluate
        #     every window with the shared business rules and bulk-persist
        #     orders + audit rows in one transaction.
        desk = ReleaseDesk(db_path, ndt_slots=nq)
        batch_info = desk.issue_batch_packed(
            wo_prefix=f"BENCH-{layout[0].upper()}{k}",
            scan_version=sc.round_count,
            queries=in_queries, blades=in_blades,
            counts=oc, max_severities=om, min_ids=oid,
            fatigue_cycles=in_cycles, isolation_locks=in_locks,
            write_audit=True,
        )
        desk.close()
        t_end = perf()

        return {
            "pass": k,
            "total_s": t_end - t_all0,
            "marshal_s": t_marshal - t_all0,
            "ffi_batch_s": t_ffi - t_marshal,
            "desk_and_db_s": t_end - t_ffi,
            "db_path": str(db_path),
            "orders": batch_info["rows"],
            "released_slots_consumed": batch_info["released"],
            "audit_rows": batch_info["audit_rows"],
            "decision_counts": batch_info["decision_counts"],
        }

    packaged = {}
    for layout in ("forward", "reverse"):
        recs = []
        for k in range(1, args.passes + 1):
            rec = packaged_pass(layout, k)
            rec["total_ms"] = rec["total_s"] * 1000.0
            rec["marshal_ms"] = rec["marshal_s"] * 1000.0
            rec["ffi_batch_ms"] = rec["ffi_batch_s"] * 1000.0
            rec["desk_and_db_ms"] = rec["desk_and_db_s"] * 1000.0
            print(f"  [pass] {layout:7s} #{k}: {rec['total_ms']:7.2f} ms "
                  f"(marshal {rec['marshal_ms']:5.2f} / ffi {rec['ffi_batch_ms']:6.2f} "
                  f"/ desk+db {rec['desk_and_db_ms']:6.2f})", flush=True)
            recs.append(rec)
        totals = [r["total_s"] for r in recs]
        packaged[layout] = {
            "records": recs,
            "samples_s": totals,
            "p50_s": percentile_linear(totals, 50),
            "p95_s": percentile_linear(totals, 95),
            "max_s": max(totals),
            "min_s": min(totals),
            "mean_s": statistics.fmean(totals),
            "median_marshal_s": statistics.median(r["marshal_s"] for r in recs),
            "median_ffi_s": statistics.median(r["ffi_batch_s"] for r in recs),
            "median_desk_db_s": statistics.median(r["desk_and_db_s"] for r in recs),
        }
    report["packaged_passes"] = packaged

    # ------------------------------------------------------------------
    # 7) Ledger integrity spot check on a generated benchmark DB.
    # ------------------------------------------------------------------
    probe_db = DB_DIR / f"forward_pass{args.passes}.db"
    integrity = {"db": str(probe_db), "db_dir": str(DB_DIR)}
    if probe_db.exists():
        con = sqlite3.connect(str(probe_db))
        integrity["orders"] = con.execute(
            "SELECT COUNT(*) FROM work_orders").fetchone()[0]
        integrity["audit_rows"] = con.execute(
            "SELECT COUNT(*) FROM audit_log").fetchone()[0]
        try:
            con.execute("UPDATE work_orders SET decision='X' WHERE rowid=1")
            integrity["trigger_blocks_update"] = False
        except sqlite3.DatabaseError:
            integrity["trigger_blocks_update"] = True
        con.rollback()
        con.close()
        # Keep one sealed-ledger sample alongside the reports as evidence.
        import shutil
        evidence_db = EVIDENCE_DIR / f"probe_forward_pass{args.passes}.db"
        shutil.copy2(probe_db, evidence_db)
        integrity["evidence_copy"] = str(evidence_db.relative_to(ROOT))
    report["db_integrity"] = integrity

    # ------------------------------------------------------------------
    # 8) Memory high-water mark of this single resident process.
    # ------------------------------------------------------------------
    ru = resource.getrusage(resource.RUSAGE_SELF)
    rss_kib = int(ru.ru_maxrss)  # Linux: kilobytes
    report["memory"] = {"ru_maxrss_kib": rss_kib,
                        "ru_maxrss_mib": round(rss_kib / 1024.0, 2),
                        "limit_kib": RSS_LIMIT_KIB,
                        "ok": rss_kib <= RSS_LIMIT_KIB}

    eng.close()

    # ------------------------------------------------------------------
    # 9) Verdict against every acceptance threshold.
    # ------------------------------------------------------------------
    parity_ok = all(report["parity_full_batch"][k]
                    for k in ("baseline_vs_kdtree_forward",
                              "baseline_vs_kdtree_reverse_stride",
                              "baseline_vs_cpp_scan"))
    time_ok = all(packaged[L]["max_s"] <= PASS_LIMIT_S for L in packaged)
    speedup = {}
    speedup_ok = True
    for layout in ("forward", "reverse"):
        p50 = packaged[layout]["p50_s"]
        worst = packaged[layout]["max_s"]
        sp_p50 = baseline_s / p50
        sp_worst = baseline_s / worst
        speedup[layout] = {"baseline_s": baseline_s,
                            "packaged_p50_s": p50,
                            "packaged_worst_s": worst,
                            "speedup_vs_p50": sp_p50,
                            "speedup_vs_worst_pass": sp_worst}
        if sp_p50 < SPEEDUP_MIN or sp_worst < SPEEDUP_MIN:
            speedup_ok = False
    report["speedup_vs_python_reference"] = speedup
    mem_ok = report["memory"]["ok"]
    integrity_ok = integrity.get("orders") == nq and integrity.get(
        "trigger_blocks_update") is True

    overall = parity_ok and time_ok and speedup_ok and mem_ok and integrity_ok
    report["verdict"] = {
        "parity_full_batch_ok": parity_ok,
        "all_passes_within_0p15s": time_ok,
        "speedup_ge_50_both_layouts": speedup_ok,
        "rss_within_128mib": mem_ok,
        "ledger_integrity_ok": integrity_ok,
        "overall_pass": overall,
    }

    REPORT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    write_markdown(report)
    print_summary(report)
    print(f"\nReport written: {REPORT_JSON}")
    print(f"Summary      : {REPORT_MD}")
    print("ACCEPTANCE BENCHMARK:", "PASS" if overall else "FAIL")
    return 0 if overall else 1


def _ms(x: float) -> str:
    return f"{x * 1000:.2f}"


def write_markdown(r: dict) -> None:
    w = []
    w.append("# 压测与验收报告（crack-spatial-engine）\n")
    c0 = r["workload"]
    w.append(f"- 随机种子 {r['seed']}；规模：初始 {c0['initial']:,} 点 / "
             f"{c0['rounds']} 轮增删 / {r['reference']['queries']:,} 条查询")
    w.append(f"- 机器：{r['machine']['platform']} / {r['machine']['machine_arch']} "
              f"/ Python {r['machine']['python']} / 绑定核 {r['machine']['pinned_core']}")
    w.append(f"- 引擎：`{r['machine']['engine_version']}`；进程 PID {r['machine']['pid']}\n")

    c = r["workload"]
    w.append("## 1. 工作负载与拆报耗时\n")
    w.append("| 阶段 | 数值 |")
    w.append("|---|---|")
    w.append(f"| 初始点 | {c['initial']:,} |")
    w.append(f"| 复检轮次 | {c['rounds']} |")
    w.append(f"| 八轮新增 | {c['added']:,} |")
    w.append(f"| 八轮屏蔽 | {c['hidden_events']:,} |")
    w.append(f"| 表内总存点 | {c['stored']:,} |")
    w.append(f"| 最新版活性点 | {c['active_latest']:,} |")
    w.append(f"| 批量查询数 | {r['reference']['queries']:,} |")
    w.append(f"| 场景生成 | {_ms(r['scenario_generate_s'])} ms |")
    w.append(f"| **建库**（初始封送+version0 KD） | **{_ms(r['build']['initial_load_and_index_s'])} ms** |")
    w.append(f"| **更新**（八轮封送+入表+快照重建合计） | **{_ms(r['update']['update_total_s'])} ms** |")
    for rt in r["update"]["rounds"]:
        w.append(f"| 　第{rt['round']}轮 +{rt['adds']}/藏{rt['hides']} | {_ms(rt['seconds'])} ms |")
    es = r["engine_stats"]
    w.append(f"| 引擎快照树 | {es['trees_built']} 棵 / {es['tree_nodes_total']:,} 节点 |")
    w.append("")

    w.append("## 2. 准确性（全量 12,000 条 × 最终版，对拍纯 Python 任意精度基线）\n")
    p = r["parity_full_batch"]
    w.append("| 路径 | 与基线完全一致 |")
    w.append("|---|---|")
    w.append(f"| KD 树 + 正序连续 SoA | {'✅' if p['baseline_vs_kdtree_forward'] else '❌'} |")
    w.append(f"| KD 树 + 逆序负跨步切片 | {'✅' if p['baseline_vs_kdtree_reverse_stride'] else '❌'} |")
    w.append(f"| C++ 全表扫对照 | {'✅' if p['baseline_vs_cpp_scan'] else '❌'} |")
    w.append("")

    ref = r["reference"]
    w.append("## 3. 查询内核（预封送缓冲，21 次采样 P50）\n")
    k = r["query_kernel"]
    w.append("| 路径 | P50 (ms) | P95 (ms) | 最大 (ms) | 查询/s |")
    w.append("|---|---:|---:|---:|---:|")
    w.append(f"| KD 正序 | {_ms(k['kdtree_forward_contig']['p50_s'])} | "
              f"{_ms(k['kdtree_forward_contig']['p95_s'])} | "
              f"{_ms(k['kdtree_forward_contig']['max_s'])} | "
              f"{k['kdtree_forward_contig']['queries_per_second_p50']:,.0f} |")
    w.append(f"| KD 逆序跨步 | {_ms(k['kdtree_reverse_stride']['p50_s'])} | "
              f"{_ms(k['kdtree_reverse_stride']['p95_s'])} | "
              f"{_ms(k['kdtree_reverse_stride']['max_s'])} | "
              f"{k['kdtree_reverse_stride']['queries_per_second_p50']:,.0f} |")
    sc = k["cpp_full_scan_contrast"]
    w.append(f"| C++ 全表扫对照 | {_ms(sc['p50_s'])} | — | {_ms(sc['max_s'])} | "
              f"{sc['queries_per_second_p50']:,.0f} |")
    w.append(f"\nKD 相对 C++ 全表扫 P50 加速：**{k['kdtree_vs_scan_p50_speedup']:.1f}×**\n")

    w.append("## 4. 打包单趟（封送 + 跨语言调用 + 工单落库）连跑五回\n")
    w.append("| 布局 | 各趟 (ms) | P50 (ms) | P95 (ms) | 长尾 max (ms) | 判定 ≤150ms |")
    w.append("|---|---|---:|---:|---:|:---:|")
    for layout, label in (("forward", "正序连续"), ("reverse", "逆序跨步")):
        pk = r["packaged_passes"][layout]
        samples = ", ".join(f"{_ms(x)}" for x in pk["samples_s"])
        ok = "✅" if pk["max_s"] <= PASS_LIMIT_S else "❌"
        w.append(f"| {label} | {samples} | **{_ms(pk['p50_s'])}** | "
                 f"{_ms(pk['p95_s'])} | {_ms(pk['max_s'])} | {ok} |")
    w.append("")
    w.append("分段中位数（P50 趟口径见 JSON）：\n")
    w.append("| 布局 | 封送 ms | FFI 批量 ms | 签发台+SQLite ms |")
    w.append("|---|---:|---:|---:|")
    for layout, label in (("forward", "正序"), ("reverse", "逆序")):
        pk = r["packaged_passes"][layout]
        w.append(f"| {label} | {_ms(pk['median_marshal_s'])} | "
                  f"{_ms(pk['median_ffi_s'])} | {_ms(pk['median_desk_db_s'])} |")
    w.append("")

    w.append("## 5. 相对纯 Python 解释型参照的加速比\n")
    w.append(f"纯 Python 全表扫 12,000 查询 / 每查询 {ref['active_points_scanned_per_query']:,} 点"
             f"（共 {ref['point_checks_total']:,} 次精确检查）：**{ref['seconds']:.3f} s**"
             f"（{ref['checks_per_second']:,.0f} 检查/s）。\n")
    w.append("| 布局 | Python 参照 (s) | 打包 P50 (s) | 加速比(对P50) | 加速比(对最差趟) | ≥50× |")
    w.append("|---|---:|---:|---:|---:|:---:|")
    for layout, label in (("forward", "正序"), ("reverse", "逆序")):
        sp = r["speedup_vs_python_reference"][layout]
        ok = "✅" if sp["speedup_vs_p50"] >= SPEEDUP_MIN and sp["speedup_vs_worst_pass"] >= SPEEDUP_MIN else "❌"
        w.append(f"| {label} | {sp['baseline_s']:.3f} | {sp['packaged_p50_s']:.4f} | "
                  f"**{sp['speedup_vs_p50']:.1f}×** | {sp['speedup_vs_worst_pass']:.1f}× | {ok} |")
    w.append("")

    m = r["memory"]
    w.append("## 6. 资源与台账完整性\n")
    w.append(f"- 单进程常驻峰值 RSS：**{m['ru_maxrss_mib']:.2f} MiB** "
             f"（上限 128 MiB）：{'✅' if m['ok'] else '❌'}")
    ig = r["db_integrity"]
    w.append(f"- 压测库 `{ig.get('db')}`：工单 {ig.get('orders')} 行、审计 {ig.get('audit_rows')} 行；"
             f"封存触发器拦截 UPDATE：{'✅' if ig.get('trigger_blocks_update') else '❌'}")
    w.append("")
    v = r["verdict"]
    w.append("## 7. 总判定\n")
    for key, label in (
        ("parity_full_batch_ok", "全量准确性一致（正/逆/扫描）"),
        ("all_passes_within_0p15s", "十趟打包全部 ≤ 0.15 s"),
        ("speedup_ge_50_both_layouts", "正逆布局相对 Python 参照均 ≥ 50×"),
        ("rss_within_128mib", "常驻内存 ≤ 128 MiB"),
        ("ledger_integrity_ok", "工单落库与封存触发器完整"),
    ):
        w.append(f"- {'✅ PASS' if v[key] else '❌ FAIL'} — {label}")
    w.append(f"\n# 最终结论：**{'PASS' if v['overall_pass'] else 'FAIL'}**\n")
    REPORT_MD.write_text("\n".join(w), encoding="utf-8")


def print_summary(r: dict) -> None:
    print("\n================ BENCHMARK SUMMARY ================")
    print(f"build initial+index : {r['build']['initial_load_and_index_s']*1000:8.2f} ms")
    print(f"update 8 rounds total: {r['update']['update_total_s']*1000:8.2f} ms")
    ref = r["reference"]
    print(f"python baseline     : {ref['seconds']:8.3f} s "
          f"({ref['point_checks_total']/1e6:.0f}M checks)")
    pk = r["packaged_passes"]
    for layout in ("forward", "reverse"):
        p = pk[layout]
        sp = r["speedup_vs_python_reference"][layout]
        print(f"{layout:7s} packaged P50={p['p50_s']*1000:7.2f} ms "
              f"P95={p['p95_s']*1000:7.2f} max={p['max_s']*1000:7.2f} ms | "
              f"speedup P50={sp['speedup_vs_p50']:7.1f}x worst={sp['speedup_vs_worst_pass']:7.1f}x")
    k = r["query_kernel"]
    print(f"kernel KD fwd P50  : {k['kdtree_forward_contig']['p50_s']*1000:7.2f} ms ; "
          f"scan contrast P50 {k['cpp_full_scan_contrast']['p50_s']*1000:7.2f} ms")
    print(f"peak RSS            : {r['memory']['ru_maxrss_mib']:.2f} MiB")
    print(f"parity              : {r['parity_full_batch']}")
    print(f"verdict             : {r['verdict']}")
    print("===================================================\n")


if __name__ == "__main__":
    sys.exit(main())
