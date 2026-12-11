"""
native.py — ctypes binding for the C++ crack engine.

Marshalling policy
------------------
* Inputs are accepted as Python sequences and compacted into stdlib
  ``array`` buffers (``q`` = int64, ``i`` = int32).  The arrays stay alive
  for the duration of the synchronous FFI call.
* The batch ABI takes a base pointer per axis plus a SIGNED ELEMENT stride.
  Forward contiguous SoA uses ``stride=1, origin=0``; a reversed slice is
  served zero-copy by pointing the base at the last element with
  ``stride=-1``; an interleaved block uses ``stride=3``.  No reversed copy
  is ever made on the native path.
* There is exactly one cross-language call per 12k-query batch; per-query
  work happens inside C++.
"""

from __future__ import annotations

import ctypes
from array import array
from pathlib import Path
from typing import Iterable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LIB = REPO_ROOT / "build" / "libcrackengine.so"

INT64 = ctypes.c_int64
INT32 = ctypes.c_int32
VOID_P = ctypes.c_void_p


class EngineError(RuntimeError):
    """Raised when the native engine returns a negative status code."""


class CeStats(ctypes.Structure):
    _fields_ = [
        ("stored_points", ctypes.c_int64),
        ("active_latest", ctypes.c_int64),
        ("latest_version", ctypes.c_int32),
        ("trees_built", ctypes.c_int32),
        ("tree_nodes_total", ctypes.c_int64),
        ("batch_calls", ctypes.c_int64),
    ]


def q_array(values: Iterable[int]) -> array:
    a = array("q", values)
    if a.itemsize != 8:  # pragma: no cover - platform guard
        raise EngineError(f"array('q') itemsize={a.itemsize}, need 8")
    return a


def i_array(values: Iterable[int]) -> array:
    a = array("i", values)
    if a.itemsize != 4:  # pragma: no cover - platform guard
        raise EngineError(f"array('i') itemsize={a.itemsize}, need 4")
    return a


def array_addr(a: array) -> int:
    return a.buffer_info()[0]


def marshal_queries(queries: Sequence[tuple[int, int, int, int]]):
    """Compact a sequence of (x, y, z, radius) tuples into four int64 arrays."""
    return (
        q_array(q[0] for q in queries),
        q_array(q[1] for q in queries),
        q_array(q[2] for q in queries),
        q_array(q[3] for q in queries),
    )


class NativeEngine:
    """Thin, explicit ctypes wrapper around libcrackengine.so."""

    def __init__(self, lib_path: str | Path | None = None):
        path = Path(lib_path) if lib_path is not None else DEFAULT_LIB
        if not path.exists():
            raise EngineError(
                f"native library not found: {path}\n"
                "Run `bash build.sh` (or scripts/run_acceptance.sh) first."
            )
        self._lib = ctypes.CDLL(str(path))
        self._configure()
        self.handle = self._lib.ce_create()
        if not self.handle:
            raise EngineError("ce_create returned NULL")

    def _configure(self) -> None:
        L = self._lib
        L.ce_create.restype = VOID_P
        L.ce_create.argtypes = []
        L.ce_destroy.restype = None
        L.ce_destroy.argtypes = [VOID_P]

        L.ce_load_initial.restype = INT32
        L.ce_load_initial.argtypes = [
            VOID_P, INT64, VOID_P, VOID_P, VOID_P, VOID_P, VOID_P,
        ]
        L.ce_apply_round.restype = INT32
        L.ce_apply_round.argtypes = [
            VOID_P, INT32, INT64,
            VOID_P, VOID_P, VOID_P, VOID_P, VOID_P,
            INT64, VOID_P,
        ]
        L.ce_latest_version.restype = INT32
        L.ce_latest_version.argtypes = [VOID_P]
        L.ce_get_stats.restype = None
        L.ce_get_stats.argtypes = [VOID_P, ctypes.POINTER(CeStats)]
        L.ce_version_string.restype = ctypes.c_char_p
        L.ce_version_string.argtypes = []

        batch_args = [
            VOID_P, INT32, INT64,
            VOID_P, INT64,   # qx base, signed element stride
            VOID_P, INT64,   # qy
            VOID_P, INT64,   # qz
            VOID_P, INT64,   # radius
            VOID_P, VOID_P, VOID_P,  # outputs: count, maxsev, minid
        ]
        L.ce_query_batch.restype = INT32
        L.ce_query_batch.argtypes = batch_args
        L.ce_query_batch_scan.restype = INT32
        L.ce_query_batch_scan.argtypes = batch_args

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        if getattr(self, "handle", None):
            self._lib.ce_destroy(self.handle)
            self.handle = None

    def __enter__(self) -> "NativeEngine":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def version_string(self) -> str:
        return self._lib.ce_version_string().decode("ascii")

    def latest_version(self) -> int:
        return int(self._lib.ce_latest_version(self.handle))

    def stats(self) -> dict:
        s = CeStats()
        self._lib.ce_get_stats(self.handle, ctypes.byref(s))
        return {
            "stored_points": int(s.stored_points),
            "active_latest": int(s.active_latest),
            "latest_version": int(s.latest_version),
            "trees_built": int(s.trees_built),
            "tree_nodes_total": int(s.tree_nodes_total),
            "batch_calls": int(s.batch_calls),
        }

    def _check(self, rc: int, what: str) -> None:
        if rc != 0:
            raise EngineError(f"{what} failed with native status {rc}")

    # -- ingestion ---------------------------------------------------------

    def load_initial(self, xs: Sequence[int], ys: Sequence[int], zs: Sequence[int],
                     ids: Sequence[int], sevs: Sequence[int]) -> None:
        xa, ya, za = q_array(xs), q_array(ys), q_array(zs)
        ia, sa = q_array(ids), i_array(sevs)
        n = len(xa)
        if not (len(ya) == len(za) == len(ia) == len(sa) == n):
            raise EngineError("load_initial: array lengths differ")
        rc = self._lib.ce_load_initial(
            self.handle, n,
            array_addr(xa), array_addr(ya), array_addr(za),
            array_addr(ia), array_addr(sa),
        )
        self._check(rc, "ce_load_initial")

    def apply_round(self, round_no: int,
                    adds: Sequence, hide_ids: Sequence[int]) -> None:
        """Apply a round.

        ``adds`` is a sequence of objects exposing ``id,x,y,z,sev``
        (crackdesk.scenario.Crack) or a tuple of five sequences.
        """
        if adds and hasattr(adds[0], "id"):
            ax = q_array(p.x for p in adds)
            ay = q_array(p.y for p in adds)
            az = q_array(p.z for p in adds)
            aid = q_array(p.id for p in adds)
            asv = i_array(p.sev for p in adds)
        elif adds:
            ax, ay, az, aid, asv = (
                q_array(adds[0]), q_array(adds[1]), q_array(adds[2]),
                q_array(adds[3]), i_array(adds[4]),
            )
        else:
            # Round with only hides (or no events at all).
            ax = ay = az = aid = q_array([])
            asv = i_array([])
        hid = q_array(hide_ids) if hide_ids else q_array([])
        rc = self._lib.ce_apply_round(
            self.handle, round_no, len(aid),
            array_addr(ax), array_addr(ay), array_addr(az),
            array_addr(aid), array_addr(asv),
            len(hid), array_addr(hid) if len(hid) else None,
        )
        self._check(rc, f"ce_apply_round round {round_no}")

    # -- queries -----------------------------------------------------------

    def query_batch(self,
                    qx: array, qy: array, qz: array, rad: array,
                    version: int = -1,
                    strides: Sequence[int] = (1, 1, 1, 1),
                    origins: Sequence[int] = (0, 0, 0, 0),
                    use_scan: bool = False,
                    n: int | None = None):
        """Run one strided batch query.

        Parameters
        ----------
        qx,qy,qz,rad : int64 ``array`` buffers.  For SoA layouts each axis
                        buffer holds one element per query (length ``n``).
                        For an interleaved AoS block the three axis pointers
                        alias one buffer of length ``3n`` with strides 3 and
                        per-axis origins 0/1/2; in that case pass ``n``
                        explicitly (it otherwise defaults to ``len(rad)``,
                        which is always the per-query radius vector).
        strides       : signed element stride per axis between rows.
        origins       : element offset of logical row 0 inside each buffer
                        (use ``n-1`` together with ``stride=-1`` for a
                        reversed slice).
        use_scan      : use the C++ full-table-scan contrast instead of the
                        KD-tree.
        n             : number of query rows (default ``len(rad)``).

        Returns
        -------
        (counts, max_sev, min_id) : three arrays (int64, int32, int64).
        """
        n = len(rad) if n is None else n
        if n <= 0:
            raise EngineError("query_batch: n must be positive")
        if len(rad) < n:
            raise EngineError("query_batch: radius buffer shorter than n")
        oc = q_array([0]) * n
        om = i_array([0]) * n
        oid = q_array([0]) * n

        bases = [
            array_addr(qx) + origins[0] * qx.itemsize,
            array_addr(qy) + origins[1] * qy.itemsize,
            array_addr(qz) + origins[2] * qz.itemsize,
            array_addr(rad) + origins[3] * rad.itemsize,
        ]
        fn = self._lib.ce_query_batch_scan if use_scan else self._lib.ce_query_batch
        rc = fn(
            self.handle, version, n,
            bases[0], strides[0],
            bases[1], strides[1],
            bases[2], strides[2],
            bases[3], strides[3],
            array_addr(oc), array_addr(om), array_addr(oid),
        )
        self._check(rc, "ce_query_batch_scan" if use_scan else "ce_query_batch")
        return oc, om, oid

    def query(self, x: int, y: int, z: int, radius: int, version: int = -1):
        """Convenience single-query wrapper returning (count, max_sev, min_id)."""
        qx, qy, qz, rr = q_array([x]), q_array([y]), q_array([z]), q_array([radius])
        c, s, i = self.query_batch(qx, qy, qz, rr, version=version)
        return int(c[0]), int(s[0]), int(i[0])
