#!/usr/bin/env python3
"""
chain_demo.py — 单片叶片连环核验的可运行演示（真实原生引擎 + SQLite 签发台）。

依次上演验收简报中的链路：
  1. 初检窗口：仅一条 sev=1 微裂纹           -> 放行 WO-DEMO-A01-V0
  2. 第八前的新一轮扫到压线 sev=5 裂纹        -> 扣留返修 WO-DEMO-A01-V1
  3. 裂纹评估不变（回放 v0 快照）+ 挂隔离锁   -> 隔离拒放 WO-DEMO-A01-LOCK
  4. 同一干净评估 + 探伤师名额扣空            -> 排队待检 WO-DEMO-A01-QUEUE
  5. 相邻无裂纹、疲劳循环与人手充足叶片        -> 放行 WO-DEMO-A02-OK
  6. 老单号重复签发 / 直接 UPDATE 均被拒绝并留痕；旧版次快照复查一致。

用法：PYTHONPATH=python python3 scripts/chain_demo.py
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

from crackdesk.native import NativeEngine  # noqa: E402
from crackdesk.scenario import Crack  # noqa: E402
from crackdesk.desk import (  # noqa: E402
    ReleaseDesk, SealedOrderError,
    RELEASED, DETAIN_REPAIR, ISOLATION_REJECT, QUEUE_PENDING,
)

DB_PATH = ROOT / "results" / "chain_demo" / "chain.db"


def line(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def main() -> int:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-journal", "-wal", "-shm"):
        p = Path(str(DB_PATH) + suffix)
        try:
            p.unlink()
        except FileNotFoundError:
            pass

    eng = NativeEngine()
    desk = ReleaseDesk(DB_PATH, ndt_slots=10)
    try:
        W = (1_000_000_000, 2_000_000_000, 0)
        R = 50_000
        q = (*W, R)

        # 初始版：窗口内仅一条距中心 1000nm 的 severity=1 微裂纹。
        eng.load_initial([W[0] + 1_000], [W[1]], [0], [5001], [1])
        r0 = eng.query(*q, version=0)
        line("阶段 0｜叶片 BLADE-A01 初检（v0，窗口半径 50000 nm）")
        print(f"引擎邻域结果 (count,max_sev,min_id) = {r0}")
        o0 = desk.issue(wo_no="WO-DEMO-A01-V0", blade_sn="BLADE-A01",
                        scan_version=0, q=q, result=r0,
                        fatigue_cycles=86_000, isolation_lock=False)
        print(f"签发 {o0['wo_no']}: {o0['decision_cn']}（{o0['decision']}）")
        print(f"  依据：{o0['reason']}")
        assert o0["decision"] == RELEASED

        # 新一轮：一条 sev=5 裂纹恰好落在半径压线（30000-40000 的 3-4-5）。
        new_crack = Crack(900_001, W[0] + 30_000, W[1] + 40_000, 0, 5, born=1)
        eng.apply_round(1, [new_crack], [])
        r1 = eng.query(*q, version=1)
        line("阶段 1｜上游新检出 severity=5 裂纹落入查询半径（v1，边界含点）")
        print(f"引擎邻域结果 = {r1}（新裂纹坐标距中心恰为 {R} nm，边界计入）")
        o1 = desk.issue(wo_no="WO-DEMO-A01-V1", blade_sn="BLADE-A01",
                        scan_version=1, q=q, result=r1,
                        fatigue_cycles=86_000, isolation_lock=False)
        print(f"签发 {o1['wo_no']}: {o1['decision_cn']}（{o1['decision']}）")
        print(f"  依据：{o1['reason']}")
        assert o1["decision"] == DETAIN_REPAIR

        # 裂纹评估未动：回放 v0 干净快照，仅挂隔离锁。
        r0b = eng.query(*q, version=0)
        assert r0b == r0
        line("阶段 2｜裂纹评估不变（回放 v0），仅挂航材隔离锁")
        o2 = desk.issue(wo_no="WO-DEMO-A01-LOCK", blade_sn="BLADE-A01",
                        scan_version=0, q=q, result=r0b,
                        fatigue_cycles=86_000, isolation_lock=True)
        print(f"签发 {o2['wo_no']}: {o2['decision_cn']}（{o2['decision']}）")
        print(f"  依据：{o2['reason']}")
        assert o2["decision"] == ISOLATION_REJECT

        # 同一干净评估，把无损探伤师名额扣空。
        desk.set_slots(0)
        line("阶段 3｜裂纹评估不变，无损探伤师名额扣空（pool=0）")
        o3 = desk.issue(wo_no="WO-DEMO-A01-QUEUE", blade_sn="BLADE-A01",
                        scan_version=0, q=q, result=r0b,
                        fatigue_cycles=86_000, isolation_lock=False)
        print(f"签发 {o3['wo_no']}: {o3['decision_cn']}（{o3['decision']}）")
        print(f"  依据：{o3['reason']}")
        assert o3["decision"] == QUEUE_PENDING

        # 相邻叶片 A02：无裂纹，疲劳循环与人手充足。
        desk.set_slots(10)
        q2 = (W[0] + 5_000_000, W[1], 0, R)
        r2 = eng.query(*q2, version=1)
        line("阶段 4｜相邻叶片 BLADE-A02 对照（无裂纹、循环充足、名额充足）")
        print(f"引擎邻域结果 = {r2}")
        o4 = desk.issue(wo_no="WO-DEMO-A02-OK", blade_sn="BLADE-A02",
                        scan_version=1, q=q2, result=r2,
                        fatigue_cycles=152_000, isolation_lock=False)
        print(f"签发 {o4['wo_no']}: {o4['decision_cn']}（{o4['decision']}）")
        print(f"  依据：{o4['reason']}")
        assert o4["decision"] == RELEASED

        # 封存与留痕核验。
        line("阶段 5｜老单永久封存与只读留痕核验")
        try:
            desk.issue(wo_no="WO-DEMO-A01-V0", blade_sn="BLADE-A01",
                       scan_version=0, q=q, result=r0,
                       fatigue_cycles=86_000, isolation_lock=False)
            raise AssertionError("重复签发封存单号应当被拒绝")
        except SealedOrderError as exc:
            print(f"重复签发被拒绝：{exc}")
        try:
            desk.conn.execute(
                "UPDATE work_orders SET decision='RELEASED' "
                "WHERE wo_no='WO-DEMO-A01-V1'")
            raise AssertionError("触发器应当阻止 UPDATE")
        except sqlite3.DatabaseError as exc:
            desk.conn.rollback()
            print(f"直接 UPDATE 被封存触发器拦截：{exc}")
        review = desk.review_snapshot("WO-DEMO-A01-V1", eng)
        print(f"旧版次快照复查 WO-DEMO-A01-V1：回放 v1 = {review['replayed']}，"
              f"与封存指标一致 = {review['match']}")
        assert review["match"]

        line("工单台账（按入库顺序）")
        rows = desk.conn.execute(
            "SELECT wo_no, blade_sn, scan_version, decision_cn, query_count, "
            "max_severity, min_crack_id FROM work_orders ORDER BY rowid"
        ).fetchall()
        print(f"{'工单号':24s} {'叶片':12s} {'版次':>4s} {'结论':10s} "
              f"{'计数':>4s} {'最高严重':>6s} {'最小编号':>10s}")
        for r in rows:
            print(f"{r['wo_no']:24s} {r['blade_sn']:12s} {r['scan_version']:>4d} "
                  f"{r['decision_cn']:10s} {r['query_count']:>4d} "
                  f"{r['max_severity']:>6d} {r['min_crack_id']:>10d}")
        print(f"\n审计留痕 {len(desk.audit_rows())} 条：")
        for a in desk.audit_rows():
            print(f"  [{a['action']}] {a['wo_no']} :: {a['detail'][:80]}")
        print("\nCHAIN DEMO OK —— 连环业务核验全部符合预期，老单只读留痕。")
        return 0
    finally:
        desk.close()
        eng.close()


if __name__ == "__main__":
    sys.exit(main())
