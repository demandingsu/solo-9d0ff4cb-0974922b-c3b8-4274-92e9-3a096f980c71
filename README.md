# 项链复串工单（Necklace Re-threading Work Orders）

项链断线后，修理师要把仍串在残线上的珠段按原串接回。本服务用 **FastAPI + SQLite**
管理复串工单：录入从扣头起的原串珠色（最多 80 颗）和最多 8 个珠段（编号 + 从记号端
起的珠色），自动枚举所有“整段吻合、互不重叠”的可行摆法，**只推荐在所有可行摆法中
位置和朝向都一致的珠段**，并支持按推荐登记接回、更正/移除未接珠段；更正导致无解时
自动退回，保留原工单和建议；已接珠段按原位置和朝向固定保留。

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

> 回文段（正序等于逆序，如 `["R","R"]`、单珠）调头后珠序完全相同，记号端朝向在
> 物理上不可区分，因此同一起始位置的两种朝向去重为一个放置，避免把“同一物理摆法”
> 误判为朝向不一致。

## 二、实现说明

```
app/
├── solver.py     # 核心求解：子串匹配、回溯枚举、推荐判定、摆不下诊断
├── db.py         # SQLite 连接、建表、行映射（work_orders/segments/analyses/corrections）
├── schemas.py    # Pydantic 入参校验（80 颗 / 8 段 / 编号唯一 / 非空）
├── services.py   # 业务编排：分析、登记、更正/移除、无解回退、审计
└── main.py       # FastAPI 路由（lifespan 建表）、统一业务错误处理
tests/            # 23 个 pytest 用例（含 60 组随机暴力等价校验）
scripts/e2e_demo.py  # 对运行中服务的 28 项 HTTP 端到端检查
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
- `analyses`：每次分析的完整 JSON 快照（摆法、推荐、原因码），回退时的“建议”也留痕。
- `corrections`：`correct`/`remove`/`rollback` 审计，含新旧珠色与说明。

更正回退在同一连接内先试写、再分析；无解即恢复旧珠色并补记 `rollback`，依赖事务
回滚保证不残留中间态。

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
`reason_codes` 与 `summary` 说明摆不下的原因。

## 五、实测结果

### 自动化测试

- `pytest`：**23 passed**（求解器 13 个 + API 10 个），其中 `test_brute_force_equivalence`
  用 60 组随机小例与独立暴力枚举（逐位置 × 两朝向笛卡尔积过滤）逐段比对推荐结论，全部一致。
- `scripts/e2e_demo.py` 对真实 uvicorn 进程的 **28 项 HTTP 检查全部 PASS**，覆盖：
  多解不推荐、强制段推荐、登记、拒绝登记非推荐、已接段保护、无解更正自动退回、
  有效更正、移除、工单完成、审计留痕、零候选/成对冲突诊断、调头、422/404 校验。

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
   满足工单级并发。
