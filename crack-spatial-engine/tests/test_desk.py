"""
test_desk.py — Release-desk business linkage and sealed-order tests.

The single-blade chain verification from the acceptance brief is encoded
end-to-end with the REAL native engine:
  stage 0  clean evaluation            -> WO-A01-V0  RELEASED
  stage 1  new high-sev crack in radius -> WO-A01-V1  DETAIN_REPAIR
  stage 2  same clean (v0) evaluation + isolation lock -> ISOLATION_REJECT
  stage 3  same clean evaluation + NDT slots exhausted  -> QUEUE_PENDING
  neighbor BLADE-A02 clean, cycles & staff sufficient   -> RELEASED
Plus: permanent sealing via triggers, tamper audit trail, slot consumption,
batch packaging and old-version snapshot replay.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

from crackdesk.native import NativeEngine, DEFAULT_LIB  # noqa: E402
from crackdesk.scenario import Crack  # noqa: E402
from crackdesk.desk import (  # noqa: E402
    ReleaseDesk, SealedOrderError, decide,
    RELEASED, DETAIN_REPAIR, ISOLATION_REJECT, CYCLE_HOLD, QUEUE_PENDING,
    DECISION_CN,
)


class DecisionRuleTests(unittest.TestCase):
    def test_crack_surge_dominates_everything(self):
        d = decide(count=4, max_severity=5, fatigue_cycles=100,
                   isolation_lock=True, ndt_slots_left=0)
        self.assertEqual(d.code, DETAIN_REPAIR)

    def test_any_high_severity_threshold(self):
        self.assertEqual(decide(count=1, max_severity=3, fatigue_cycles=50_000,
                               isolation_lock=False, ndt_slots_left=3).code,
                         DETAIN_REPAIR)
        # Severity 2 findings are recorded but do not block release.
        self.assertEqual(decide(count=2, max_severity=2, fatigue_cycles=50_000,
                               isolation_lock=False, ndt_slots_left=3).code,
                         RELEASED)

    def test_isolation_lock(self):
        d = decide(count=0, max_severity=0, fatigue_cycles=80_000,
                   isolation_lock=True, ndt_slots_left=5)
        self.assertEqual(d.code, ISOLATION_REJECT)
        self.assertEqual(d.cn, "隔离拒放")

    def test_fatigue_limit(self):
        d = decide(count=0, max_severity=0, fatigue_cycles=9_999,
                   isolation_lock=False, ndt_slots_left=5)
        self.assertEqual(d.code, CYCLE_HOLD)

    def test_slots_empty(self):
        d = decide(count=0, max_severity=0, fatigue_cycles=80_000,
                   isolation_lock=False, ndt_slots_left=0)
        self.assertEqual(d.code, QUEUE_PENDING)

    def test_all_clear_released(self):
        d = decide(count=1, max_severity=1, fatigue_cycles=120_000,
                   isolation_lock=False, ndt_slots_left=2)
        self.assertEqual(d.code, RELEASED)
        self.assertEqual(d.cn, "放行")


@unittest.skipUnless(DEFAULT_LIB.exists(), "native library missing — run build.sh")
class SingleBladeChainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "desk.db"
        self.desk = ReleaseDesk(self.db_path, ndt_slots=10)
        self.eng = NativeEngine()
        # Inspection window on blade A01: W with radius 50_000 nm.
        self.W = (1_000_000_000, 2_000_000_000, 0)
        self.R = 50_000
        # One minor (sev 1) crack 1000 nm from the center -> finding only,
        # evaluation stays "clean" w.r.t. the repair threshold.
        self.eng.load_initial(
            [self.W[0] + 1_000], [self.W[1]], [0], [5001], [1],
        )

    def tearDown(self):
        self.eng.close()
        self.desk.close()
        self.tmp.cleanup()

    def _issue(self, wo, blade, version, q, result, cycles=80_000,
               lock=False, slots=None):
        return self.desk.issue(
            wo_no=wo, blade_sn=blade, scan_version=version, q=q,
            result=result, fatigue_cycles=cycles, isolation_lock=lock,
            ndt_slots_left=slots,
        )

    def test_full_chain_and_sealed_ledger(self):
        W, R = self.W, self.R
        q = (*W, R)

        # Stage 0 — clean evaluation at version 0 -> released.
        r0 = self.eng.query(*q, version=0)
        self.assertEqual(r0, (1, 1, 5001))  # only the minor crack
        o0 = self._issue("WO-A01-V0", "BLADE-A01", 0, q, r0)
        self.assertEqual(o0["decision"], RELEASED)
        self.assertEqual(o0["sealed"], 1)

        # Stage 1 — upstream finds a severity-5 crack exactly on the radius
        # boundary (30k-40k scaled 3-4-5) in round 1 -> detain immediately.
        new_crack = Crack(900_001, W[0] + 30_000, W[1] + 40_000, 0, 5, born=1)
        self.eng.apply_round(1, [new_crack], [])
        r1 = self.eng.query(*q, version=1)
        self.assertGreaterEqual(r1[0], 2)
        self.assertEqual(r1[1], 5)
        o1 = self._issue("WO-A01-V1", "BLADE-A01", 1, q, r1)
        self.assertEqual(o1["decision"], DETAIN_REPAIR)
        self.assertIn("扣留返修", o1["decision_cn"])
        self.assertEqual(o1["query_count"], r1[0])
        self.assertEqual(o1["max_severity"], 5)

        # Stage 2 — crack evaluation unchanged: replay the v0 clean snapshot
        # (the surged crack does not exist there) and attach the isolation lock.
        r0_replay = self.eng.query(*q, version=0)
        self.assertEqual(r0_replay, r0)
        o2 = self._issue("WO-A01-LOCK", "BLADE-A01", 0, q, r0_replay,
                         lock=True)
        self.assertEqual(o2["decision"], ISOLATION_REJECT)

        # Stage 3 — same clean evaluation, inspector quota drained -> queue.
        self.desk.set_slots(0)
        o3 = self._issue("WO-A01-QUEUE", "BLADE-A01", 0, q, r0_replay)
        self.assertEqual(o3["decision"], QUEUE_PENDING)

        # Stage 4 — adjacent blade A02: no crack, cycles and staff ample.
        q2 = (W[0] + 5_000_000, W[1], 0, R)
        r2 = self.eng.query(*q2, version=1)
        self.assertEqual(r2[0], 0)
        self.desk.set_slots(10)
        o4 = self._issue("WO-A02-OK", "BLADE-A02", 1, q2, r2,
                         cycles=150_000)
        self.assertEqual(o4["decision"], RELEASED)

        # Ledger contents and blade grouping.
        self.assertEqual(self.desk.count_orders(), 5)
        a01 = self.desk.list_orders_by_blade("BLADE-A01")
        # Ledger order is physical insertion (rowid): V0, then the V1
        # detain order from stage 1, then the lock/queue stages.
        self.assertEqual([o["wo_no"] for o in a01],
                         ["WO-A01-V0", "WO-A01-V1", "WO-A01-LOCK", "WO-A01-QUEUE"])
        counts = self.desk.decision_counts()
        self.assertEqual(counts[RELEASED], 2)  # V0 and A02
        self.assertEqual(counts[DETAIN_REPAIR], 1)
        self.assertEqual(counts[ISOLATION_REJECT], 1)
        self.assertEqual(counts[QUEUE_PENDING], 1)

        # The old released order is byte-for-byte unchanged after the chain.
        again = self.desk.get_order("WO-A01-V0")
        for key in ("decision", "query_count", "max_severity", "min_crack_id",
                    "scan_version", "fatigue_cycles", "isolation_lock"):
            self.assertEqual(again[key], o0[key], msg=f"sealed field {key} changed")

        # Duplicate issuance of a sealed number is refused and audited.
        with self.assertRaises(SealedOrderError):
            self._issue("WO-A01-V0", "BLADE-A01", 0, q, r0)
        actions = [a["action"] for a in self.desk.audit_rows()]
        self.assertIn("duplicate_issue_denied", actions)

        # Direct SQL UPDATE / DELETE are blocked by the sealing triggers.
        with self.assertRaises(sqlite3.DatabaseError):
            self.desk.conn.execute(
                "UPDATE work_orders SET decision='RELEASED' WHERE wo_no='WO-A01-V1'")
        with self.assertRaises(sqlite3.DatabaseError):
            self.desk.conn.execute(
                "DELETE FROM work_orders WHERE wo_no='WO-A01-V1'")
        self.desk.conn.rollback()
        # The detain order survived the attempted mutation.
        self.assertEqual(self.desk.get_order("WO-A01-V1")["decision"],
                         DETAIN_REPAIR)

        # Old-version snapshot review reproduces the sealed metrics.
        review_v1 = self.desk.review_snapshot("WO-A01-V1", self.eng)
        self.assertTrue(review_v1["match"])
        review_v0 = self.desk.review_snapshot("WO-A01-V0", self.eng)
        self.assertTrue(review_v0["match"])
        review_lock = self.desk.review_snapshot("WO-A01-LOCK", self.eng)
        self.assertTrue(review_lock["match"])
        self.assertTrue(any(a["action"] == "snapshot_review"
                            for a in self.desk.audit_rows()))

    def test_ndt_slot_consumption_exhausts_pool(self):
        desk = ReleaseDesk(Path(self.tmp.name) / "slots.db", ndt_slots=2)
        try:
            q = (0, 0, 0, 10)
            clean = (0, 0, 0)
            o1 = desk.issue(wo_no="WO-S1", blade_sn="B", scan_version=0,
                            q=q, result=clean, fatigue_cycles=50_000,
                            isolation_lock=False)
            o2 = desk.issue(wo_no="WO-S2", blade_sn="B", scan_version=0,
                            q=q, result=clean, fatigue_cycles=50_000,
                            isolation_lock=False)
            self.assertEqual(o1["decision"], RELEASED)
            self.assertEqual(o2["decision"], RELEASED)
            self.assertEqual(desk.slots_remaining(), 0)
            o3 = desk.issue(wo_no="WO-S3", blade_sn="B", scan_version=0,
                            q=q, result=clean, fatigue_cycles=50_000,
                            isolation_lock=False)
            self.assertEqual(o3["decision"], QUEUE_PENDING)
            self.assertEqual(desk.slots_remaining(), 0)
        finally:
            desk.close()

    def test_batch_packaging_persists_all_and_survives_reopen(self):
        db = Path(self.tmp.name) / "batch.db"
        desk = ReleaseDesk(db, ndt_slots=10_000)
        reqs = []
        for i in range(300):
            if i % 10 == 0:
                result = (2, 4, 100 + i)  # high severity -> detain
                cycles, lock = 50_000, False
            elif i % 7 == 0:
                result = (0, 0, 0)
                cycles, lock = 50_000, True   # isolation
            elif i % 5 == 0:
                result = (0, 0, 0)
                cycles, lock = 500, False     # fatigue
            else:
                result = (1, 1, i + 1)
                cycles, lock = 80_000, False  # release candidate
            reqs.append({
                "wo_no": f"WO-B{i:05d}", "blade_sn": f"B{i % 12:04d}",
                "scan_version": 8, "q": (i, i, 0, 1000),
                "result": result, "fatigue_cycles": cycles,
                "isolation_lock": lock,
            })
        info = desk.issue_batch(reqs)
        self.assertEqual(info["rows"], 300)
        self.assertEqual(desk.count_orders(), 300)
        counts = desk.decision_counts()
        self.assertGreater(counts[DETAIN_REPAIR], 0)
        self.assertGreater(counts[ISOLATION_REJECT], 0)
        self.assertGreater(counts[CYCLE_HOLD], 0)
        self.assertGreater(counts[RELEASED], 0)
        # One audit row per issuance.
        self.assertEqual(len(desk.audit_rows()), 300)
        desk.close()

        # Durability: a brand-new desk on the same file sees the sealed ledger
        # and the triggers are still enforced.
        desk2 = ReleaseDesk(db, ndt_slots=1)
        try:
            self.assertEqual(desk2.count_orders(), 300)
            self.assertIsNotNone(desk2.get_order("WO-B00000"))
            with self.assertRaises(sqlite3.DatabaseError):
                desk2.conn.execute(
                    "UPDATE work_orders SET decision='X' WHERE wo_no='WO-B00001'")
        finally:
            desk2.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
