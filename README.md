# 项链复串工单（Necklace Re-threading Work Orders）

项链断线后，修理师要把仍串在残线上的珠段按原串接回。本服务用 **FastAPI + SQLite**
管理复串工单：录入从扣头起的原串珠色（最多 80 颗）和最多 8 个珠段（编号 + 从记号端
起的珠色），自动枚举所有“整段吻合、互不重叠”的可行摆法，**只推荐在所有可行摆法中
位置和朝向都一致的珠段**，并支持按推荐登记接回、更正/移除未接珠段；更正导致无解时
自动退回，保留原工单和建议；已接珠段按原位置和朝向固定保留。珠料侧支持录入批次
（批号/珠色/实存颗数）并**按缺珠预留补珠**：同单同色只占一批、多单可共用、合计不超
实存，缺料整单不留；已有预留时更正/移除会同步调整，缺料则退回本次变更。

## 一、领域规则

| 概念 | 约定 |
| --- | --- |
| 原串 | 从扣头起录珠色，位置编号 `0..N-1`，最多 80 颗 |
| 珠段 | 从**记号端**起录珠色，每工单最多 8 个，编号唯一 |
| 调头 | 珠段可整体翻转：`forward`（记号端在左）/ `reversed`（记号端在右） |
| 整段吻合 | 珠段作为连续子串与原串完全同色（调头时按逆序比较） |
| 互不重叠 | 各珠段占用的原串位置不相交；已接珠段视为固定障碍位 |
| 推荐 | 仅当某珠段在**全部**可行摆法中的起始位置与朝向完全一致 |
| 登记 | 只能登记当前推荐珠段；登记后状态变为 `connected` 并固定 |
| 更正 | 仅未接珠段可更正珠色；更正后无可行摆法则**自动退回**，原工单与分析建议保留 |
| 移除 | 仅未接珠段可移除；已接珠段不可更正、不可移除 |
| 珠料批次 | 录入批号（全局唯一）、珠色（单一颜色）、实存颗数；按批号追踪占用 |
| 缺珠 | 仅当全部珠段都能摆下时计算：原串各色颗数 − 已接/待接珠段各色颗数 |
| 预留 | 每色须由**单一批次**满足；同单同色只占一批；多单可共用一批，合计 ≤ 实存 |
| 首次缺料 | 任一颜色凑不齐一批即报缺，**整单不留任何珠料** |
| 重复预留 | 返回当前已有预留，不重新分配；撤销预留释放全部占用 |
| 变更调整 | 已有预留时更正/移除会同步调整预留；调整后缺料则退回本次变更，保留原珠段与预留 |

> 回文段（正序等于逆序，如 `["R","R"]`、单珠）调头后珠序完全相同，记号端朝向在
> 物理上不可区分，因此同一起始位置的两种朝向去重为一个放置，避免把“同一物理摆法”
> 误判为朝向不一致。

## 二、实现说明

```
app/
├── solver.py     # 核心求解：子串匹配、回溯枚举、推荐判定、摆不下诊断
├── db.py         # SQLite 连接、建表、行映射（work_orders/segments/analyses/corrections/
│                 #   bead_batches/reservations/reservation_lines/reservation_events）
├── schemas.py    # Pydantic 入参校验（80 颗 / 8 段 / 编号唯一 / 非空 / 批次实存非负）
├── services.py   # 业务编排：分析、登记、更正/移除、无解回退、缺珠计算、预留分配/调整
└── main.py       # FastAPI 路由（lifespan 建表）、统一业务错误处理
tests/            # 38 个 pytest 用例（原 23 个 + 珠料预留 15 个，含 60 组随机暴力等价校验）
scripts/e2e_demo.py  # 对运行中服务的 65 项 HTTP 端到端检查
Dockerfile, docker-compose.yml
```

### 求解算法（`app/solver.py`）

1. **候选生成**：对每个珠段在原串上做精确子串匹配，正向匹配 `colors`，调头匹配
   `reversed(colors)`，剔除与已接障碍位重叠的放置，用位掩码记录占用位置。
2. **完整摆法枚举**：回溯 + MRV（候选最少的段优先）+ 位掩码冲突判定，枚举让全部
   待接珠段同时放下的组合；上限 `MAX_ARRANGEMENTS = 10_000` 种、节点预算
   `SAT_NODE_BUDGET = 200_000`，防止组合爆炸。
3. **推荐判定**：一次枚举后按候选聚合——某段在所有摆法中只出现同一种
   `(start, orientation)` 才推荐；出现两种及以上放置则 `ambiguous`。枚举被截断/预算
   耗尽时按**保守策略**一律不推荐（未枚举的摆法可能产生别的放置）。
4. **摆不下诊断**：区分 `no_match`（零候选：珠色对不上/超长/只落在已接位）、
   `pair_conflict`（成对互斥）、`unsat`（有候选但无全局摆法）、
   `search_budget_exhausted`（预算耗尽）四类原因码并给出中文说明。

### 数据模型（SQLite）

- `work_orders`：原串珠色、工单状态（`open`/`completed`）。
- `segments`：编号、珠色、状态（`pending`/`connected`/`removed`），已接段固化
  `connected_start/end/orientation`；`(work_order_id, label)` 唯一。
- `analyses`：每次分析的完整 JSON 快照（摆法、推荐、原因码、当前预留），回退时的“建议”也留痕。
- `corrections`：`correct`/`remove`/`rollback` 审计，含新旧珠色与说明。
- `bead_batches`：批号（全局唯一）、珠色、实存颗数。
- `reservations`：工单的预留单（`active`/`released`），部分唯一索引保证同单至多一笔有效预留。
- `reservation_lines`：每色一行，绑定单一批次、数量 > 0，`(reservation_id, color)` 唯一。
- `reservation_events`：`reserve`/`release`/`adjust`/`adjust_rollback` 事件留痕（含调整前后明细）。

更正回退在同一连接内先试写、再分析；无解即恢复旧珠色并补记 `rollback`，依赖事务
回滚保证不残留中间态。预留分配（含缺珠计算、批次选择、余额校验与写入）由进程内
`MATERIAL_LOCK` 包住整个请求事务，单实例下避免两单并发透支同一批珠料。

### 缺珠计算与预留分配（`app/services.py`）

1. **缺珠**：`Counter(原串)` − `Counter(已接段 + 待接段)`，只保留 `missing > 0` 的颜色，
   按原串首次出现顺序输出。已接珠段仍按原串位置占用，因此也计入“已有”。
2. **前置校验**：先做一次分析，全部珠段摆不下（`solvable=false`）则 HTTP 409 拒绝预留。
3. **单批约束**：逐色在库存中选择**单个**批次，要求该批 `实存 − 其他有效预留占用` ≥
   缺口；同色优先复用本单原批次，否则按批次 id 先到先得。任一色找不到可满足的批次
   即整单 409（`shortage` 明细含需求、最大单批剩余与各批余额），不写入任何预留行。
4. **调整**：已有有效预留时，修正/移除先试写珠段；若仍有解则按新缺珠重算预留（优先
   保留原批次），无变化则不记事件；若缺料则恢复珠段、预留行不变，记 `adjust_rollback`。

## 三、启动方式

### Docker Compose（交付要求方式）

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 交互演示
```

SQLite 数据文件位于容器内 `/data/necklace.db`，由命名卷 `necklace-data` 持久化。
带 healthcheck；改代码后 `docker compose up --build` 重建即可。

### 本地直接运行（无 Docker 时）

```bash
python3 -m venv --without-pip .venv        # 若系统自带 pip 可省略引导步骤
.venv/bin/python get-pip.py                # 引导 pip（按环境可选）
.venv/bin/pip install -r requirements.txt
NECKLACE_DB=/tmp/necklace.db .venv/bin/uvicorn app.main:app --reload
# http://localhost:8000/docs
```

## 四、接口一览（/docs 可直接试）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/work-orders` | 录原串与珠段，创建工单并返回首次分析 |
| GET | `/api/work-orders` | 工单列表 |
| GET | `/api/work-orders/{id}` | 工单详情 + 珠段 + 最近一次分析 |
| GET | `/api/work-orders/{id}/analysis` | 重新计算并持久化分析 |
| POST | `/api/work-orders/{id}/register` | 按当前推荐登记接回（可指定推荐子集） |
| POST | `/api/work-orders/{id}/segments/{label}/correct` | 更正珠色（无解自动退回）或 `remove=true` 移除 |
| DELETE | `/api/work-orders/{id}/segments/{label}` | 移除未接珠段 |
| GET | `/api/work-orders/{id}/corrections` | 更正/移除/回退审计 |
| POST | `/api/batches` | 录入珠料批次：批号（唯一）、珠色、实存颗数 |
| GET | `/api/batches` | 批次列表（含已预留/剩余颗数） |
| POST | `/api/work-orders/{id}/reservation` | 预留补珠（201 新建 / 200 已有）；缺料 409 整单不留 |
| GET | `/api/work-orders/{id}/reservation` | 缺珠明细、当前预留、预留事件 |
| DELETE | `/api/work-orders/{id}/reservation` | 撤销预留并释放珠料 |

### 典型请求

```bash
curl -X POST http://localhost:8000/api/work-orders \
  -H 'Content-Type: application/json' \
  -d '{
    "base_colors": ["R","G","B","R","R","Y"],
    "segments": [
      {"label": "S1", "colors": ["G","B"]},
      {"label": "S2", "colors": ["R"]},
      {"label": "S3", "colors": ["R"]}
    ]
  }'
```

返回中：`segments[].status` 为 `recommended/ambiguous/unplaceable`，
`arrangements` 是全部可行摆法（每种摆法含每段的 `start/end/orientation/positions`），
`reason_codes` 与 `summary` 说明摆不下的原因；`reservation` 为当前有效预留或 `null`。

### 珠料与预留示例

```bash
# 1) 录入两个批次（批号全局唯一，同色可分多批）
curl -X POST http://localhost:8000/api/batches -H 'Content-Type: application/json' \
  -d '{"batch_no":"G-20261204","color":"G","stock":3}'
curl -X POST http://localhost:8000/api/batches -H 'Content-Type: application/json' \
  -d '{"batch_no":"Y-20261204","color":"Y","stock":5}'

# 2) 为工单预留（原串 ["R","G","B","R","G","Y"]，三段合计 G1 B1 R2 => 缺 G1、Y1）
curl -X POST http://localhost:8000/api/work-orders/1/reservation
# 201 {"reused":false,"deficits":[...],"reservation":{"lines":[
#   {"color":"G","batch_no":"G-20261204","quantity":1},
#   {"color":"Y","batch_no":"Y-20261204","quantity":1}]}...}
# 再次调用返回 200 且 reused=true（不重新分配）
curl -X DELETE http://localhost:8000/api/work-orders/1/reservation   # 撤销并释放
```

预留响应中 `deficits` 为各色 `base_count/used_count/missing`；缺料时 409 响应体带
`shortage`（逐色需求、最大单批剩余、各批余额）。GET 预留接口额外返回
`events`（`reserve`/`release`/`adjust`/`adjust_rollback` 留痕）。

## 五、实测结果

### 自动化测试

- `pytest`：**38 passed**（求解器 13 + API 10 + 珠料预留 15），其中
  `test_brute_force_equivalence` 用 60 组随机小例与独立暴力枚举（逐位置 × 两朝向
  笛卡尔积过滤）逐段比对推荐结论，全部一致。
- `scripts/e2e_demo.py` 对真实 uvicorn 进程的 **65 项 HTTP 检查全部 PASS**，覆盖：
  多解不推荐、强制段推荐、登记、拒绝登记非推荐、已接段保护、无解更正自动退回、
  有效更正、移除、工单完成、审计留痕、零候选/成对冲突诊断、调头、422/404 校验；
  以及批次录入/重复批号/负实存、缺珠预留、两单争料共用同批、超实存报缺且整单不留、
  撤销释放后可再预留、重复预留幂等、已有预留时更正缺料退回、有效更正后预留调整、
  摆不下拒绝预留、无缺珠空预留。

### 关键场景实测摘要

| 场景 | 结果 |
| --- | --- |
| 6 种摆法（S1 强制，S2/S3 可互换） | 仅 S1 推荐 `start=1, forward`；S2/S3 `ambiguous` |
| 登记非推荐珠段 | HTTP 409 拒绝 |
| 已接珠段更正/移除 | HTTP 409 拒绝，位置朝向原样保留 |
| 更正为原串不存在的颜色 | 自动回退，响应含 `rollback`，审计记 `rollback`，工单仍可解 |
| 调头珠段 `["B","G"]` 配原串 `["G","B"]` | 推荐 `start=1, reversed` |
| 两个等长同色段抢同一位置 | `pair_conflict` 原因码 + “摆不下”说明 |
| 81 颗原串 / 9 个珠段 / 重复编号 / 空珠色 | 均 HTTP 422 |
| 两单 A(G1)、B(G2) 共用 G 批（实存 3） | A、B 各取 1/2 颗，批次 `reserved=3, remaining=0` |
| 第三单再争 G1 | HTTP 409，`largest_single_batch_available=0`，无任何预留行 |
| 撤销 A 预留 | G 批释放 1 颗（`reserved=2, remaining=1`），第三单随后可预留 |
| 同一工单重复预留 | HTTP 200、`reused=true`、返回同一 `reservation.id` |
| 已有预留时更正为需更多同色珠 | 缺料 → 退回珠色与预留，`rollback.shortage` 注明原因 |
| 已有预留时移除段导致新增缺珠且无货 | 退回移除，珠段保持 `pending`，预留不变 |

### 性能（80 颗原串、8 珠段上限内）

- 随机混合珠段常规工单：约 **1–2 ms**。
- 最坏构造（80 同色位置 + 8 个同色单珠，理论摆法 C(80,8) 量级）：枚举到 1 万种上限
  后截断，约 **160–220 ms**；截断后保守地不给出任何推荐，响应带 `arrangements_truncated=true`。

## 六、余项与边界

1. 本环境无 Docker 守护进程，Compose 文件与 Dockerfile 仅做了静态校验（YAML 解析、
   指令完整性），未实际构建镜像；在装有 Docker 的机器上 `docker compose up --build` 即可。
2. 颜色为不超过 16 字符的非空字符串（兼容中文色名），未内置固定色板，按字符串精确比较。
3. 摆法枚举设了 1 万条/20 万节点的保护上限；触顶时服务可用但保守不推荐，并在
   `summary`/原因码中注明，不会静默给出可能错误的推荐。
4. 未做用户鉴权与多租户隔离，定位为单实例修理工单工具；SQLite 写入按请求短事务串行，
   满足工单级并发。多实例部署时进程内锁失效，需改用数据库行锁/乐观校验防止并发争料。
5. 预留仅为“账面占用”，不处理领料出库、退料入库、批次实存变更（实存按录入值固定；
   如后续需要盘点，可加批次编辑接口并同步校验不超过有效预留合计）。
6. 缺珠计算以原串颗数为准，假设复制原串时珠段未丢失珠子；若珠段本身有缺珠或残线
   另有未编号散珠，当前模型无法表达。
7. 同色多批时按批次 id 先到先得（已有预留优先保留原批次），未做跨工单的最优批次
   装箱；同色缺口必须由单一批次满足，不能跨批拼凑。
