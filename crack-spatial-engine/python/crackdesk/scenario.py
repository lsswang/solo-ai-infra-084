"""
scenario.py — Deterministic aviation-blade micro-crack scenario.

Scale (the acceptance stress profile):
    * 40,000 initial nanometer-coordinate crack points (version 0),
    * 8 re-inspection rounds, each adding ~1.5k-2.3k new suspected cracks
      and masking ~0.6k-1.2k false positives (tombstones),
    * 12,000 radius queries mixing cluster-local radii, exact-coincidence
      zero radii, cross-scale radii and whole-domain radii,
    * deterministic per-window business attributes for the release desk.

Everything is seeded so accuracy comparisons and the five benchmark passes
are reproducible bit-for-bit.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

SEED = 20261211
INITIAL_N = 40_000
ROUNDS = 8
QUERY_N = 12_000
BLADE_COUNT = 240

# Turbine-blade scan envelope in nanometers (~280 mm span x 55 mm chord;
# the ultrasonic/optical scans are 2-D, so z stays 0 in the stress set).
X_MAX = 280_000_000
Y_MAX = 55_000_000
Z_MAX = 4_000_000

SEVERITY_WEIGHTS = (1, 2, 3, 4, 5)
SEVERITY_PROBS = (40, 30, 18, 9, 3)


@dataclass
class Crack:
    id: int
    x: int
    y: int
    z: int
    sev: int
    born: int = 0
    hidden_at: int = 0


@dataclass
class RoundEvent:
    round: int
    adds: list[Crack] = field(default_factory=list)
    hide_ids: list[int] = field(default_factory=list)


def _clamp(v: float, lo: int, hi: int) -> int:
    if v <= lo:
        return lo
    if v >= hi:
        return hi
    return int(v)


class Scenario:
    def __init__(self, seed: int = SEED,
                 initial_n: int = INITIAL_N,
                 rounds: int = ROUNDS,
                 query_n: int = QUERY_N):
        self.seed = seed
        self.initial_n = initial_n
        self.round_count = rounds
        self.query_n = query_n

        rng = random.Random(seed)
        self.rng = rng
        self.points: list[Crack] = []

        # Hot crack clusters along the blade (the spatial structure that a
        # fixed grid handles poorly when radii cross scales).
        self.clusters: list[tuple[float, float, int]] = []
        cluster_n = 40 if initial_n >= 20_000 else max(4, initial_n // 900)
        for i in range(cluster_n):
            cx = (i + 0.5) / cluster_n * X_MAX + rng.uniform(-4_000_000, 4_000_000)
            cy = Y_MAX * (0.25 + 0.5 * rng.random()) + rng.uniform(-2_000_000, 2_000_000)
            sigma = rng.choice((2_000, 5_000, 10_000, 20_000, 40_000, 70_000))
            self.clusters.append((cx, cy, sigma))

        self._generate_initial(rng)
        self.initial_points = list(self.points)  # first initial_n entries
        self.rounds: list[RoundEvent] = []
        self._generate_rounds(rng)

        qrng = random.Random(seed + 1009)
        self.queries = self._generate_queries(qrng)

        brng = random.Random(seed + 2027)
        self.blade_sn: list[str] = []
        self.fatigue_cycles: list[int] = []
        self.isolation_lock: list[bool] = []
        for _ in range(query_n):
            self.blade_sn.append(f"B{brng.randrange(1, BLADE_COUNT + 1):04d}")
            if brng.random() < 0.05:
                self.fatigue_cycles.append(brng.randrange(200, 9_000))  # below limit
            else:
                self.fatigue_cycles.append(brng.randrange(12_000, 220_001))
            self.isolation_lock.append(brng.random() < 0.06)

    # -- generation --------------------------------------------------------

    def _severity(self, rng: random.Random) -> int:
        return rng.choices(SEVERITY_WEIGHTS, weights=SEVERITY_PROBS, k=1)[0]

    def _add(self, cid: int, x: int, y: int, z: int, sev: int, born: int) -> Crack:
        p = Crack(id=cid, x=x, y=y, z=z, sev=sev, born=born)
        self.points.append(p)
        return p

    def _generate_initial(self, rng: random.Random) -> None:
        overlap_n = max(8, self.initial_n // 250)  # ~160 overlapping coords
        normal_n = self.initial_n - overlap_n
        next_id = 1
        for _ in range(normal_n):
            u = rng.random()
            if u < 0.72:
                cx, cy, sigma = rng.choice(self.clusters)
                x = _clamp(cx + rng.gauss(0.0, sigma), 0, X_MAX)
                y = _clamp(cy + rng.gauss(0.0, sigma), 0, Y_MAX)
                z = 0
            else:
                x = rng.randrange(0, X_MAX + 1)
                y = rng.randrange(0, Y_MAX + 1)
                z = 0
            self._add(next_id, x, y, z, self._severity(rng), born=0)
            next_id += 1
        # Exact overlapping coordinates: multiple crack numbers at one spot.
        base = list(self.points)
        for _ in range(overlap_n):
            anchor = rng.choice(base)
            self._add(next_id, anchor.x, anchor.y, anchor.z,
                      self._severity(rng), born=0)
            next_id += 1
        assert len(self.points) == self.initial_n

    def _generate_rounds(self, rng: random.Random) -> None:
        for k in range(1, self.round_count + 1):
            event = RoundEvent(round=k)
            na = 1_500 + rng.randrange(0, 800)
            for j in range(1, na + 1):
                u = rng.random()
                if u < 0.60:
                    cx, cy, sigma = rng.choice(self.clusters)
                    x = _clamp(cx + rng.gauss(0.0, sigma * 0.8), 0, X_MAX)
                    y = _clamp(cy + rng.gauss(0.0, sigma * 0.8), 0, Y_MAX)
                    z = 0
                elif u < 0.85:
                    anchor = rng.choice(self.points)
                    x = _clamp(anchor.x + int(rng.gauss(0.0, 3_000)), 0, X_MAX)
                    y = _clamp(anchor.y + int(rng.gauss(0.0, 3_000)), 0, Y_MAX)
                    z = anchor.z
                else:
                    x = rng.randrange(0, X_MAX + 1)
                    y = rng.randrange(0, Y_MAX + 1)
                    z = 0
                if rng.random() < 0.03:  # exact overlap with an existing point
                    anchor = rng.choice(self.points)
                    x, y, z = anchor.x, anchor.y, anchor.z
                # Round-scoped id block keeps ids unique and self-describing.
                cid = k * 1_000_000 + j
                event.adds.append(
                    self._add(cid, x, y, z, self._severity(rng), born=k)
                )

            candidates = [p for p in self.points if p.hidden_at == 0]
            nh = min(600 + rng.randrange(0, 600), len(candidates))
            for p in rng.sample(candidates, nh):
                p.hidden_at = k
                event.hide_ids.append(p.id)
            self.rounds.append(event)

    def _generate_queries(self, qrng: random.Random):
        queries: list[tuple[int, int, int, int]] = []
        for _ in range(self.query_n):
            u = qrng.random()
            if u < 0.55:
                cx, cy, sigma = qrng.choice(self.clusters)
                x = _clamp(cx + qrng.gauss(0.0, sigma * 0.5), 0, X_MAX)
                y = _clamp(cy + qrng.gauss(0.0, sigma * 0.5), 0, Y_MAX)
                r = qrng.choice((2_000, 5_000, 10_000, 20_000, 30_000, 50_000, 80_000))
                r = max(0, r + qrng.randrange(-500, 501))
                queries.append((x, y, 0, r))
            elif u < 0.75:
                anchor = qrng.choice(self.points)
                r = qrng.choice((0, 0, 1, 10, 100, 1_000, 5_000, 20_000, 100_000))
                queries.append((anchor.x, anchor.y, anchor.z, r))
            elif u < 0.90:
                queries.append((
                    qrng.randrange(0, X_MAX + 1),
                    qrng.randrange(0, Y_MAX + 1),
                    0,
                    qrng.randrange(5_000, 250_001),
                ))
            else:
                queries.append((
                    qrng.randrange(0, X_MAX + 1),
                    qrng.randrange(0, Y_MAX + 1),
                    0,
                    qrng.randrange(300_000, 1_200_001),
                ))
        return queries

    # -- helpers -----------------------------------------------------------

    def active_at(self, version: int) -> list[Crack]:
        return [p for p in self.points
                if p.born <= version and (p.hidden_at == 0 or p.hidden_at > version)]

    def counts(self) -> dict:
        added = sum(len(e.adds) for e in self.rounds)
        hidden = sum(len(e.hide_ids) for e in self.rounds)
        return {
            "initial": self.initial_n,
            "rounds": self.round_count,
            "added": added,
            "hidden_events": hidden,
            "stored": len(self.points),
            "active_latest": len(self.active_at(self.round_count)),
        }
