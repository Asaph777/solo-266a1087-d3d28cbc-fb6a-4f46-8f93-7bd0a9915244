# 陶瓷样品分级服务

陶瓷样品入质检数仓前，按**厚度**（非负整数，微米）与**抗折强度**（非负整数，千帕）定级。
FastAPI 提供分级 API，SQLite 存储版本化分级表，支持 Docker Compose 一键启动。

除单样品分级与换版核对外，服务还支持**批次对账**：同一批样品只剩两种口径
（两版分级表）的等级件数汇总时，核对两份汇总能否同时入月报，并给出满足两边的
等级流向与见证读数。

## 业务规则

- 分级表按版本管理，**首版直接登记**（`POST /tables`），之后只能走换版流程。
- 每版**最多 40 条**规则；每条规则 = 厚度闭区间 + 强度闭区间 + 一个等级。
- 判级时**取首条命中**规则的等级；没有命中记为**未分级**（`grade: null`）。
- 分级查询返回**所用版号**和等级。

## 换版协议

`POST /tables/swap` 需提交：

| 字段 | 含义 |
| --- | --- |
| `seen_version` | 客户端所见的现行版号 |
| `rules` | 新分级表（≤40 条） |
| `allowed_thickness` | 允许改判的厚度闭区间 |
| `allowed_strength` | 允许改判的强度闭区间 |

**核对规则**：若存在一组读数，其厚度或强度超出各自许可区间，且新旧两版判级不同，
则退回新表（HTTP 422），并返回这组读数及新旧等级。也就是说，只有
`allowed_thickness × allowed_strength` 这个矩形之内才允许改判。

**符号化核对，不逐点枚举**：读数定义域是非负整数平面、上无界，核对必须覆盖
尚未收到的读数。实现（`app/verify.py`）把两版所有规则区间端点与许可区间端点
投影到两个坐标轴上作为切分点，将平面划成有限个"基本区间格子"。每个格子与任一
规则矩形只有"整体覆盖 / 整体不相交"两种关系，格内两版判级各自恒定，逐格比较
即等价于全定义域逐点核对。格子数量只取决于端点个数（每轴 ≤ 2×81 个切分点），
与区间宽度无关——许可区间再宽也不会退化成枚举。

**并发与失败语义**：

- 换版在单个 `BEGIN IMMEDIATE` 事务内完成"校验版号 → 核对 → 发布"，
  **核对期间分级查询仍按现行（已提交）表供数**；
- **发布时所见版号仍有效才能换表**（乐观并发控制，失效返回 409）；
- 核对不通过或任何失败都会回滚，**继续沿用已生效的表**。

## 批次对账（两份等级件数汇总能否同时入月报）

同一批陶瓷样品分别按两版已发布分级表（各自**首条命中**）判级，只留下两份
"等级 → 件数"汇总。质检员先按批号登记/更正**原汇总**，再凭所见的**原汇总
修订号**提交**待核汇总**。服务判断是否存在一份等级流向同时满足两份汇总：

- 每个原等级流出件数合计 = 原汇总该等级件数；
- 每个新等级流入件数合计 = 待核汇总该等级件数；
- 只有两版确实可能出现的等级对之间才允许有流量。

### 汇总怎么填

两份汇总都要给：

| 字段 | 含义 |
| --- | --- |
| `table_version` | 该份汇总依据的**已发布**分级表版号（不存在返回 `no_such_version`） |
| `counts` | 各级件数列表 `[{"grade": "优", "count": 10}, ...]` |

- 件数必须是**非负整数**；
- **未分级也算一个等级**，用 `"grade": null` 表示（也接受空字符串 `""`）；
- **未填的等级按零计**，件数填 `0` 与不填等价；同一等级不要重复列两条；
- `counts` 也兼容 `{"优": 10, "良": 7, "未分级": 3}` 的字典写法。

原汇总首次登记得到修订号 `revision = 1`，之后每次更正修订号加 1。

### 核对怎么算（不逐样品、不逐点）

实现在 `app/reconcile.py` 与 `app/verify.py:grade_pairs`：

1. **兼容等级对（符号化，不逐点枚举读数）**：把两版所有规则区间端点投影到
   厚度、强度两轴形成基本格子，格内两版判级各自恒定；逐格收集实际出现的
   `(原等级, 新等级)`，并为每对保留一个格子下界点作为**见证读数**。复杂度只
   取决于端点数（每版 ≤40 条规则），与区间宽度无关。
2. **配平（聚合流，不逐样品展开）**：在"原等级 → 新等级"二分图上建最大流
   （Dinic），源边容量为原汇总件数、汇边容量为待核汇总件数、兼容边容量为总件数。
   节点数只取决于等级数，边容量就是整批件数，**不会按件数逐件增广**，
   `10^15` 件同样瞬时完成。

### 成功：返回等级流向

配平时返回 `balanced: true` 与 `flow`，逐项给出：

| 字段 | 含义 |
| --- | --- |
| `old_grade` / `new_grade` | 原等级、新等级（`null` = 未分级；另附 `from_grade`/`to_grade` 别名） |
| `count` | 该流向的件数 |
| `reading` | 一组见证读数 `{thickness, strength}`，在两版下确实分别判为这两个等级 |

所有 `count` 之和等于两份汇总总数，行/列合计分别等于两份汇总。

### 失败：两种不配平报告

- **总数不同**：`422 totals_mismatch`，附 `original_total` 与 `pending_total`
  （两边总数）。
- **总数相同但配不平**：`422 unbalanced`，给出一组 Hall 违背见证——
  `original_grades`（一组原等级 S）、`original_total`（S 的件数合计）、
  `reachable_grades`（S 在兼容图上**能流向的全部新等级** N(S)，含未填的零件等级）、
  `reachable_total`（N(S) 的件数合计），且恒有
  `original_total > reachable_total`。该集合取最大流残量网络中从源可达的
  原等级节点，是标准的最小割/Hall 见证。

### 并发与失败保留语义

- 提交待核汇总时必须带 `seen_original_revision`（所见原汇总修订号）；
- 服务先读原汇总快照，**在数据库事务之外做核对**，因此**核对期间原汇总仍可
  正常更正**，不会被长核对阻塞；
- 配平后在单个 `BEGIN IMMEDIATE` 事务内**复查修订号**：仍与所见一致，才把
  **待核汇总与流向一并写入**（整行替换该批号上次结果）；核对期间被更正则
  返回 `409 revision_conflict`（附 `current_revision`），不写入；
- **核对失败或写入冲突都保留该批号上一次成功结果**；
- `GET /batches/{batch_id}/reconciliation` 查回上次成功结果，含
  `original_revision`（该结果所凭的原修订号）与
  `current_original_revision`（当前原修订号）；两者不同时
  `stale = true`（同时给 `needs_review`/`review_required`），表示**待复核**。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/tables` | 登记首版分级表（仅一次，重复返回 409） |
| `GET` | `/tables/current` | 查看现行分级表（含版号） |
| `GET` | `/tables/{version}` | 查看历史版本 |
| `POST` | `/tables/swap` | 换版（核对通过且版号有效才发布） |
| `GET` | `/grade?thickness=&strength=` | 分级查询，返回所用版号和等级 |
| `PUT` | `/batches/{batch_id}/original` | 按批号登记/更正原汇总（修订号 1 起递增） |
| `GET` | `/batches/{batch_id}/original` | 查回当前原汇总与修订号 |
| `POST` | `/batches/{batch_id}/reconciliation` | 凭所见修订号提交待核汇总，配平且修订未变才保存 |
| `GET` | `/batches/{batch_id}/reconciliation` | 查回上次成功结果；修订号不一致标 `stale` 待复核 |
| `GET` | `/batches/{batch_id}` | 批号总览：当前原汇总 + 上次对账结果 |

> 为兼容不同调用习惯，上述批次路径同时注册了 `/batches/...`、`/batch/...`
> 与 `/api/batches/...` 前缀，以及 `/reconcile`、`/result` 等路径别名；
> 字段也兼容常见近义命名。主契约以上表为准。

交互式文档：服务启动后访问 `/docs`。

### 示例

```bash
# 登记首版
curl -X POST localhost:8000/tables -H 'Content-Type: application/json' -d '{
  "rules": [
    {"thickness": {"min": 0, "max": 100}, "strength": {"min": 0, "max": 5000}, "grade": "优"},
    {"thickness": {"min": 101, "max": 200}, "strength": {"min": 0, "max": 5000}, "grade": "良"}
  ]
}'
# → {"version": 1}

# 分级查询
curl 'localhost:8000/grade?thickness=80&strength=1200'
# → {"version":1,"thickness":80,"strength":1200,"grade":"优","graded":true}

# 换版：只允许厚度 0–100、强度 0–5000 内改判
curl -X POST localhost:8000/tables/swap -H 'Content-Type: application/json' -d '{
  "seen_version": 1,
  "rules": [
    {"thickness": {"min": 0, "max": 100}, "strength": {"min": 0, "max": 5000}, "grade": "特优"},
    {"thickness": {"min": 101, "max": 200}, "strength": {"min": 0, "max": 5000}, "grade": "良"}
  ],
  "allowed_thickness": {"min": 0, "max": 100},
  "allowed_strength": {"min": 0, "max": 5000}
}'
# → {"version": 2}
```

批次对账示例（两版：v1 为 优/良，v2 把"优"拆成 特优/合格）：

```bash
# 1) 登记/更正原汇总（同一 upsert，始终 200；revision 首次为 1，每次更正 +1）
curl -X PUT localhost:8000/batches/B2024-1/original \
  -H 'Content-Type: application/json' -d '{
    "table_version": 1,
    "counts": [
      {"grade": "优", "count": 10},
      {"grade": "良", "count": 7},
      {"grade": null, "count": 3}
    ]
  }'
# → {"revision": 1}
# 更正后再次 PUT → {"revision": 2}；GET /batches/B2024-1/original 可取回完整汇总

# 2) 凭所见修订号提交待核汇总
curl -X POST localhost:8000/batches/B2024-1/reconciliation \
  -H 'Content-Type: application/json' -d '{
    "seen_original_revision": 1,
    "table_version": 2,
    "counts": [
      {"grade": "特优", "count": 6},
      {"grade": "合格", "count": 4},
      {"grade": "良", "count": 7},
      {"grade": null, "count": 3}
    ]
  }'
# → {"balanced":true,"original_revision":1,"stale":false,
#    "flow":[
#      {"old_grade":null,"new_grade":null,"count":3,
#       "reading":{"thickness":0,"strength":5001}},
#      {"old_grade":"优","new_grade":"特优","count":6,
#       "reading":{"thickness":0,"strength":0}},
#      {"old_grade":"优","new_grade":"合格","count":4,
#       "reading":{"thickness":51,"strength":0}},
#      {"old_grade":"良","new_grade":"良","count":7,
#       "reading":{"thickness":101,"strength":0}}
#    ], ...}

# 3) 日后查回：原汇总被更正过 -> stale=true（待复核）
curl localhost:8000/batches/B2024-1/reconciliation
# → {"original_revision":1,"current_original_revision":2,"stale":true,
#    "needs_review":true,"flow":[...], ...}
```

配不平的两种 422：

```json
{"detail": {"error": "totals_mismatch",
            "original_total": 20, "pending_total": 19}}
```

```json
{"detail": {"error": "unbalanced",
            "original_grades": ["优"], "original_total": 11,
            "reachable_grades": ["特优", "合格"], "reachable_total": 8}}
```

### 错误响应

错误体为 `{"detail": {...}}`，`detail.error` 取值：

| `error` | 状态码 | 含义 |
| --- | --- | --- |
| `no_table` | 404 | 尚未登记分级表 |
| `already_registered` | 409 | 首版已登记 |
| `version_conflict` | 409 | 所见版号已失效，附 `current_version` |
| `verification_failed` | 422 | 许可区间外存在改判，附 `reading`、`old_grade`、`new_grade`（`null` 表示未分级） |
| `no_original` | 404 | 该批号尚未登记原汇总 |
| `no_reconciliation` | 404 | 该批号尚无核对成功并保存的结果 |
| `revision_conflict` | 409 | 所见原汇总修订号已失效（含核对期间被更正），附 `current_revision` |
| `totals_mismatch` | 422 | 两份汇总总件数不同，附 `original_total`、`pending_total` |
| `unbalanced` | 422 | 总数相同但配不平，附 Hall 见证 `original_grades/original_total/reachable_grades/reachable_total` |

汇总引用的分级表版号不存在时复用 `no_such_version`（404）。

请求体/参数不合法（负数、区间倒置、超过 40 条等）返回 FastAPI 默认的 422 校验错误。

## 启动

### Docker Compose（推荐）

```bash
docker compose up --build
```

服务监听 `8000` 端口，SQLite 数据落在命名卷 `grading-data`（容器内 `/data/grading.db`）。

### 本地运行

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

数据库路径由环境变量 `GRADING_DB_PATH` 指定，默认 `./grading.db`。

## 测试

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -q
```

测试覆盖：符号化核对算法（含与逐点暴力枚举对照的随机模糊测试、10^15 量级
坐标的无枚举核对）、首版登记、分级查询（首条命中 / 未分级 / 版号返回）、
换版全流程（成功、版号冲突、核对失败回滚、宽许可区间）；批次对账的流向
合法性（行列合计、见证读数重新判级）、总数不符、Hall 见证、未分级、
大件数不展开、修订号冲突、失败保留上次结果、待复核标记、核对期间并发更正
不被阻塞，以及对账算法与"逐点枚举 + 子集 Hall 判定"对照的随机模糊测试。

## 项目结构

```
app/
  main.py            # FastAPI 入口与路由（含批次对账端点）
  models.py          # 请求/响应模型（Pydantic 校验与字段兼容）
  db.py              # SQLite 持久化、换版事务、批次汇总与对账结果 CAS
  verify.py          # 换版符号化核对 + 两版等级对/见证读数（平面划分）
  reconcile.py       # 批次对账：Dinic 最大流配平 + Hall 见证（聚合，不展开）
  reconciliation.py  # reconcile 的常见命名别名再导出
tests/
  test_verify.py     # 核对算法单测 + 暴力枚举对照
  test_reconcile.py  # 对账算法单测 + 逐点/子集 Hall 随机对照
  test_api.py        # 分级/换版 API 端到端测试
  test_batch_api.py  # 批次对账 API 端到端与并发测试
Dockerfile
docker-compose.yml
```
