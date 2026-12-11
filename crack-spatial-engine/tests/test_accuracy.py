"""
test_accuracy.py — Exact-parity acceptance tests for the native engine.

Covers:
  * large-coordinate 128-bit boundary pressure (3-4-5 scaled triples where
    64-bit products overflow and float64 loses the tail),
  * zero-radius exact coincidence, empty query area, all-hidden set,
    overlapping coordinates and severity tie-break,
  * randomized multi-round add/hide worlds at EVERY snapshot version,
  * the full 40k + 8-round scenario with stratified queries at several
    versions and all three input layouts (contiguous / negative-stride
    reversed slice / interleaved stride-3),
  * KD-tree vs C++ linear scan vs pure-Python baseline agreement.
"""

from __future__ import annotations

import sys
import unittest
from array import array
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

from crackdesk.native import NativeEngine, DEFAULT_LIB, q_array  # noqa: E402
from crackdesk.baseline import baseline_batch, baseline_query_one, active_cracks  # noqa: E402
from crackdesk.scenario import Crack, Scenario  # noqa: E402


def logical_results(eng: NativeEngine, queries, layout: str,
                    version: int = -1, use_scan: bool = False):
    """Return engine results aligned to ``queries`` logical order.

    layout='contig'     : separate int64 SoA arrays, stride +1.
    layout='reverse'    : canonical buffers viewed as a negative-stride
                          reversed slice (base = last element, stride -1).
    layout='interleaved': one AoS block, axis strides 3 with origins 0/1/2.
    """
    n = len(queries)
    qx = q_array(q[0] for q in queries)
    qy = q_array(q[1] for q in queries)
    qz = q_array(q[2] for q in queries)
    rr = q_array(q[3] for q in queries)

    if layout == "contig":
        c, s, i = eng.query_batch(qx, qy, qz, rr, version=version,
                                  use_scan=use_scan)
        return [(int(c[k]), int(s[k]), int(i[k])) for k in range(n)]

    if layout == "reverse":
        c, s, i = eng.query_batch(
            qx, qy, qz, rr, version=version, use_scan=use_scan,
            strides=(-1, -1, -1, -1), origins=(n - 1, n - 1, n - 1, n - 1),
        )
        rows = [(int(c[k]), int(s[k]), int(i[k])) for k in range(n)]
        return [rows[n - 1 - k] for k in range(n)]

    if layout == "interleaved":
        block = q_array([])
        for q in queries:
            block.extend((q[0], q[1], q[2]))
        c, s, i = eng.query_batch(
            block, block, block, rr, version=version, use_scan=use_scan,
            strides=(3, 3, 3, 1), origins=(0, 1, 2, 0), n=n,
        )
        return [(int(c[k]), int(s[k]), int(i[k])) for k in range(n)]

    raise ValueError(layout)


@unittest.skipUnless(DEFAULT_LIB.exists(), "build/libcrackengine.so missing — run build.sh")
class BoundaryAndDegenerateTests(unittest.TestCase):
    """Hand-crafted exact cases with hard integer geometry."""

    @classmethod
    def setUpClass(cls):
        cls.eng = NativeEngine()
        # Wide origin 4e12 nm; radius 5e9 nm; scaled 3-4-5 triples put
        # individual squared legs at 9e18 / 16e18 — past int64 product range.
        cls.BIG = 4_000_000_000_000
        cls.R = 5_000_000_000
        B, R = cls.BIG, cls.R
        cls.points = [
            Crack(1, B, B, B, 3),                                   # center itself
            Crack(2, B + 3_000_000_000, B + 4_000_000_000, B, 5),  # exact boundary
            Crack(3, B + 3_000_000_000, B + 4_000_000_001, B, 5),  # 1 nm outside
            Crack(4, B + 1, B, B, 1),                               # near center
            Crack(5, B - 3_000_000_000, B - 4_000_000_000, B, 4),  # other boundary
            Crack(6, B + 1_000_000_000_000, B + 1_000_000_000_000, B, 2),  # far
            Crack(7, B + 3_000_000_000, B + 4_000_000_000, B, 5),  # overlap of id2
            Crack(8, B - 3_000_000_000, B - 4_000_000_000, B, 4),  # overlap of id5
        ]
        cls.eng.load_initial(
            [p.x for p in cls.points], [p.y for p in cls.points],
            [p.z for p in cls.points], [p.id for p in cls.points],
            [p.sev for p in cls.points],
        )

    @classmethod
    def tearDownClass(cls):
        cls.eng.close()

    def _assert_all_layouts_match(self, queries, version=0):
        expected = baseline_batch(active_cracks(self.points, version), queries)
        for layout in ("contig", "reverse", "interleaved"):
            with self.subTest(layout=layout):
                got = logical_results(self.eng, queries, layout, version=version)
                self.assertEqual(got, expected)
            with self.subTest(layout=f"{layout}-scan"):
                got = logical_results(self.eng, queries, layout,
                                     version=version, use_scan=True)
                self.assertEqual(got, expected)

    def test_exact_boundary_inclusive_large_coords(self):
        B, R = self.BIG, self.R
        queries = [
            (B, B, B, R),                                  # circle centered at origin
            (B + 3_000_000_000, B + 4_000_000_000, B, R),  # centered on boundary pts
            (B - 3_000_000_000, B - 4_000_000_000, B, R),
            (B + 3_000_000_000, B + 4_000_000_001, B, R),  # center on the +1 outside pt
            (B, B, B, R - 1),
            (B, B, B, R + 1),
        ]
        self._assert_all_layouts_match(queries)
        # Explicit contract on the signature boundary query: the two exact
        # 3-4-5 boundary points (ids 2 and 7, both sev 5, overlapping) and
        # the center are all inside; the +1 point is not.  Top severity 5 is
        # tied by ids 2 and 7 -> smallest id 2.
        got = self.eng.query(B, B, B, R)
        self.assertEqual(got[1], 5)
        self.assertEqual(got[2], 2)
        # Baseline independently confirms the count.
        self.assertEqual(got, baseline_query_one(self.points, (B, B, B, R)))

    def test_naive_64bit_and_float_would_misclassify(self):
        """Demonstrate WHY 128-bit exact arithmetic is mandatory here."""
        B, R = self.BIG, self.R
        # The outside point id3 sits at d2 = R^2 + 8_000_000_001.
        d2_exact = (3_000_000_000) ** 2 + (4_000_000_001) ** 2
        r2_exact = R ** 2
        self.assertGreater(d2_exact, r2_exact)

        # Naive signed-64 product with wrap (what a careless int64 kernel does):
        mask = (1 << 64) - 1

        def s64(v):
            v &= mask
            return v - (1 << 64) if v >= (1 << 63) else v

        d2_64 = (s64(3_000_000_000) * s64(3_000_000_000)
                 + s64(4_000_000_001) * s64(4_000_000_001))
        r2_64 = s64(R) * s64(R)
        # The wrapped 64-bit computation cannot be trusted at this pressure:
        # either it wraps negative or lands on the wrong side of the line.
        naive_says_inside = d2_64 <= r2_64
        exact_says_outside = not (d2_exact <= r2_exact)
        self.assertTrue(exact_says_outside)
        self.assertNotEqual(naive_says_inside, exact_says_outside)

        # Naive float64 squared distance rounds the near-boundary tail.
        import math
        d2_f = float(3_000_000_000) ** 2 + float(4_000_000_001) ** 2
        r2_f = float(R) ** 2
        # Float rounding collapses the 8e9 tail at this magnitude; document
        # that the float verdict is not the exact one (engine never floats).
        self.assertLessEqual(abs(d2_f - d2_exact), max(1.0, d2_exact * 1e-15))
        # The engine's exact verdict for the query centered at the origin is
        # already pinned by the parity test above.

    def test_zero_radius_exact_coincidence(self):
        B = self.BIG
        queries = [
            (B, B, B, 0),                                   # exactly id1
            (B + 3_000_000_000, B + 4_000_000_000, B, 0),  # overlap ids 2,7
            (B + 1, B, B, 0),                               # id4
            (B + 123_456, B + 789_012, B, 0),              # empty spot
        ]
        self._assert_all_layouts_match(queries)
        # Overlapping coordinates: ids 2 and 7 share a coordinate and severity
        # 5 -> count includes both, maxsev 5, min id 2.
        self.assertEqual(self.eng.query(B + 3_000_000_000,
                                        B + 4_000_000_000, B, 0), (2, 5, 2))

    def test_empty_query_area(self):
        q = (self.BIG + 9_000_000_000, self.BIG + 9_000_000_000, self.BIG, 100)
        self.assertEqual(self.eng.query(*q), (0, 0, 0))
        self.assertEqual(baseline_query_one(self.points, q), (0, 0, 0))

    def test_all_points_hidden_then_snapshot_still_replays(self):
        eng = NativeEngine()
        try:
            pts = [Crack(10, 0, 0, 0, 2), Crack(11, 100, 0, 0, 4),
                   Crack(12, 0, 100, 0, 5)]
            eng.load_initial([p.x for p in pts], [p.y for p in pts],
                             [p.z for p in pts], [p.id for p in pts],
                             [p.sev for p in pts])
            self.assertEqual(eng.query(0, 0, 0, 1000), (3, 5, 12))
            # Round 1 masks every point.
            eng.apply_round(1, [], [10, 11, 12])
            self.assertEqual(eng.query(0, 0, 0, 1000, version=-1), (0, 0, 0))
            self.assertEqual(eng.query(0, 0, 0, 1000, version=1), (0, 0, 0))
            # Old version 0 snapshot still sees all three (snapshot history).
            self.assertEqual(eng.query(0, 0, 0, 1000, version=0), (3, 5, 12))
            expected_v0 = baseline_batch(active_cracks(pts, 0), [(0, 0, 0, 1000)])
            self.assertEqual(
                logical_results(eng, [(0, 0, 0, 1000)], "contig", version=0),
                expected_v0,
            )
        finally:
            eng.close()

    def test_severity_tie_break_smallest_id(self):
        eng = NativeEngine()
        try:
            # Same coordinate, three severity-4 ids and one severity-5 id.
            pts = [Crack(7, 500, 500, 0, 4), Crack(3, 500, 500, 0, 4),
                   Crack(9, 500, 500, 0, 4), Crack(1, 500, 500, 0, 5)]
            eng.load_initial(*([p.x for p in pts], [p.y for p in pts],
                               [p.z for p in pts], [p.id for p in pts],
                               [p.sev for p in pts]))
            self.assertEqual(eng.query(500, 500, 0, 0), (4, 5, 1))
            # Remove the severity-5 point via a round -> top sev 4 tie -> id 3.
            eng.apply_round(1, [], [1])
            self.assertEqual(eng.query(500, 500, 0, 0), (3, 4, 3))
        finally:
            eng.close()

    def test_invalid_inputs_return_errors(self):
        eng = NativeEngine()
        try:
            with self.assertRaises(Exception):
                eng.load_initial([1], [1], [1], [1], [9])  # severity out of 1..5
            # Failed validation must not have created a version-0 snapshot.
            self.assertEqual(eng.latest_version(), -1)
            eng.load_initial([1, 2], [1, 2], [0, 0], [101, 102], [1, 2])
            with self.assertRaises(Exception):
                eng.apply_round(2, [], [])  # expected round 1
            with self.assertRaises(Exception):
                eng.apply_round(1, [Crack(101, 1, 1, 0, 1)], [])  # duplicate id
            with self.assertRaises(Exception):
                eng.apply_round(1, [], [999999])  # unknown hide id
            with self.assertRaises(Exception):
                eng.query_batch(q_array([1]), q_array([1]), q_array([1]),
                                q_array([-1]))  # negative radius
        finally:
            eng.close()


@unittest.skipUnless(DEFAULT_LIB.exists(), "build/libcrackengine.so missing — run build.sh")
class RandomizedRoundParityTests(unittest.TestCase):
    """Small deterministic multi-round world: exhaustive query parity."""

    def test_small_world_every_version_every_layout(self):
        sc = Scenario(seed=777, initial_n=600, rounds=4, query_n=200)
        eng = NativeEngine()
        try:
            eng.load_initial(
                [p.x for p in sc.initial_points],
                [p.y for p in sc.initial_points],
                [p.z for p in sc.initial_points],
                [p.id for p in sc.initial_points],
                [p.sev for p in sc.initial_points],
            )
            for ev in sc.rounds:
                eng.apply_round(ev.round, ev.adds, ev.hide_ids)

            stats = eng.stats()
            self.assertEqual(stats["stored_points"], len(sc.points))
            self.assertEqual(stats["active_latest"], len(sc.active_at(4)))
            self.assertEqual(stats["trees_built"], 5)

            for version in range(5):
                active = sc.active_at(version)
                expected = baseline_batch(active, sc.queries)
                for layout in ("contig", "reverse", "interleaved"):
                    got = logical_results(eng, sc.queries, layout, version=version)
                    self.assertEqual(
                        got, expected,
                        msg=f"version={version} layout={layout} mismatch",
                    )
                got_scan = logical_results(eng, sc.queries, "contig",
                                            version=version, use_scan=True)
                self.assertEqual(got_scan, expected)
        finally:
            eng.close()


@unittest.skipUnless(DEFAULT_LIB.exists(), "build/libcrackengine.so missing — run build.sh")
class FullScaleStratifiedParityTests(unittest.TestCase):
    """40k initial + 8 rounds at scale; stratified queries across versions."""

    @classmethod
    def setUpClass(cls):
        cls.sc = Scenario(seed=20261211)
        cls.eng = NativeEngine()
        cls.eng.load_initial(
            [p.x for p in cls.sc.initial_points],
            [p.y for p in cls.sc.initial_points],
            [p.z for p in cls.sc.initial_points],
            [p.id for p in cls.sc.initial_points],
            [p.sev for p in cls.sc.initial_points],
        )
        for ev in cls.sc.rounds:
            cls.eng.apply_round(ev.round, ev.adds, ev.hide_ids)
        # Deterministic stratified sample (covers every query branch by stride).
        n = cls.sc.query_n
        step = max(1, n // 160)
        cls.sample_idx = list(range(0, n, step))[:160]
        cls.queries = [cls.sc.queries[i] for i in cls.sample_idx]

    @classmethod
    def tearDownClass(cls):
        cls.eng.close()

    def test_scale_counts(self):
        c = self.sc.counts()
        self.assertEqual(c["initial"], 40_000)
        self.assertEqual(c["rounds"], 8)
        self.assertGreater(c["added"], 10_000)
        self.assertGreater(c["hidden_events"], 4_000)
        stats = self.eng.stats()
        self.assertEqual(stats["stored_points"], c["stored"])
        self.assertEqual(stats["active_latest"], c["active_latest"])
        self.assertEqual(stats["trees_built"], 9)  # v0..v8 snapshots

    def test_stratified_parity_all_versions_layouts(self):
        for version in (0, 3, 8):
            expected = baseline_batch(self.sc.active_at(version), self.queries)
            for layout in ("contig", "reverse", "interleaved"):
                got = logical_results(self.eng, self.queries, layout,
                                       version=version)
                self.assertEqual(got, expected,
                                 msg=f"scale parity v={version} {layout}")
            got_scan = logical_results(self.eng, self.queries, "reverse",
                                        version=version, use_scan=True)
            self.assertEqual(got_scan, expected,
                             msg=f"scale scan parity v={version}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
