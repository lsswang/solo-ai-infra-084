/*
 * crack_engine.cpp — Native spatial search engine.
 *
 * Design choice (see README.md for the full trade-off write-up):
 *   - Flat-array, balanced KD-tree per immutable scan version.  Splitting
 *     on the widest-spread axis and pruning with the exact split-plane
 *     gap keeps queries robust for both tiny local radii and cross-scale
 *     radii / hot clusters, unlike a fixed-cell uniform grid.
 *   - Eight re-inspection rounds are discrete batch events.  Hiding is a
 *     tombstone flag (no deletion / no in-tree rebalancing); after each
 *     round a fresh KD snapshot for that version is rebuilt over the
 *     active set.  Rebuilding ~50k nodes x9 versions costs only a few
 *     milliseconds and leaves every query on a static, optimal tree; the
 *     retained snapshots also give exact old-version replay for the
 *     release desk's snapshot review.
 *   - All distance arithmetic is exact 128-bit integer.  Axis bounds are
 *     first checked in signed 128-bit so the squared-sum itself is
 *     evaluated in unsigned 128 without any overflow, even for int64
 *     coordinates near the extremes.
 */

#include "crack_engine.h"

#include <algorithm>
#include <cstdint>
#include <cstring>
#include <memory>
#include <unordered_map>
#include <vector>

namespace {

using i128 = __int128_t;
using u128 = __uint128_t;

constexpr int32_t ERR_BAD_HANDLE = -1;
constexpr int32_t ERR_BAD_N = -2;
constexpr int32_t ERR_BAD_VERSION = -3;
constexpr int32_t ERR_NULL_PTR = -4;
constexpr int32_t ERR_NEG_RADIUS = -5;
constexpr int32_t ERR_BAD_ROUND = -6;
constexpr int32_t ERR_UNKNOWN_ID = -7;
constexpr int32_t ERR_BAD_SEVERITY = -8;

struct Point {
    int64_t x = 0;
    int64_t y = 0;
    int64_t z = 0;
    int64_t id = 0;
    int32_t sev = 0;
    int32_t born = 0;       /* version in which the crack was inserted   */
    int32_t hidden_at = 0;  /* version in which masked; 0 == still active */
};

struct Node {
    int32_t left = -1;
    int32_t right = -1;
    int32_t point = -1;     /* index into CeEngine::points */
    uint8_t dim = 0;        /* split axis: 0=x, 1=y, 2=z   */
    uint8_t pad[3] = {0, 0, 0};
};

inline int64_t coord_of(const Point& p, int dim) {
    return dim == 0 ? p.x : (dim == 1 ? p.y : p.z);
}

inline bool active_at(const Point& p, int32_t version) {
    return p.born <= version && (p.hidden_at == 0 || p.hidden_at > version);
}

/*
 * Exact inclusive radius test.  Returns true iff
 *   (p.x-qx)^2 + (p.y-qy)^2 + (p.z-qz)^2 <= r^2
 * evaluated with 128-bit integers (Python-int semantics).
 *
 * The per-axis |delta| <= r shortcut is an exact necessary condition and
 * keeps every squared magnitude inside int64 range; the three squares are
 * then summed in unsigned 128 (sum <= 3*(2^63-1)^2 < 2^128).
 */
inline bool within_radius(const Point& p,
                         int64_t qx, int64_t qy, int64_t qz, int64_t r,
                         u128 r2) {
    i128 dx = static_cast<i128>(p.x) - static_cast<i128>(qx);
    i128 dy = static_cast<i128>(p.y) - static_cast<i128>(qy);
    i128 dz = static_cast<i128>(p.z) - static_cast<i128>(qz);
    i128 rr = static_cast<i128>(r);
    if (dx < -rr || dx > rr || dy < -rr || dy > rr || dz < -rr || dz > rr) {
        return false;
    }
    auto square_magnitude = [](i128 d) -> u128 {
        int64_t m = static_cast<int64_t>(d < 0 ? -d : d);  // |d| <= r <= INT64_MAX
        return static_cast<u128>(static_cast<uint64_t>(m)) *
               static_cast<u128>(static_cast<uint64_t>(m));
    };
    u128 d2 = square_magnitude(dx) + square_magnitude(dy) + square_magnitude(dz);
    return d2 <= r2;
}

struct Aggregate {
    int64_t count = 0;
    int32_t best_sev = -1;
    int64_t best_id = 0;

    inline void add(const Point& p) {
        ++count;
        if (p.sev > best_sev) {
            best_sev = p.sev;
            best_id = p.id;
        } else if (p.sev == best_sev && p.id < best_id) {
            best_id = p.id;  /* tie: smallest crack number at top severity */
        }
    }
};

class KdTree {
public:
    std::vector<Node> nodes;
    int32_t root = -1;

    int32_t build(const std::vector<Point>& points,
                  std::vector<int32_t>& order,
                  int32_t lo, int32_t hi) {
        if (lo >= hi) {
            return -1;
        }
        /* Choose the axis with the widest exact (128-bit) spread. */
        int dim = 0;
        i128 best_spread = -1;
        for (int d = 0; d < 3; ++d) {
            i128 mn = static_cast<i128>(coord_of(points[order[lo]], d));
            i128 mx = mn;
            for (int32_t k = lo + 1; k < hi; ++k) {
                i128 v = static_cast<i128>(coord_of(points[order[k]], d));
                if (v < mn) mn = v;
                if (v > mx) mx = v;
            }
            i128 spread = mx - mn;
            if (spread > best_spread) {
                best_spread = spread;
                dim = d;
            }
        }

        int32_t mid = lo + (hi - lo) / 2;
        const int split_dim = dim;
        std::nth_element(
            order.begin() + lo, order.begin() + mid, order.begin() + hi,
            [&](int32_t a, int32_t b) {
                const Point& pa = points[a];
                const Point& pb = points[b];
                int64_t ca = coord_of(pa, split_dim);
                int64_t cb = coord_of(pb, split_dim);
                if (ca != cb) return ca < cb;
                return pa.id < pb.id;  /* deterministic tie break */
            });

        int32_t node_id = static_cast<int32_t>(nodes.size());
        nodes.push_back(Node{});
        nodes[node_id].point = order[mid];
        nodes[node_id].dim = static_cast<uint8_t>(dim);

        int32_t left = build(points, order, lo, mid);
        int32_t right = build(points, order, mid + 1, hi);
        nodes[node_id].left = left;
        nodes[node_id].right = right;
        return node_id;
    }

    /*
     * Iterative split-plane range search with a fixed DFS stack (the tree is
     * a balanced midpoint build, so depth is ~log2 N and the pending-sibling
     * stack stays tiny).  Textbook pruning: when the query is strictly on
     * one side of the split plane and the plane gap exceeds r, the opposite
     * subtree lies entirely outside the sphere.  Equal coordinates / ties
     * always push both children (gap == 0).
     */
    void query(const std::vector<Point>& points, int32_t root_id,
               int64_t qx, int64_t qy, int64_t qz,
               int64_t radius, u128 r2, Aggregate& agg) const {
        int32_t stack[512];
        int top = 0;
        stack[top++] = root_id;
        i128 rr = static_cast<i128>(radius);

        while (top > 0) {
            int32_t node_id = stack[--top];
            if (node_id < 0) {
                continue;
            }
            const Node& node = nodes[static_cast<size_t>(node_id)];
            const Point& p = points[node.point];
            if (within_radius(p, qx, qy, qz, radius, r2)) {
                agg.add(p);
            }

            const int d = node.dim;
            int64_t qc = (d == 0 ? qx : (d == 1 ? qy : qz));
            int64_t pc = coord_of(p, d);
            i128 gap = static_cast<i128>(qc) - static_cast<i128>(pc);
            bool far_side_reachable = (gap >= -rr && gap <= rr);  /* |gap| <= r */

            int32_t near_child;
            int32_t far_child;
            if (qc < pc) {
                near_child = node.left;   /* <= split plane */
                far_child = node.right;   /* >= split plane */
            } else {
                near_child = node.right;
                far_child = node.left;
            }
            /* Push far first so the near subtree is consumed first (order is
             * irrelevant to the aggregate; this only improves locality).
             * The midpoint build is balanced: for any feasible point count
             * the DFS pending stack stays below 64 entries. */
            if (far_side_reachable) {
                stack[top++] = far_child;
            }
            stack[top++] = near_child;
        }
    }
};

}  // namespace

struct CeEngine {
    std::vector<Point> points;
    std::unordered_map<int64_t, int32_t> id_index;
    std::vector<std::unique_ptr<KdTree>> trees;  /* one cached tree per version */
    int32_t latest_version = -1;               /* -1 until initial scan loads */
    int64_t batch_calls = 0;
};

namespace {

int32_t build_version_tree(CeEngine* e, int32_t version) {
    std::vector<int32_t> order;
    order.reserve(e->points.size());
    for (int32_t i = 0; i < static_cast<int32_t>(e->points.size()); ++i) {
        if (active_at(e->points[i], version)) {
            order.push_back(i);
        }
    }
    auto tree = std::make_unique<KdTree>();
    if (!order.empty()) {
        tree->root = tree->build(e->points, order, 0, static_cast<int32_t>(order.size()));
    }
    e->trees.push_back(std::move(tree));
    return 0;
}

inline int64_t read_strided(const int64_t* base, int64_t stride_elements, int64_t i) {
    return base[static_cast<ptrdiff_t>(i) * static_cast<ptrdiff_t>(stride_elements)];
}

int32_t run_batch(CeEngine* e, int32_t version, int64_t nq,
                   const int64_t* qx, int64_t sx,
                   const int64_t* qy, int64_t sy,
                   const int64_t* qz, int64_t sz,
                   const int64_t* rad, int64_t sr,
                   int64_t* out_count, int32_t* out_maxsev, int64_t* out_minid,
                   bool use_tree) {
    if (e == nullptr) return ERR_BAD_HANDLE;
    if (nq < 0) return ERR_BAD_N;
    if (nq == 0) return 0;
    int32_t v = (version < 0 ? e->latest_version : version);
    if (v < 0 || v > e->latest_version ||
        v >= static_cast<int32_t>(e->trees.size())) {
        return ERR_BAD_VERSION;
    }
    if (qx == nullptr || qy == nullptr || qz == nullptr || rad == nullptr ||
        out_count == nullptr || out_maxsev == nullptr || out_minid == nullptr) {
        return ERR_NULL_PTR;
    }

    std::vector<int32_t> active_order;
    const KdTree* tree = nullptr;
    if (use_tree) {
        tree = e->trees[static_cast<size_t>(v)].get();
    } else {
        active_order.reserve(e->points.size());
        for (int32_t i = 0; i < static_cast<int32_t>(e->points.size()); ++i) {
            if (active_at(e->points[i], v)) active_order.push_back(i);
        }
    }

    for (int64_t i = 0; i < nq; ++i) {
        int64_t qxi = read_strided(qx, sx, i);
        int64_t qyi = read_strided(qy, sy, i);
        int64_t qzi = read_strided(qz, sz, i);
        int64_t r = read_strided(rad, sr, i);
        if (r < 0) return ERR_NEG_RADIUS;
        u128 r2 = static_cast<u128>(static_cast<uint64_t>(r)) *
                  static_cast<u128>(static_cast<uint64_t>(r));

        Aggregate agg;
        if (use_tree) {
            tree->query(e->points, tree->root, qxi, qyi, qzi, r, r2, agg);
        } else {
            for (int32_t idx : active_order) {
                const Point& p = e->points[static_cast<size_t>(idx)];
                if (within_radius(p, qxi, qyi, qzi, r, r2)) {
                    agg.add(p);
                }
            }
        }

        out_count[i] = agg.count;
        out_maxsev[i] = agg.count > 0 ? agg.best_sev : 0;
        out_minid[i] = agg.count > 0 ? agg.best_id : 0;
    }
    ++e->batch_calls;
    return 0;
}

}  // namespace

extern "C" {

CeEngine* ce_create(void) {
    try {
        return new CeEngine();
    } catch (...) {
        return nullptr;
    }
}

void ce_destroy(CeEngine* engine) {
    delete engine;
}

int32_t ce_load_initial(CeEngine* engine, int64_t n,
                        const int64_t* x, const int64_t* y, const int64_t* z,
                        const int64_t* ids, const int32_t* sev) {
    try {
        if (engine == nullptr) return ERR_BAD_HANDLE;
        if (n < 0) return ERR_BAD_N;
        if (n > 0 && (x == nullptr || y == nullptr || z == nullptr ||
                      ids == nullptr || sev == nullptr)) {
            return ERR_NULL_PTR;
        }
        if (!engine->points.empty() || !engine->trees.empty()) {
            return ERR_BAD_ROUND;  /* one initial load per engine */
        }
        engine->points.reserve(static_cast<size_t>(n) + 64);
        engine->id_index.reserve(static_cast<size_t>(n) * 2 + 16);
        for (int64_t i = 0; i < n; ++i) {
            int32_t s = sev[i];
            if (s < 1 || s > 5) return ERR_BAD_SEVERITY;
            int64_t id = ids[i];
            if (id <= 0 || engine->id_index.count(id) != 0) return ERR_UNKNOWN_ID;
            Point p;
            p.x = x[i]; p.y = y[i]; p.z = z[i];
            p.id = id; p.sev = s; p.born = 0; p.hidden_at = 0;
            int32_t idx = static_cast<int32_t>(engine->points.size());
            engine->points.push_back(p);
            engine->id_index.emplace(id, idx);
        }
        engine->latest_version = 0;
        return build_version_tree(engine, 0);
    } catch (...) {
        return -99;
    }
}

int32_t ce_apply_round(CeEngine* engine, int32_t round,
                       int64_t na,
                       const int64_t* ax, const int64_t* ay, const int64_t* az,
                       const int64_t* aid, const int32_t* asev,
                       int64_t nh, const int64_t* hide_ids) {
    try {
        if (engine == nullptr) return ERR_BAD_HANDLE;
        if (round != engine->latest_version + 1) return ERR_BAD_ROUND;
        if (na < 0 || nh < 0) return ERR_BAD_N;
        if (na > 0 && (ax == nullptr || ay == nullptr || az == nullptr ||
                       aid == nullptr || asev == nullptr)) {
            return ERR_NULL_PTR;
        }
        if (nh > 0 && hide_ids == nullptr) return ERR_NULL_PTR;

        for (int64_t i = 0; i < na; ++i) {
            int32_t s = asev[i];
            if (s < 1 || s > 5) return ERR_BAD_SEVERITY;
            int64_t id = aid[i];
            if (id <= 0 || engine->id_index.count(id) != 0) return ERR_UNKNOWN_ID;
            Point p;
            p.x = ax[i]; p.y = ay[i]; p.z = az[i];
            p.id = id; p.sev = s; p.born = round; p.hidden_at = 0;
            int32_t idx = static_cast<int32_t>(engine->points.size());
            engine->points.push_back(p);
            engine->id_index.emplace(id, idx);
        }

        for (int64_t i = 0; i < nh; ++i) {
            int64_t id = hide_ids[i];
            auto it = engine->id_index.find(id);
            if (it == engine->id_index.end()) return ERR_UNKNOWN_ID;
            Point& p = engine->points[static_cast<size_t>(it->second)];
            if (p.hidden_at == 0) {
                p.hidden_at = round;  /* first mask wins for snapshot history */
            }
            /* Re-masking an already hidden crack is an idempotent no-op. */
        }

        engine->latest_version = round;
        return build_version_tree(engine, round);
    } catch (...) {
        return -99;
    }
}

int32_t ce_latest_version(const CeEngine* engine) {
    return engine == nullptr ? -1 : engine->latest_version;
}

void ce_get_stats(const CeEngine* engine, CeStats* out) {
    if (engine == nullptr || out == nullptr) return;
    std::memset(out, 0, sizeof(*out));
    out->stored_points = static_cast<int64_t>(engine->points.size());
    int64_t active = 0;
    for (const Point& p : engine->points) {
        if (active_at(p, engine->latest_version)) ++active;
    }
    out->active_latest = active;
    out->latest_version = engine->latest_version;
    out->trees_built = static_cast<int32_t>(engine->trees.size());
    int64_t nodes = 0;
    for (const auto& tree : engine->trees) {
        nodes += static_cast<int64_t>(tree->nodes.size());
    }
    out->tree_nodes_total = nodes;
    out->batch_calls = engine->batch_calls;
}

const char* ce_version_string(void) {
    return "crack-engine-cpp/1.0 (exact-i128-kdtree)";
}

int32_t ce_query_batch(CeEngine* engine, int32_t version, int64_t nq,
                       const int64_t* qx, int64_t sx,
                       const int64_t* qy, int64_t sy,
                       const int64_t* qz, int64_t sz,
                       const int64_t* rad, int64_t sr,
                       int64_t* out_count, int32_t* out_maxsev, int64_t* out_minid) {
    try {
        return run_batch(engine, version, nq, qx, sx, qy, sy, qz, sz, rad, sr,
                          out_count, out_maxsev, out_minid, /*use_tree=*/true);
    } catch (...) {
        return -99;
    }
}

int32_t ce_query_batch_scan(CeEngine* engine, int32_t version, int64_t nq,
                            const int64_t* qx, int64_t sx,
                            const int64_t* qy, int64_t sy,
                            const int64_t* qz, int64_t sz,
                            const int64_t* rad, int64_t sr,
                            int64_t* out_count, int32_t* out_maxsev, int64_t* out_minid) {
    try {
        return run_batch(engine, version, nq, qx, sx, qy, sy, qz, sz, rad, sr,
                          out_count, out_maxsev, out_minid, /*use_tree=*/false);
    } catch (...) {
        return -99;
    }
}

}  // extern "C"
