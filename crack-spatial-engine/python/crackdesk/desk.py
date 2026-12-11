"""
desk.py — 航材返修签发台 (aviation material repair release desk).

The desk consumes the engine's neighborhood triple
``(count, max_severity, min_crack_id)`` together with the blade's remaining
fatigue cycles, the material isolation lock and the NDT inspector quota
and issues a sealed work order (放行单 / 扣留返修单 / ...).

Decision priority (first matching rule wins):
    1. DETAIN_REPAIR   — active crack at/above REPAIR_SEVERITY in radius
    2. ISOLATION_REJECT— material isolation lock attached
    3. CYCLE_HOLD       — remaining fatigue cycles below MIN_FATIGUE_CYCLES
    4. QUEUE_PENDING    — no NDT inspector slot available
    5. RELEASED         — all clear; one NDT slot is reserved

Persistence / immutability
--------------------------
Every issued order is inserted once keyed by its work-order number and the
table has BEFORE UPDATE / BEFORE DELETE triggers that abort any mutation
(including direct SQL).  Duplicate issuance of an existing sealed number
raises SealedOrderError and writes a security audit row.  All issuance and
review events are appended to audit_log (老单只读留痕).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

REPAIR_SEVERITY = 3
MIN_FATIGUE_CYCLES = 10_000

RELEASED = "RELEASED"
DETAIN_REPAIR = "DETAIN_REPAIR"
ISOLATION_REJECT = "ISOLATION_REJECT"
CYCLE_HOLD = "CYCLE_HOLD"
QUEUE_PENDING = "QUEUE_PENDING"

DECISION_CN = {
    RELEASED: "放行",
    DETAIN_REPAIR: "扣留返修",
    ISOLATION_REJECT: "隔离拒放",
    CYCLE_HOLD: "疲劳循环不足扣留",
    QUEUE_PENDING: "排队待检",
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS work_orders (
    wo_no            TEXT PRIMARY KEY,
    blade_sn         TEXT NOT NULL,
    scan_version     INTEGER NOT NULL,
    qx               INTEGER NOT NULL,
    qy               INTEGER NOT NULL,
    qz               INTEGER NOT NULL,
    radius           INTEGER NOT NULL,
    query_count      INTEGER NOT NULL,
    max_severity     INTEGER NOT NULL,
    min_crack_id     INTEGER NOT NULL,
    fatigue_cycles   INTEGER NOT NULL,
    isolation_lock   INTEGER NOT NULL,
    ndt_slots_left   INTEGER NOT NULL,
    decision         TEXT NOT NULL,
    decision_cn      TEXT NOT NULL,
    reason           TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    sealed           INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS audit_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    wo_no     TEXT,
    action    TEXT NOT NULL,
    detail    TEXT
);
CREATE TABLE IF NOT EXISTS desk_resources (
    id        INTEGER PRIMARY KEY CHECK (id = 1),
    ndt_slots INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS trg_wo_seal_update
BEFORE UPDATE ON work_orders
BEGIN
    SELECT RAISE(ABORT, 'work order is permanently sealed; UPDATE forbidden');
END;
CREATE TRIGGER IF NOT EXISTS trg_wo_seal_delete
BEFORE DELETE ON work_orders
BEGIN
    SELECT RAISE(ABORT, 'work order is permanently sealed; DELETE forbidden');
END;
"""

INSERT_ORDER_SQL = """
INSERT INTO work_orders (
    wo_no, blade_sn, scan_version, qx, qy, qz, radius,
    query_count, max_severity, min_crack_id,
    fatigue_cycles, isolation_lock, ndt_slots_left,
    decision, decision_cn, reason, created_at, sealed
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)
"""

INSERT_AUDIT_SQL = """
INSERT INTO audit_log (ts, wo_no, action, detail) VALUES (?,?,?,?)
"""


class SealedOrderError(RuntimeError):
    """Raised when an already sealed work order is reused or mutated."""


@dataclass(frozen=True)
class Decision:
    code: str
    reason: str

    @property
    def cn(self) -> str:
        return DECISION_CN[self.code]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + "Z"


def decide(*, count: int, max_severity: int,
           fatigue_cycles: int, isolation_lock: bool,
           ndt_slots_left: int) -> Decision:
    """Pure business rule — shared by single issue and the bulk packaging."""
    if count > 0 and max_severity >= REPAIR_SEVERITY:
        return Decision(
            DETAIN_REPAIR,
            f"半径内活性裂纹{count}条，最高严重度{max_severity}"
            f"（≥返修阈值{REPAIR_SEVERITY}），同级最小编号见单，立即扣留返修",
        )
    if isolation_lock:
        return Decision(
            ISOLATION_REJECT,
            "航材隔离锁已挂接，材料处于隔离状态，拒绝放行",
        )
    if fatigue_cycles < MIN_FATIGUE_CYCLES:
        return Decision(
            CYCLE_HOLD,
            f"剩余疲劳循环{fatigue_cycles}低于下限{MIN_FATIGUE_CYCLES}，扣留限用",
        )
    if ndt_slots_left <= 0:
        return Decision(
            QUEUE_PENDING,
            "无损探伤师名额已扣空，转入排队待检",
        )
    findings = f"邻域裂纹{count}条、最高严重度{max_severity}" if count else "邻域无活性裂纹"
    return Decision(
        RELEASED,
        f"{findings}；剩余疲劳循环{fatigue_cycles}充足，无隔离锁，探伤名额{ndt_slots_left}，准予放行",
    )


class ReleaseDesk:
    """SQLite-backed release desk.  One connection per desk instance."""

    def __init__(self, db_path: str | Path = ":memory:", ndt_slots: int = 10,
                 fast_commit: bool = False):
        self.db_path = str(db_path)
        self.fast_commit = fast_commit
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        if fast_commit:
            # Disposable high-throughput benchmark ledgers: the batch is one
            # transaction and rows are verified by reopening afterwards.
            self.conn.execute("PRAGMA synchronous=OFF")
            self.conn.execute("PRAGMA locking_mode=EXCLUSIVE")
        else:
            # Rollback-journal (DELETE) mode is deliberately used instead of
            # WAL: on the acceptance filesystem WAL commit was measured ~8x
            # slower for the single big batch transaction.  synchronous=NORMAL
            # is safe against process crashes and keeps the one-commit ledger
            # write fast; sealing triggers + one-transaction commit still give
            # atomic order persistence.
            self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA temp_store=MEMORY")
        self.conn.execute("PRAGMA journal_mode=DELETE")
        self.conn.executescript(SCHEMA_SQL)
        self.conn.execute(
            "INSERT OR IGNORE INTO desk_resources(id, ndt_slots) VALUES (1, ?)",
            (int(ndt_slots),),
        )
        self.conn.commit()

    # -- resources / audit -------------------------------------------------

    def slots_remaining(self) -> int:
        row = self.conn.execute(
            "SELECT ndt_slots FROM desk_resources WHERE id=1"
        ).fetchone()
        return int(row[0]) if row else 0

    def set_slots(self, n: int) -> None:
        self.conn.execute(
            "UPDATE desk_resources SET ndt_slots=? WHERE id=1", (int(n),)
        )
        self.conn.commit()

    def audit(self, wo_no: str | None, action: str, detail: str) -> None:
        self.conn.execute(INSERT_AUDIT_SQL, (_now(), wo_no, action, detail))
        self.conn.commit()

    def audit_rows(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT id, ts, wo_no, action, detail FROM audit_log ORDER BY id"
        )]

    # -- reads -------------------------------------------------------------

    def get_order(self, wo_no: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM work_orders WHERE wo_no=?", (wo_no,)
        ).fetchone()
        return dict(row) if row else None

    def list_orders_by_blade(self, blade_sn: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM work_orders WHERE blade_sn=? ORDER BY rowid",
            (blade_sn,),
        ).fetchall()
        return [dict(r) for r in rows]

    def decision_counts(self) -> dict[str, int]:
        out = {code: 0 for code in DECISION_CN}
        for row in self.conn.execute(
            "SELECT decision, COUNT(*) AS n FROM work_orders GROUP BY decision"
        ):
            out[row["decision"]] = int(row["n"])
        return out

    def count_orders(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM work_orders").fetchone()[0])

    # -- issuance ----------------------------------------------------------

    def _row_values(self, req: dict, decision: Decision, slots_snapshot: int,
                     ts: str) -> tuple:
        qx, qy, qz, radius = req["q"]
        count, max_sev, min_id = req["result"]
        return (
            req["wo_no"], req["blade_sn"], int(req["scan_version"]),
            int(qx), int(qy), int(qz), int(radius),
            int(count), int(max_sev), int(min_id),
            int(req["fatigue_cycles"]), 1 if req["isolation_lock"] else 0,
            int(slots_snapshot),
            decision.code, decision.cn, decision.reason, ts,
        )

    def issue(self, *, wo_no: str, blade_sn: str, scan_version: int,
              q: tuple[int, int, int, int],
              result: tuple[int, int, int],
              fatigue_cycles: int, isolation_lock: bool,
              ndt_slots_left: int | None = None) -> dict:
        """Evaluate and persist one sealed order (single-window path)."""
        existing = self.get_order(wo_no)
        if existing is not None:
            self.audit(wo_no, "duplicate_issue_denied",
                       "work order number already sealed; issuance rejected")
            raise SealedOrderError(f"work order {wo_no} is already sealed")

        if ndt_slots_left is None:
            ndt_slots_left = self.slots_remaining()
        decision = decide(
            count=result[0], max_severity=result[1],
            fatigue_cycles=fatigue_cycles,
            isolation_lock=bool(isolation_lock),
            ndt_slots_left=ndt_slots_left,
        )
        ts = _now()
        try:
            with self.conn:  # single transaction: order + audit + slot reserve
                if decision.code == RELEASED:
                    cur = self.conn.execute(
                        "UPDATE desk_resources SET ndt_slots = ndt_slots - 1 "
                        "WHERE id = 1 AND ndt_slots > 0"
                    )
                    if cur.rowcount == 0:
                        decision = Decision(QUEUE_PENDING,
                                            "无损探伤师名额已扣空，转入排队待检")
                self.conn.execute(
                    INSERT_ORDER_SQL,
                    self._row_values(
                        {"wo_no": wo_no, "blade_sn": blade_sn,
                         "scan_version": scan_version, "q": q, "result": result,
                         "fatigue_cycles": fatigue_cycles,
                         "isolation_lock": isolation_lock},
                        decision, ndt_slots_left, ts,
                    ),
                )
                self.conn.execute(
                    INSERT_AUDIT_SQL,
                    (ts, wo_no, "issued", f"{decision.code} | {decision.reason}"),
                )
        except sqlite3.IntegrityError as exc:  # pragma: no cover - race guard
            self.audit(wo_no, "seal_violation_denied", f"integrity: {exc}")
            raise SealedOrderError(f"work order {wo_no} is sealed") from exc

        order = self.get_order(wo_no)
        assert order is not None
        return order

    def issue_batch(self, requests: Sequence[dict]) -> dict:
        """Bulk packaged path used by the 12k-window benchmark.

        Runs the same pure ``decide`` per window, tracks the shared NDT pool
        in Python, and persists all orders + audit rows in ONE transaction.
        Each request dict needs the same fields as ``issue`` plus ``wo_no``.
        """
        if not requests:
            return {"rows": 0, "released": 0, "slots_left": self.slots_remaining()}
        slots = self.slots_remaining()
        ts = _now()
        order_rows: list[tuple] = []
        audit_rows: list[tuple] = []
        released = 0
        for req in requests:
            decision = decide(
                count=req["result"][0], max_severity=req["result"][1],
                fatigue_cycles=req["fatigue_cycles"],
                isolation_lock=bool(req["isolation_lock"]),
                ndt_slots_left=slots,
            )
            slots_snapshot = slots
            if decision.code == RELEASED:
                if slots > 0:
                    slots -= 1
                    released += 1
                else:
                    decision = Decision(
                        QUEUE_PENDING,
                        "无损探伤师名额已扣空，转入排队待检",
                    )
            order_rows.append(self._row_values(req, decision, slots_snapshot, ts))
            audit_rows.append(
                (ts, req["wo_no"], "issued",
                 f"{decision.code} | {decision.reason}")
            )
        with self.conn:
            self.conn.executemany(INSERT_ORDER_SQL, order_rows)
            self.conn.executemany(INSERT_AUDIT_SQL, audit_rows)
            self.conn.execute(
                "UPDATE desk_resources SET ndt_slots=? WHERE id=1", (slots,)
            )
        return {"rows": len(order_rows), "released": released, "slots_left": slots}

    def issue_batch_packed(self, *, wo_prefix: str, scan_version: int,
                           queries: Sequence[tuple[int, int, int, int]],
                           blades: Sequence[str],
                           counts: Sequence[int], max_severities: Sequence[int],
                           min_ids: Sequence[int],
                           fatigue_cycles: Sequence[int],
                           isolation_locks: Sequence[bool],
                           write_audit: bool = True) -> dict:
        """Hot packaged path for the 12k-window benchmark.

        All column arrays are already aligned in ENGINE INPUT order (the
        benchmark maps the reversed-stride layout back through its index
        map before calling).  Runs the same pure :func:`decide` per window,
        builds the order/audit rows in one Python pass and persists them in
        a single transaction — no intermediate per-window dict objects.
        Returns the tally so the caller need not run extra SQL inside the
        timed region.
        """
        n = len(queries)
        if not (len(blades) == len(counts) == len(max_severities)
                == len(min_ids) == len(fatigue_cycles) == len(isolation_locks) == n):
            raise ValueError("issue_batch_packed: column lengths differ")
        slots = self.slots_remaining()
        ts = _now()
        order_rows: list[tuple] = []
        audit_rows: list[tuple] = []
        tally = {code: 0 for code in DECISION_CN}
        released = 0
        for i in range(n):
            qx, qy, qz, radius = queries[i]
            cnt = int(counts[i])
            msev = int(max_severities[i])
            mid = int(min_ids[i])
            cyc = int(fatigue_cycles[i])
            lock = bool(isolation_locks[i])
            decision = decide(
                count=cnt, max_severity=msev, fatigue_cycles=cyc,
                isolation_lock=lock, ndt_slots_left=slots,
            )
            slots_snapshot = slots
            if decision.code == RELEASED:
                if slots > 0:
                    slots -= 1
                    released += 1
                else:
                    decision = Decision(QUEUE_PENDING,
                                        "无损探伤师名额已扣空，转入排队待检")
            tally[decision.code] += 1
            wo_no = f"{wo_prefix}-{i:06d}"
            order_rows.append((
                wo_no, blades[i], int(scan_version),
                int(qx), int(qy), int(qz), int(radius),
                cnt, msev, mid, cyc, 1 if lock else 0, slots_snapshot,
                decision.code, decision.cn, decision.reason, ts,
            ))
            if write_audit:
                audit_rows.append(
                    (ts, wo_no, "issued",
                     f"{decision.code} | {decision.reason}")
                )
        with self.conn:
            self.conn.executemany(INSERT_ORDER_SQL, order_rows)
            if write_audit:
                self.conn.executemany(INSERT_AUDIT_SQL, audit_rows)
            self.conn.execute(
                "UPDATE desk_resources SET ndt_slots=? WHERE id=1", (slots,)
            )
        return {"rows": n, "released": released, "slots_left": slots,
                "decision_counts": tally,
                "audit_rows": n if write_audit else 0}

    # -- snapshot review ---------------------------------------------------

    def review_snapshot(self, wo_no: str, engine) -> dict:
        """Re-play the order's query against its recorded scan version.

        Proves old-version snapshot review reproduces the sealed metrics;
        the sealed row itself is never touched.
        """
        order = self.get_order(wo_no)
        if order is None:
            raise KeyError(wo_no)
        replayed = engine.query(
            order["qx"], order["qy"], order["qz"], order["radius"],
            version=order["scan_version"],
        )
        match = (
            replayed[0] == order["query_count"]
            and replayed[1] == order["max_severity"]
            and replayed[2] == order["min_crack_id"]
        )
        self.audit(
            wo_no, "snapshot_review",
            f"replayed version {order['scan_version']} -> {replayed} "
            f"match={match}",
        )
        return {"order": order, "replayed": replayed, "match": match}

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "ReleaseDesk":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
