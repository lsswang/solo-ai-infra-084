/*
 * crack_engine.h — Native micro-crack spatial search engine (C ABI).
 *
 * The engine stores wide integer nanometer coordinates (int64 per axis),
 * crack numbers (int64 ids) and severity levels (int32, 1..5).  Every
 * radius predicate is evaluated with exact 128-bit integer squared
 * distance and the boundary is inclusive (<=).  No floating point is used
 * anywhere in the distance path, so large coordinates and radius-edge
 * points are classified exactly like an arbitrary-precision Python oracle.
 *
 * The ABI is deliberately small and stable so the Python upper desk can
 * bind it with ctypes (one batched call per inspection batch; the hot
 * query loop never crosses the language boundary per query).
 */
#ifndef CRACK_ENGINE_H
#define CRACK_ENGINE_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct CeEngine CeEngine;

typedef struct CeStats {
    int64_t stored_points;      /* every appended crack, hidden or active  */
    int64_t active_latest;     /* active cracks at the latest version      */
    int32_t latest_version;    /* 0 = initial scan, 1..8 = re-inspection    */
    int32_t trees_built;       /* number of version snapshots indexed       */
    int64_t tree_nodes_total;  /* sum of KD nodes across cached snapshots   */
    int64_t batch_calls;       /* number of batched query calls served      */
} CeStats;

/* Lifecycle. ce_create returns NULL only on allocation failure. */
CeEngine* ce_create(void);
void      ce_destroy(CeEngine* engine);

/*
 * Load the initial 40k-ish scan as version 0.  All six arrays are
 * contiguous and have `n` elements:
 *   x,y,z : int64 nanometer coordinates (2D scans use z == 0)
 *   ids   : int64 positive, globally unique crack numbers
 *   sev   : int32 severity (higher = worse)
 * Returns 0 on success, negative on invalid arguments.
 */
int32_t ce_load_initial(CeEngine* engine, int64_t n,
                        const int64_t* x, const int64_t* y, const int64_t* z,
                        const int64_t* ids, const int32_t* sev);

/*
 * Apply one re-inspection round.  `round` must equal latest_version + 1.
 * Adds `na` new cracks (born at this version) and hides `nh` existing
 * crack ids (tombstones; first mask wins for version history).  Add arrays
 * may be NULL when na == 0; hide_ids may be NULL when nh == 0.
 * The KD snapshot for the new version is built eagerly so later queries
 * never pay index-build cost.
 */
int32_t ce_apply_round(CeEngine* engine, int32_t round,
                       int64_t na,
                       const int64_t* ax, const int64_t* ay, const int64_t* az,
                       const int64_t* aid, const int32_t* asev,
                       int64_t nh, const int64_t* hide_ids);

int32_t ce_latest_version(const CeEngine* engine);
void    ce_get_stats(const CeEngine* engine, CeStats* out);
const char* ce_version_string(void);

/*
 * Batched radius query against snapshot `version` (pass a negative value
 * for the latest version).  For query row i the engine reads
 *   qx[i] = qx_base[(ptrdiff_t)i * sx]
 * and likewise for y/z/radius, where the strides are SIGNED ELEMENT
 * strides.  This supports, with zero copies:
 *   - contiguous SoA forward layout : stride = +1, base = &array[0]
 *   - reversed numpy-style slice    : base = &array[n-1], stride = -1
 *   - interleaved AoS block         : base = &block[0], stride = 3
 *
 * Outputs are contiguous caller-owned arrays of length nq:
 *   out_count[i]   : number of active cracks with d2 <= radius^2
 *   out_maxsev[i]  : highest severity among hits (0 when empty)
 *   out_minid[i]   : smallest crack id among hits at out_maxsev
 *                    (0 when empty; ids are positive)
 * Returns 0 on success, negative error code otherwise.
 */
int32_t ce_query_batch(CeEngine* engine, int32_t version, int64_t nq,
                       const int64_t* qx, int64_t sx,
                       const int64_t* qy, int64_t sy,
                       const int64_t* qz, int64_t sz,
                       const int64_t* rad, int64_t sr,
                       int64_t* out_count,
                       int32_t* out_maxsev,
                       int64_t* out_minid);

/*
 * Same semantics and ABI as ce_query_batch but with a plain linear scan
 * over the version's active table.  Provided as the structural contrast
 * ("the old full-table scan") and as an internal cross-check oracle for
 * the KD-tree results.
 */
int32_t ce_query_batch_scan(CeEngine* engine, int32_t version, int64_t nq,
                            const int64_t* qx, int64_t sx,
                            const int64_t* qy, int64_t sy,
                            const int64_t* qz, int64_t sz,
                            const int64_t* rad, int64_t sr,
                            int64_t* out_count,
                            int32_t* out_maxsev,
                            int64_t* out_minid);

#ifdef __cplusplus
} /* extern "C" */
#endif

#endif /* CRACK_ENGINE_H */
