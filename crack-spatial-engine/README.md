# crack-spatial-engine — 四万微裂纹点云的原生空间检索引擎 + 航材返修签发台

面向航空发动机叶片超声/光学二维扫描的本地空间检索与返修签发闭环：

- **底层引擎**：C++17 编写、`extern "C"` 稳定 ABI 的共享库 `libcrackengine.so`，
  承接宽整型（int64 纳米坐标）裂纹点、裂纹编号与 1–5 级严重度；
  支持初始扫描 + 八个复检轮次的**增补 / 屏蔽（墓碑）**与**版本快照查询**；
  成批半径查询一律使用 **`unsigned __int128` 精确平方距离（边界 `<=` 含点）**，
  输出 `(活性裂纹个数, 最高严重度, 同级最小编号)`，无浮点舍入、无 64 位乘法溢出。
- **上层签发台**：Python + ctypes + SQLite 的航材返修签发台，读取引擎邻域三元组、
  扫描版次，联动剩余疲劳循环、航材隔离锁、无损探伤师名额，出具
  **放行 / 扣留返修 / 隔离拒放 / 疲劳限用 / 排队待检** 五类单据；
  工单以工单号为主键，**BEFORE UPDATE/DELETE 触发器永久封存**，重复签发与篡改留审计痕。
- **验收**：冷编译起步；19 项单元/对拍测试；全量 12,000 查询与纯 Python 任意精度
  基线逐条一致（正序连续、逆序负跨步、交错 stride=3 三种入参）；
  40k→55,435 存点 / 48,439 活性 + 12,000 查询的压测中，一核打包五回
  P50≈100–105 ms、长尾 max≤112 ms（限 150 ms），相对解释型参照加速 **331–373×**
  （阈值 50×），单进程峰值 RSS **67 MiB**（限 128 MiB）。

> 实测环境：aarch64 Linux（Lima 虚拟机，g++ 12.2，Python 3.11.2，SQLite 3.40），
> 进程 `sched_setaffinity` 绑定单核；`/workspace` 为 virtiofs 共享挂载，
> 压测 SQLite 库默认写本地 `/tmp/crack-spatial-bench-dbs`（可用
> `CRACK_BENCH_DB_DIR` 覆盖），报告与证据副本写 `results/`。

---

## 1. 一分钟验收

```bash
# 从无缓存冷编译开始，跑完测试 + 连环演示 + 全量压测与硬阈值判定
bash run_acceptance.sh

# 或分步：
bash build.sh                                   # 冷编译 build/libcrackengine.so
PYTHONPATH=python python3 -m unittest discover -s tests -t . -v
PYTHONPATH=python python3 scripts/chain_demo.py
PYTHONPATH=python python3 bench/benchmark.py     # 生成 results/benchmark_report.{json,md}
```

也可用 `make acceptance | make test | make demo | make bench | make clean`。

验收脚本在任一环节失败时非零退出；完整日志在 `results/acceptance.log`，
机器可读结果在 `results/benchmark_report.json`，人读摘要在
`results/benchmark_summary.md`。

---

## 2. 设计选型与权衡（自主拿捏的几条原生路径）

### 2.1 空间结构：扁平数组 KD 树 + 每版本快照重建（选定）

| 候选路径 | 优点 | 退化/代价 | 本项目结论 |
|---|---|---|---|
| 均匀网格分桶 | 局部查询 O(邻域)、增删 O(1)、实现简单 | 跨量级半径要遍历大量空桶/巨格；局部高密聚类单桶膨胀；单元尺寸难兼顾 0 半径与毫米级半径 | 不选为主结构。本场景半径从 0（精确重合）到 1.2e6 nm、且存在 40 个高密簇，固定网格必然在两端退化 |
| 增量 R 树 / 动态 KD | 支持在线增删、查询剪枝稳健 | 树内重平衡/分裂复杂；墓碑删除需维护；跨语言 ABI 下内存与锁成本高 | 不选。八轮复检是**离散批量事件**而非逐条流式写入 |
| **扁平数组 KD 树（选定）** | 分割面剪枝对跨尺度半径与聚类都稳健；节点为 `{left,right,point,dim}` 定长结构数组，缓存友好；构建用 `nth_element` 中位划分 + 最宽轴 | 静态树；更新需重建 | 每轮结束对该版本活性集**整体重建一棵快照树**：9 棵树共 396,995 节点，八轮重建合计仅 ~68 ms（含封送）；查询始终落在最优静态树上，且天然支持**旧版次快照复查** |

更新策略对应简报中的"墓碑懒重建 vs 树内重平衡"权衡：隐藏只写 `hidden_at`
墓碑标志（首掩获胜，保证历史版本语义不变），不做树内删除/重平衡；
每轮批量重建当前版本树，旧版本树保留供签发台按工单记录的 `scan_version` 重放。

引擎内同时保留 `ce_query_batch_scan`（C++ 全表扫）作为结构对照与内部交叉校验：
同规模 12k 批量下 KD P50 51 ms vs 全表扫 3,304 ms（**64.5×**），
二者与 Python 基线三方结果完全一致。

### 2.2 精确距离：128 位整数，杜绝两类事故

- 坐标/编号/半径均为 int64；距离平方在 `unsigned __int128` 中求和比较，
  语义与 Python 任意精度整数一致；全程无 `float/double`。
- 先在 signed 128 位中做每轴 `|Δ| <= r` 的精确必要条件短路：
  通过的轴满足 `|Δ| <= r <= INT64_MAX`，平方幅值用 u128 计算，
  三轴之和 `<= 3*(2^63-1)^2 < 2^128`，**任何 int64 坐标组合都不溢出**。
- 边界严格 `d2 <= r^2`（含等号）。测试用 4e12 原点 + 5e9 半径的
  3-4-5 放大勾股三元组（单腿平方 9e18/16e18，已越过 int64 乘积范围），
  并构造 `+1 nm` 压线外侧点；`tests/test_accuracy.py` 还演示了朴素
  int64 回绕与 float64 尾数丢失会给出错误判定，而本引擎与基线一致。

### 2.3 入参布局：带符号步长 ABI，免拷贝直读

批量 ABI 对每条轴接收 `base 指针 + signed element stride`，一行查询 i 读
`base[i*stride]`：

- 正序连续 SoA：四个 `array('q')`，`stride=+1, origin=0`；
- **逆序跨步切片**（模拟 `arr[::-1]` 的负 stride 视图）：base 指向缓冲末元素、
  `stride=-1`，原生侧零拷贝反向直读，输出行再按映射对齐回逻辑队列；
- 交错 AoS 块：同一 `block` 同时作 x/y/z 基址，`stride=3`、轴 origin=0/1/2。

Python 侧用 stdlib `array` + `ctypes` 封送（无 numpy 依赖、无额外重依赖），
每 12k 批只有**一次**跨语言调用；压测计时把"从 Python 队列重建缓冲"的封送
（~1.5 ms）计入打包趟。

### 2.4 上层签发台与封存

业务规则（`crackdesk/desk.py::decide` 为纯函数，单条与批量共用）按优先级：

1. `count>0 且 max_severity >= 3` → **扣留返修 DETAIN_REPAIR**（裂纹突增最高优先）；
2. 挂 `isolation_lock` → **隔离拒放 ISOLATION_REJECT**；
3. `fatigue_cycles < 10_000` → **疲劳循环不足扣留 CYCLE_HOLD**；
4. NDT 名额 `<=0` → **排队待检 QUEUE_PENDING**；
5. 全部满足 → **放行 RELEASED**，并原子预留 1 个探伤名额。

封存机制：`work_orders.wo_no` 主键；`BEFORE UPDATE` / `BEFORE DELETE`
触发器 `RAISE(ABORT)`，连直接 SQL 改删都被拒；重复签发已封存单号抛
`SealedOrderError` 并写 `audit_log`；签发、重复拒绝、快照复查全部留痕。
`review_snapshot(wo_no, engine)` 用工单记录的查询参数与 `scan_version`
重放引擎，核对封存的 `(count,max_sev,min_id)`——旧版次快照复查闭环。

压测打包路径 `issue_batch_packed` 与单条 `issue` 走同一 `decide`，
在一个事务内 `executemany` 写入 12,000 工单 + 12,000 审计行并扣减名额池；
压测库位于本地文件系统（见上文环境说明）。

---

## 3. 目录结构

```
crack-spatial-engine/
├── build.sh                 # 冷编译 libcrackengine.so（g++/clang++，-O3 -std=c++17）
├── run_acceptance.sh        # 冷编译 + 测试 + 演示 + 压测，全绿才退出 0
├── Makefile
├── src/
│   ├── crack_engine.h       # 稳定 C ABI（生命周期/入轮/版本批量查询/统计）
│   └── crack_engine.cpp     # __int128 距离 + 扁平 KD 树 + 版本快照 + 全表扫对照
├── python/crackdesk/
│   ├── native.py            # ctypes 绑定、array 封送、带符号步长批量 API
│   ├── baseline.py          # 纯 Python 任意精度全表扫 oracle（唯一真值）
│   ├── scenario.py          # 确定性 40k+8 轮+12k 查询场景（seed=20261211）
│   └── desk.py              # 签发台：业务规则、SQLite 封存触发器、批量落库、快照复查
├── tests/
│   ├── test_accuracy.py     # 边界/退化/八轮/三布局/全规模分层对拍（10 个用例类方法）
│   └── test_desk.py         # 规则表、单片连环链、封存、名额池、批量持久化（9 个用例）
├── scripts/chain_demo.py    # 连环核验可运行演示（打印五阶段台账与审计）
├── bench/benchmark.py       # 压测 + 全量对拍 + 五回 P50/长尾 + 内存与阈值判定
└── results/                 # 报告 JSON/MD、验收日志、探针库证据（运行后生成）
```

## 4. 引擎 ABI 摘要

```c
CeEngine* ce_create(void);
void      ce_destroy(CeEngine*);
int32_t   ce_load_initial(engine, n, x,y,z, ids, sev);          // version 0
int32_t   ce_apply_round(engine, round, na, ax,ay,az,aid,asev,
                         nh, hide_ids);                         // round=1..8
int32_t   ce_query_batch(engine, version /*-1=最新*/, nq,
                         qx, sx, qy, sy, qz, sz, rad, sr,      // 带符号元素步长
                         out_count, out_maxsev, out_minid);
int32_t   ce_query_batch_scan(...);                            // 全表扫对照
void      ce_get_stats(engine, CeStats*);
```

状态码：`0` 成功；负值为 `ERR_BAD_HANDLE/BAD_N/BAD_VERSION/NULL_PTR/
NEG_RADIUS/BAD_ROUND/UNKNOWN_ID/BAD_SEVERITY`，Python 层统一转 `EngineError`。

## 5. 验收结果（本次冷编译实测，摘要）

| 验收维度 | 结果 |
|---|---|
| 冷编译 | g++ 12.2 ` -O3 -Wall -Wextra -Wpedantic` 零警告，ABI 符号导出校验通过 |
| 准确性 | 19 项 unittest 全过；12,000 条全量查询 × 最终版，KD 正序/逆序/扫描与 Python 基线 **0 差异**；另覆盖 v0/v3/v8 分层 × 三布局、大坐标压线、零半径重合、空区、全屏蔽、重叠坐标与同级最小编号 |
| 业务联动 | 连环五阶段 + 邻叶对照全部符合；重复签发与直接 UPDATE/DELETE 被拒；审计留痕；v0/v1 旧版次复查一致；批量 300 单重开库仍在且触发器有效 |
| 建库 | 初始 40,000 点封送 + v0 KD：**12.6 ms** |
| 更新 | 八轮（+15,435 / 藏 6,996，9 棵快照树 396,995 节点）合计 **67.7 ms**，每轮 7.9–9.0 ms |
| 查询内核 | 12k 批量 KD P50 **51.2 ms**（正序）/ 53.5 ms（逆序），约 23 万查询/s；C++ 全表扫 3,304 ms |
| 打包五回（正序） | 111.98 / 104.16 / 107.23 / 103.86 / 105.27 ms；P50 **105.3**，P95 111.0，max **112.0** |
| 打包五回（逆序） | 96.57 / 98.06 / 100.33 / 100.57 / 99.45 ms；P50 **99.5**，P95 100.5，max **100.6** |
| 解释型参照 | 纯 Python 全表扫 581,268,000 次精确检查：**37.08 s**（15.7M 检查/s） |
| 加速比 | 正序 P50 **352×**（最差趟 331×）；逆序 P50 **373×**（最差趟 369×）——均 ≫ 50× |
| 单进程峰值 RSS | **67.42 MiB** ≤ 128 MiB |
| 硬阈值判定 | 五项全 PASS，`benchmark.py` 退出码 0 |

复现：`bash run_acceptance.sh`（确定性种子；数值随机器负载有小幅波动，
阈值余量充足）。结构化数据见 `results/benchmark_report.json`。

## 6. 退化与边界语义约定

- 空结果：`count=0, max_severity=0, min_id=0`（裂纹编号均为正）。
- 零半径：仅与查询中心**坐标完全相等**的活性点命中（含多重重叠）。
- 重叠坐标：每个点各计一次；最高严重度并列时取**最小裂纹编号**。
- 屏蔽点：写入轮次之后的版本不可见；更早版本快照仍可重放（首掩获胜）。
- 逆序/交错输入：输出第 i 行始终对应入参逻辑第 i 行；benchmark 的逆序布局
  另做了 `输出行 ↔ 基线逆序序列` 的全量核对。
- 半径为负、轮次跳跃、重复/未知编号、严重度越界：原生 ABI 返回负状态码，
  Python 绑定抛 `EngineError`，并有测试覆盖。

## 7. 依赖

- 编译：g++ ≥ 9 或 clang++（支持 C++17 与 `__uint128_t`；x86_64/aarch64 均可）。
- 运行：Python ≥ 3.10（仅标准库 `ctypes/array/sqlite3/unittest/resource/...`），
  无需 pip 安装任何包。
