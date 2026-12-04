# 能耗仓电表字段停收切换 API（FastAPI + SQLite + Docker Compose）

能耗仓准备停收部分电表字段，但车间日结的**口径不能变、出数不能晚**。本服务把
“字段 / 日结指标各包含哪些回路”登记为精确的线性关系，对每一组停收申请做两件事：

1. **口径等价性**：用仍在供的字段，在有理数域上求替代公式，保证对**任意**回路当天净电量，
   公式结果与指标原口径（所含回路净电量之和）严格相等；系数以精确分数返回。
2. **时效最优性**：在所有等价公式中，选择“所用字段最迟入仓时刻最早”的一组，
   得到该指标**最早能开算的 UTC 时刻**；它不晚于指标截止时刻才允许切换生效。

只有组内**所有**日结都满足“存在精确公式且最早开算 ≤ 截止”时，停收才原子生效并发布
新版本供数清单；否则返回受阻指标清单与原因，原清单、原公式、版本号一律不动。
已停收字段永久退出后续核定候选集。下游按版本号查询同一份供数清单与各指标替代公式。

---

## 1. 数学模型与判定算法

### 1.1 回路 → 字段 / 指标的 incidence 向量

设回路全集有序为 \(L_1,\dots,L_n\)，某业务日各回路净电量为 \(x=(x_1,\dots,x_n)\)
（净电量可为负，代表反送）。

- 字段 \(j\) 登记的回路集合为 \(A_j\)，其当日值就是
  \[
  F_j(x)=\sum_{l\in A_j}x_l = v_j^{\top}x,\qquad v_j\in\{0,1\}^n
  \]
  其中 \(v_j\) 是 0/1 关联向量。
- 日结指标 \(m\) 的原口径集合为 \(B_m\)：
  \[
  M_m(x)=\sum_{l\in B_m}x_l = u_m^{\top}x,\qquad u_m\in\{0,1\}^n.
  \]

### 1.2 替代公式 = 向量空间中的精确表示

停收一组字段后，候选字段集合为 \(U\)（当前 `active` 且不在本次停收名单中；
历史已停收字段状态为 `stopped`，天然不在 \(U\)）。替代公式系数 \(c_j\in\mathbb Q\) 满足

\[
u_m = \sum_{j\in U} c_j\,v_j.
\]

因为等式是向量等式，所以对**任意** \(x\) 都有
\(\sum_j c_j F_j(x)=M_m(x)\)——这正是“对任意回路净电量都与原口径相等”。
求解用 `fractions.Fraction` + 高斯-若尔当消元，**全程无浮点**；
JSON 中系数返回精确字符串（`"1"`、`"-1/2"`）及 `coefficient_num/coefficient_den`，
另附 `coefficient_decimal` 仅为展示。

### 1.3 保证最早开算的选组（minimax）

字段 \(j\) 的“次日最迟入仓时刻”是 UTC 时分秒 \(a_j\)（存为秒数）；
公式 \(\Phi\) 能开算的时刻是其非零系数项所用字段的最大入仓时刻：

\[
T(\Phi)=\max_{j:c_j\ne 0} a_j.
\]

算法把候选字段按 \((a_j,\text{编号})\) 排序、相同入仓时刻归为一组，
从早到晚逐组扩大前缀 \(P_k\)，取**第一个**满足 \(u_m\in\operatorname{span}_{\mathbb Q}(P_k)\)
的时间组。该时刻就是所有精确表示中最小的 \(T\)：更早的前缀张成不了目标向量，
任何表示都必须用到该时间组中至少一个字段。随后在该前缀上求一个确定性的
RREF 特解（自由变量取 0），得到字段编号与精确系数。

### 1.4 两类受阻原因

| `blocked_reason` | 含义 |
|---|---|
| `no_exact_formula` | 剩余在供字段的有理线性空间无法还原指标原口径（口径无法保持） |
| `deadline_exceeded` | 存在精确公式，但最早开算时刻晚于指标 UTC 截止时刻（会晚出数）；响应仍带回最优公式与两个时刻 |

切换总判定 `effective = 所有指标均无受阻`。时钟比较直接用秒数
（字段入仓与指标截止都在业务日的“次日”，日期偏移相同）；
传入 `biz_date=YYYY-MM-DD` 时再渲染成绝对 RFC3339 UTC 时刻，例如业务日
`2026-12-03`、时钟 `03:20:00` → `2026-12-04T03:20:00Z`。

---

## 2. 数据模型（SQLite）

| 表 | 作用 |
|---|---|
| `loops` | 回路编号、名称、排序 |
| `fields` | 电表字段编号、名称、`arrival_seconds`（次日最迟入仓 UTC 时钟）、`status=active/stopped`、停收时间与申请 id |
| `field_loops` | 字段 ↔ 回路包含关系（多对多，带位置） |
| `metrics` | 日结指标编号、名称、`deadline_seconds`（截止 UTC 时钟） |
| `metric_loops` | 指标 ↔ 回路原口径包含关系 |
| `switch_requests` | 每次提交的停收组、备注、`applied/blocked`、前后版本号、完整核定结果 JSON（审计） |
| `supply_versions` | 不可变供数清单快照：v1 为初始全量清单；每次生效切换 +1，快照内含当时字段清单与每个指标的最优公式 |
| `verify_version_index` | 历史单项复算加速目录：每个已备齐版本一行，存该版冻结的指标编号清单；版里有没有某指标不必读整份快照 |
| `verify_metric_material` | 每个 `(版本, 指标)` 一行：同版**原口径**回路清单 + 精确公式 JSON（无公式时为 `NULL`），持久化、重启不丢 |
| `verify_field_loop` | 规范化的 `(版本, 字段)` → 回路清单；同版多个指标引用同一字段只存一行，额外回路清单不随引用次数增长 |

语义保证：

- **被拒切换**：只写一条 `blocked` 申请记录；不改字段状态、不建新版本，下游读到的仍是当前版本。
- **生效切换**：单事务内写 `applied` 申请 → 字段置 `stopped` → 计算并写入新版本快照 → 回写版本号。
- **下游“同一版”**：`GET /api/v1/supply-list` 永远返回最新版本快照；
  `GET /api/v1/supply-list/versions/{v}` 可钉住任意历史版本（v1 即原始清单与公式）。
- **历史单项复算资料**：版本发布、服务启动（lifespan）、`python -m app.seed` 以及 verify 未命中时，
  都会把所选版本/指标的原口径、公式与公式用到的字段回路写入上述三张资料表；
  `POST /api/v1/verify/formula` 带 `version + metric_code` 时优先走资料快路径
  （3 条窄 SQL，不读 `snapshot_json`、不读现行目录）。资料缺失或写入失败自动回退原快照复算并
  顺带重试备齐；“没备齐”绝不会被当成“版里没有这个指标”。

---

## 3. 目录结构

```
/workspace
├── app/
│   ├── main.py          # FastAPI 路由、异常处理、生命周期、CORS
│   ├── service.py       # 登记、核定、切换事务、版本快照、精确校验（共享计算核心）
│   ├── materials.py     # 历史版单项复算资料表：备齐/重试、规范化回路清单、快路径读取、CLI
│   ├── solver.py         # Fraction 高斯消元 + minimax 最早开算选组
│   ├── timeutil.py      # UTC 时钟解析/格式化/绝对时刻
│   ├── db.py            # SQLite 连接与 schema（含 verify_* 资料表）
│   ├── schemas.py       # Pydantic 入参校验
│   └── seed.py          # 演示目录（10 回路 / 12 字段 / 6 指标）+ 启动备齐资料
├── scripts/
│   ├── trial_switch.py  # 纯标准库 HTTP 试跑器（带 24 项断言，实测通过）
│   ├── prepare_verify_materials.py # 复算资料备齐/重试 CLI（等价 `python -m app.materials`）
│   ├── verify_historical.py # 财务历史版单项复算断言 runner（连发两次，验证 prepared 快路径）
│   ├── trial_switch.sh  # curl 版逐步请求脚本
│   └── selfcheck.py     # 不依赖 HTTP 的服务层场景 + 随机精确校验
├── examples/
│   ├── switch-trial.http     # VS Code REST Client / JetBrains HTTP Client 请求集
│   └── verify-historical.http# ★ 历史 v1 单项复算请求 + 资料备齐/状态/404/全量对照
├── tests/               # pytest：求解器单测 + API 全流程 + 资料快路径/parity/回退（39 项）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── pytest.ini
```

---

## 4. 用 Docker Compose 启动（交付主路径）

前置：Docker Engine + Compose v2。

```bash
cd /workspace
docker compose up --build -d
docker compose ps                       # healthcheck 变 healthy
curl -s http://127.0.0.1:8000/api/v1/health | python3 -m json.tool
```

容器首次启动会自动执行 `python -m app.seed` 写入演示目录并发布 v1；
SQLite 数据在命名卷 `energy-data` 的 `/data/energy.db`，重建容器不丢。
配置了 `ENABLE_DEMO_ADMIN=1`，因此可调用重置接口反复试跑。
启动的 seed 步骤与 API lifespan 还会把**所有已发布版本**的历史单项复算资料
写入同一个 SQLite 卷（三张 `verify_*` 表），所以容器重启后 `version + metric_code`
校验请求立即走窄读取快路径（机制与请求示例见第 7 节）。

停止 / 查看日志 / 重置演示数据：

```bash
docker compose logs -f api
docker compose down                     # 停止；加 -v 连数据卷一起删除
docker compose exec api python -m app.seed --reset   # 重新播种（不重启）
curl -X POST http://127.0.0.1:8000/api/v1/admin/reset-demo            # 或用 HTTP 重置
```

启动后交互式文档：<http://127.0.0.1:8000/docs>（OpenAPI：`/openapi.json`）。

### 试跑切换（三种方式任选）

```bash
# A. 断言式全流程（推荐，输出 PASS/FAIL）
python3 scripts/trial_switch.py

# B. 逐条 curl 请求（带 HTTP 状态码与美化 JSON）
bash scripts/trial_switch.sh

# C. 用 examples/switch-trial.http 在 REST Client 里逐段发送
```

`scripts/trial_switch.py` 默认打 `http://127.0.0.1:8000`，可用 `--base-url` 覆盖；
它会先调演示重置接口保证可重复，然后完整走一遍下面的剧本。

---

## 5. 演示目录与试跑剧本

所有时刻均为 UTC 次日时钟。

| 字段 | 含义 | 包含回路 | 次日最迟入仓 |
|---|---|---|---|
| F01 | 一车间分表·甲 | C01,C02 | 01:00 |
| F02 | 一车间分表·乙 | C03 | 01:10 |
| F03 | 二车间分表·甲 | C04,C05 | 01:20 |
| F04 | 二车间分表·乙 | C06 | 01:30 |
| F05 | 三车间分表·甲 | C07,C08 | 01:40 |
| F06 | 三车间分表·乙 | C09,C10 | 01:50 |
| F07 | 一车间总表 | C01,C02,C03 | 02:10 |
| F08 | 二车间总表 | C04,C05,C06 | 02:20 |
| F09 | 三车间总表 | C07,C08,C09,C10 | 02:30 |
| F10 | 跨区联络表 | C02,C05,C08 | **03:20** |
| F11 | 平衡抽测表 | C01,C04,C07,C10 | 04:10 |
| F12 | 全厂进线总表 | C01..C10 | 05:30 |

| 指标 | 原口径回路 | 截止 UTC |
|---|---|---|
| M-WS1 一车间日结 | C01,C02,C03 | 03:00 |
| M-WS2 二车间日结 | C04,C05,C06 | 03:00 |
| M-WS3 三车间日结 | C07,C08,C09,C10 | 03:00 |
| M-TIE 联络回路日结 | C02,C05,C08 | 03:30 |
| M-BAL 跨车间平衡日结 | C01,C04,C07 | 03:30 |
| M-PEAK 负荷抽测日结 | C01,C02,C04,C05 | **02:00** |

### 剧本 1：提交 `{F01,F03}` —— 因“会晚出数”被拒（不生效）

M-PEAK 原最优公式是 `F01 + F03`（最早 01:20 ≤ 02:00）。停掉 F01/F03 后，
它唯一的最早精确替代为

```
M-PEAK = F07 + F08 - F02 - F04
```

所用字段最迟入仓是 F08 的 **02:20**，晚于截止 **02:00** →
`blocked_reason=deadline_exceeded`。其余 5 个指标仍按时。
提交接口返回 **HTTP 409**，`applied=false`，版本仍是 v1，F01/F03 仍为 active。

实测响应摘要：

```json
{
  "code": "M-PEAK",
  "status": "blocked",
  "blocked_reason": "deadline_exceeded",
  "deadline_utc": "02:00:00",
  "earliest_start_utc": "02:20:00",
  "formula": {
    "terms": [
      {"field_code": "F02", "coefficient": "-1", "coefficient_num": -1, "coefficient_den": 1, "arrival_utc": "01:10:00"},
      {"field_code": "F04", "coefficient": "-1", "coefficient_num": -1, "coefficient_den": 1, "arrival_utc": "01:30:00"},
      {"field_code": "F07", "coefficient": "1",  "coefficient_num": 1,  "coefficient_den": 1, "arrival_utc": "02:10:00"},
      {"field_code": "F08", "coefficient": "1",  "coefficient_num": 1,  "coefficient_den": 1, "arrival_utc": "02:20:00"}
    ],
    "earliest_start_utc": "02:20:00",
    "on_time": false,
    "slack_seconds": -1200
  }
}
```

### 剧本 2：提交 `{F07,F08,F09,F11,F12}` —— 全部按时，生效为 v2

停收 3 个车间总表、平衡抽测表和全厂总表（都是晚到的冗余聚合），
剩余 `F01..F06,F10`。所有指标仍有精确公式且时刻不变；其中 M-BAL 的替代公式
展示了带符号的精确系数与重叠抵消：

```
M-BAL = F01 + F03 + F05 - F10
```

验证（一组具体净电量）：C01=10,C02=7,C04=20,C05=11,C07=30,C08=13，其余 0：

- 原口径 M-BAL = C01+C04+C07 = **60**
- 公式侧 = F01(17) + F03(31) + F05(43) − F10(31) = **60**

该公式最早开算 = max(01:00, 01:20, 01:40, 03:20) = **03:20 UTC** ≤ 03:30。
接口返回 **HTTP 201**、`version=2`；下游 `GET /api/v1/supply-list` 得到 v2 同一版清单。

### 剧本 3：v2 之后再试 `{F10}` —— 因“口径无法保持”被拒

F10 是 M-TIE 的唯一精确载体，也是 M-BAL 任意表示中系数恒为 `-1` 的 indispensable 字段；
而 v2 中已停收的 F07/F08/F09/F11/F12 **不参与核定**，早期 6 个分表是互不重叠的
区块和，张成不出 `{C02,C05,C8}` / `{C01,C04,C07}`。
结果 M-TIE、M-BAL 均为 `no_exact_formula`，申请被拒，版本停留 v2。
再提交已停收的 `F07` 会得到 **409 `fields_already_stopped`**。

---

## 6. API 参考（详见 `/docs`）

| 方法 & 路径 | 说明 |
|---|---|
| `GET /api/v1/health` | 健康检查、当前版本、计数、数据库路径 |
| `GET /api/v1/catalog` | 全部回路/字段/指标及包含关系、UTC 时刻、状态 |
| `POST /api/v1/loops` | 登记回路 `{code,name?}` |
| `POST /api/v1/fields` | 登记字段 `{code,name,arrival_utc:"HH:MM:SS",loop_codes:[...]}` |
| `POST /api/v1/metrics` | 登记指标 `{code,name,deadline_utc,loop_codes:[...]}` |
| `POST /api/v1/switch-previews` | **试跑**：`{field_ids,biz_date?}`，返回完整核定，不落库 |
| `POST /api/v1/switch-requests` | **提交**：同体加 `note?`；可行 → 201 `applied:true,version`；不可行 → 409 `applied:false` + `blocked_metrics` |
| `GET /api/v1/switch-requests` / `/{id}` | 切换申请审计历史与完整结果 |
| `GET /api/v1/supply-list?version=&biz_date=` | 同一版供数清单 + 各指标替代公式（默认最新版、`biz_date` 默认当天 UTC） |
| `GET /api/v1/supply-list/versions` | 版本列表 |
| `GET /api/v1/supply-list/versions/{v}?biz_date=` | 钉住历史版本 |
| `POST /api/v1/verify/formula` | 传入回路净电量，逐指标精确比对公式值与原口径值；带 `version`+`metric_code` 且资料备齐时走持久化快路径（响应附加 `material` 来源块） |
| `POST /api/v1/verify/random-check` | 服务端生成随机（可负）回路值，批量精确核对 |
| `GET /api/v1/verify/materials?version=` | 查看各版本复算资料备齐状态（只查 `verify_*` 资料表，不读快照） |
| `POST /api/v1/verify/materials/prepare` | 备齐/重试资料：`{}` 全部版本；`{"version":v}` 整版；`{"version":v,"metric_code":m}` 历史单项 |
| `POST /api/v1/admin/reset-demo` | 仅 `ENABLE_DEMO_ADMIN=1` 时可用，重置为演示目录 v1 |

下游典型调用：

```bash
# 取当前版供数清单与替代公式（带 2026-12-04 业务日的绝对时刻）
curl -s 'http://localhost:8000/api/v1/supply-list?biz_date=2026-12-04' | python3 -m json.tool
```

响应中每个指标的公式结构：

```json
{
  "code": "M-BAL",
  "deadline_utc": "03:30:00",
  "on_time": true,
  "formula": {
    "terms": [
      {"field_code": "F01", "coefficient": "1",  "coefficient_num": 1,  "coefficient_den": 1, "arrival_utc": "01:00:00"},
      {"field_code": "F03", "coefficient": "1",  "coefficient_num": 1,  "coefficient_den": 1, "arrival_utc": "01:20:00"},
      {"field_code": "F05", "coefficient": "1",  "coefficient_num": 1,  "coefficient_den": 1, "arrival_utc": "01:40:00"},
      {"field_code": "F10", "coefficient": "-1", "coefficient_num": -1, "coefficient_den": 1, "arrival_utc": "03:20:00"}
    ],
    "earliest_start_utc": "03:20:00",
    "earliest_start_seconds": 12000,
    "earliest_start_instant_utc": "2026-12-05T03:20:00Z",
    "deadline_instant_utc": "2026-12-05T03:30:00Z"
  }
}
```

---

## 7. 历史版本单项复算加速（财务日结差额场景）

财务查一笔日结差额时，会把**当天的回路净电量**代入某个**旧版本**的指标公式
（剧本里即 v1 的 `M-BAL`）。`POST /api/v1/verify/formula` 同时带 `version`
与 `metric_code` 的请求现在走持久化的“复算资料”快路径，请求/响应主体格式保持不变，
只在单项响应上附加一个 `material` 来源块。

### 7.1 备齐后只读三样东西（3 条窄 SQL，不读整份快照/现行目录）

一次 `version=v, metric_code=m` 的命中请求只访问：

1. `supply_versions v LEFT JOIN verify_version_index vi`（按主键）取该版冻结的
   **指标编号目录**：版本不存在 → 404 `version_not_found`；目录中没有 `m` →
   404 `metric_not_in_version`。两种判定都**不加载 `snapshot_json`**；
2. `verify_metric_material` 的 `(v,m)` 行：同版所选指标的**原口径回路清单**
   （`caliber_loops_json`）与**精确公式**（`formula_json`，无公式时为 `NULL`）；
3. `verify_field_loop` 按公式非零项用到的字段编号 `IN (...)` 取这些字段的
   **回路清单**（`loop_codes_json`）。

不读 `snapshot_json`，也不读现行目录表（`loops/fields/field_loops/metrics/metric_loops`）：
历史版公式引用的字段即使已在后续切换中停收，资料里冻结的仍是**该版本快照自带**的回路集合。
测试 `test_fast_path_executes_only_material_queries` 用 SQLite trace 锁定了这条 SQL 足迹。

### 7.2 回路清单按 `(版本, 字段)` 规范化，不随引用次数增长

`verify_field_loop` 主键为 `PRIMARY KEY (version, field_code)`。同一版本里
`M-BAL`、`M-PEAK`、`M-WS1` 都引用 F01，F01 的回路清单 `["C01","C02"]` 只存一行；
增量备齐其他指标时对同一主键做 upsert，不会新增重复清单。演示 v1 全部公式共有
**13 个“指标→字段”引用项**，去重后只落 **7 行**字段回路清单
（F01,F02,F03,F04,F05,F06,F10）。跨版本各自一行（v1、v2 各 7 行），
行数上界是“各版本公式实际用到的不同字段数”，与指标引用次数无关。

### 7.3 备齐时机、没备齐/写失败的回退与重试

资料是可重建的派生数据，**版本快照始终是唯一事实源**。备齐发生在：

- v1 基线发布、每次生效切换写入新版本之后（同进程 best-effort）；
- 服务 lifespan 启动时 `materials.ensure_all_versions`（遍历所有已发布版本）；
- 容器启动命令 `python -m app.seed` 末尾同样执行全量备齐；
- verify 请求未命中资料时，用**本次已从快照读出的内容**顺带（重）写该指标资料。

写入的三张表都在原 SQLite 数据卷（Compose 命名卷 `energy-data:/data/energy.db`），
**服务/容器重启后资料仍在**，重启后的第一个历史单项请求即 `source=prepared`。

容错语义（有测试覆盖）：

- 索引/指标行/字段回路行任一缺失或不完整 → 快路径返回“未命中”，
  `verify_formula` 改走**原快照全量复算**（算法与响应结构和旧版完全一致），
  随后 best-effort 补写资料；响应 `material.source="snapshot_fallback"`，
  补写成功带 `"prepared": true, "retried": true`，失败带 `"prepared": false, "error": ...`；
- 补写失败（如注入磁盘错误）不影响本次校验结果，下一次请求或显式 prepare 会重试；
- **“还没备齐”不等于“版里没有这个指标”**：404 只由冻结指标目录或快照扫描的真实结果给出；
  例如索引行缺失时即使请求的指标真的不存在，也会先走快照得到正确 404，而不是误判。

显式备齐/重试（运维或财务脚本可调用）：

```bash
# 全部版本、全部指标（启动预热 / 失败后重试）
curl -s -X POST http://127.0.0.1:8000/api/v1/verify/materials/prepare \
  -H 'Content-Type: application/json' -d '{}'

# 只备齐历史 v1 的 M-BAL 单项
curl -s -X POST http://127.0.0.1:8000/api/v1/verify/materials/prepare \
  -H 'Content-Type: application/json' \
  -d '{"version": 1, "metric_code": "M-BAL"}'

# 查看备齐状态（只查资料表）
curl -s 'http://127.0.0.1:8000/api/v1/verify/materials?version=1' | python3 -m json.tool

# 命令行等价物（容器内也可执行：docker compose exec api python -m app.materials --all）
python3 scripts/prepare_verify_materials.py --version 1 --metric-code M-BAL
python3 -m app.materials --all
```

### 7.4 数值与逐项贡献和同版全量复算逐项一致

快路径与快照路径共用 `service.build_verify_check` 这一个精确计算核心
（`fractions.Fraction`，系数取 `coefficient_num/coefficient_den`，term 顺序不变）：

- 缺回路按 0（请求里没给的回路不影响求和，与旧行为一致）；
- 指标在该版没有公式（`formula_json=NULL`）→ 仍返回原规则项
  `{equal:false, reason:"no_formula", caliber_value:<精确串>, formula_value:null}`；
- `caliber_value`、`formula_value` 与每个 term 的 `field_value/contribution`
  与同版全量复算（不带 `metric_code` 的同一请求）对应项**逐字段相等**。

`tests/test_verify_materials.py`（18 项）对 v1/v2 全部 6 个指标，用固定手算值、
稀疏缺省、分数/小数字符串、随机可负整数等多组入参做了单项 ↔ 全量 check 等值比对，
并覆盖去重行数、SQL 足迹、两类 404、删行回退修复、写入失败重试、新连接/新
TestClient 重启持久化、无公式指标等分支。

### 7.5 财务历史版单项复算请求（可直接使用）

请求集见 [`examples/verify-historical.http`](examples/verify-historical.http)，
核心请求（与财务查差额的调用方式一致，`version` 钉住旧版）：

```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/verify/formula \
  -H 'Content-Type: application/json' \
  -d '{
    "version": 1,
    "metric_code": "M-BAL",
    "loop_values": {
      "C01": 10, "C02": 7, "C03": 0,
      "C04": 20, "C05": 11, "C06": 0,
      "C07": 30, "C08": 13, "C09": -4, "C10": 6
    }
  }' | python3 -m json.tool
```

手算锚点（本请求实测返回）：原口径 `M-BAL = C01+C04+C07 = 60`；
公式侧 `F01(17) + F03(31) + F05(43) − F10(31) = 60`，逐项贡献
`F01=17, F03=31, F05=43, F10=-31`；响应中
`material.source="prepared"`、`material.field_loop_rows=4`。

不带断言地跑一遍并自动核对这些数值、连发两次以展示“首次可能补资料、第二次必走快路径”：

```bash
python3 scripts/verify_historical.py            # 默认打 http://127.0.0.1:8000，v1/M-BAL
python3 scripts/verify_historical.py --version 2 --metric-code M-TIE
```

### 7.6 提速实测（本交付沙箱）

- 演示库 `snapshot_json` 仅 5.9 KB 时，服务层单次调用约 0.24 ms（快路径）
  vs 0.29 ms（旧全量路径），数据量太小差距不明显；HTTP 实测约 3–7 ms/次（含框架开销）。
- 构造 **0.58 MiB 快照（4004 字段 / 401 指标）** 的压测库：快路径 **0.20 ms/次**，
  旧全量路径 **10.0 ms/次**（其中快照 load+parse 8.4 ms），约 **50×**；
  快路径只读单个指标与 2–4 个字段回路行，耗时不随整份快照体积增长。

---

## 8. 接入你自己的目录

1. 先 `POST /api/v1/loops` 登记全部原子回路（编号稳定，如 `WS1-L1`）。
2. `POST /api/v1/fields` 登记每个电表字段：入仓时钟 + 它包含的回路编号；
   `arrival_utc` 支持 `HH:MM` / `HH:MM:SS`，一律按 UTC 次日时刻理解。
3. `POST /api/v1/metrics` 登记每个日结指标：截止时钟 + 原口径回路集合。
4. 首次查询 `GET /api/v1/supply-list` 时会自动发布 v1 基线快照
   （对全量字段跑同一套最早开算选组）；也可直接用 `python -m app.seed` 改造
   `app/seed.py` 中的 `DEMO_LOOPS/DEMO_FIELDS/DEMO_METRICS` 后播种。
5. 之后所有停收都走 `switch-previews`（试跑）→ `switch-requests`（提交），
   下游固定读取某个 `version` 或最新版。

> 目录登记属于上线前配置；本服务不提供字段/指标的更新删除接口（停收是唯一的
> 供数清单变更路径，且全部留痕），避免已发布版本的口径被静默改写。

---

## 9. 本地开发与自测

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install pytest==8.3.4 httpx==0.28.1        # 跑测试需要（requirements 只含运行时依赖）
python -m app.seed --reset
ENABLE_DEMO_ADMIN=1 uvicorn app.main:app --reload --port 8000

# 另开终端：
python -m pytest -q                 # 39 项测试（求解器 + API 全流程 + 复算资料快路径/回退/重启）
python scripts/selfcheck.py          # 服务层三场景 + 3600 次随机精确核对
python scripts/trial_switch.py       # 对运行中的服务做 24 项 HTTP 断言
python scripts/verify_historical.py  # 财务历史版单项复算断言（v1/M-BAL，含 prepared 快路径）
python scripts/prepare_verify_materials.py --all   # 手动备齐/重试复算资料
bash scripts/trial_switch.sh         # curl 逐步请求
```

### 基线交付的实测记录（在交付环境中真实执行）

- `python3 -m pytest tests/ -q` → **21 passed**（含 Fraction 精确系数、minimax 选组、
  随机回路恒等、409 拒切且状态不变、201 生效升版、已停收排除、版本钉选、校验接口）。
- `python3 scripts/selfcheck.py` → **19 项 `[PASS]` / `SELFCHECK OK`**，
  其中 v1、v2 各 1800 次随机（[-50,50] 可负整数）回路值核对全部相等。
- 用 `uvicorn app.main:app` 真实起服务（127.0.0.1:8000）后运行
  `python3 scripts/trial_switch.py` → **24 项 `[PASS]` / `TRIAL OK`**；
  `bash scripts/trial_switch.sh` 逐请求核对状态码：
  reset 200 / health 200 / preview 200 / **blocked submit 409** /
  **good submit 201** / supply 200 / post-v2 preview 200 / versions 200 / verify 200。
- `docker-compose.yml` 已通过 YAML 解析与结构核对，`/openapi.json` 与 `/docs` 均 200。

### 历史单项复算加速本次交付的实测记录（同一沙箱，真实执行）

- `python3 -m pytest tests/ -q` → **39 passed**（原 21 项全部保持通过 + 新增
  `tests/test_verify_materials.py` 18 项：去重行数、SQL 足迹、404 索引判定、
  v1/v2 全指标多组入参与全量复算逐项等值、删行回退修复、写入失败重试、
  新连接/新 TestClient 重启持久化、无公式原规则、prepare/status 端点）。
- `python3 scripts/selfcheck.py` → 仍 **SELFCHECK OK**（重构校验核心后三场景与
  v1/v2 各 1800 次随机精确核对不变）。
- 用固定临时 SQLite 文件（`ENERGY_DB=/tmp/live-energy/energy.db`）真实启动
  uvicorn（127.0.0.1:8000，服务版本 1.1.0）：
  - `python3 scripts/verify_historical.py` → **12 项 `[PASS]` / HISTORICAL VERIFY OK**，
    v1/M-BAL 口径与逐项贡献 `60`、`17/31/43/-31` 全部断言通过，第二次调用
    `material.source=prepared`（约 3–7 ms/HTTP 调用）；
  - `python3 scripts/trial_switch.py` → 仍 **24 项 `[PASS]` / TRIAL OK**
    （reset→409→201 v2→verify 全流程，reset 与升版后的资料备齐均正常）；
  - **重启验证**：kill uvicorn 后用同一 DB 文件重启，health 显示 `catalog_version=2`，
    立即请求 v1/M-BAL、v2/M-BAL、v2/M-TIE、v1/M-PEAK 全部 `source=prepared` 且数值正确，
    v1 未知指标仍 404 `metric_not_in_version`；
  - **故障注入**：带外删除 v1/M-BAL 资料行与 F10 回路行后请求 →
    `source=snapshot_fallback`、结果仍为 60 且贡献完整，资料被懒重建；第二次请求恢复
    `prepared`；`POST /verify/materials/prepare {}` 重试返回 `errors: []`；
  - 404 线格式核对：`version=1,metric_code=M-DOES-NOT-EXIST` → HTTP 404
    `error.code=metric_not_in_version`；`version=99` → 404 `version_not_found`，
    响应沿用全局 `{"applied":false,"error":{...}}` 格式。
- 性能压测（服务层，3000 次/组）：演示 5.9 KB 快照快路径 0.24 ms vs 旧路径 0.29 ms；
  构造 0.58 MiB 快照（4004 字段 / 401 指标）后快路径 0.20 ms vs 旧路径 10.0 ms
  （约 50×，快照解析占 8.4 ms），快路径固定 3 条窄 SQL。
- `docker-compose.yml` / `Dockerfile` 再次通过 YAML 解析与关键构建行核对；
  本沙箱无 Docker/Compose 可执行文件且无 root，未实际 `docker compose build/up`。

---

## 10. 已实现 / 实测 / 未完成与边界

**已实现**

- FastAPI + SQLite 的完整切换 API（登记、试跑、提交、审计、版本化供数清单、精确校验）。
- 任意回路净电量下严格等价的有理系数替代公式；按“最早可开算”minimax 精确选组；
  受阻双原因（无公式 / 超截止）与完整候选公式回传。
- 切换原子性与版本快照：被拒不改清单公式；生效才停字段、升版本；历史版本可钉选；
  已停收字段不参与后续核定，重复提交明确 409。
- **历史版 `version+metric_code` 单项复算加速**：三张持久化资料表
  （版本指标目录 / 单项口径+公式 / 规范化 `(版本,字段)` 回路清单），
  快路径只读所选指标及其公式用到的字段回路；同版多指标共享字段清单、行数不随引用增长；
  启动/发布/seed/懒加载多处备齐，重启存活；未备齐或写入失败自动回退原快照复算并可重试，
  不把未备齐误判为指标不存在；快路径与全量复算共用精确计算核心，值与逐项贡献严格一致。
- 备齐/状态 API（`GET /verify/materials`、`POST /verify/materials/prepare`）、
  `python -m app.materials` / `scripts/prepare_verify_materials.py` CLI、
  `scripts/verify_historical.py` 断言 runner 与 `examples/verify-historical.http` 请求集。
- Dockerfile（python:3.11-slim）+ docker-compose.yml（命名卷、健康检查、UTC、演示重置开关）。
- 可重复试跑材料：`examples/switch-trial.http`、`examples/verify-historical.http`、
  `scripts/trial_switch.sh`、`scripts/trial_switch.py`、`scripts/verify_historical.py`、
  `scripts/prepare_verify_materials.py`、`scripts/selfcheck.py`、pytest 套件与本 README。

**已实测（本沙箱）**

- 全部 39 项 pytest、服务层自检、对真实 uvicorn 进程的 HTTP 全流程试跑与**进程重启后**
  资料命中（见第 9 节实测记录），关键数值（02:20>02:00 阻塞、`F01+F03+F05-F10`、
  03:20 最早开算、60=60 校验、13 引用→7 行回路清单）均符合设计；
  并做了删行/写入失败注入下的回退与重试验证、大快照约 50× 压测。

**未完成 / 受限**

- 本沙箱**没有 Docker / Compose 可执行文件**（容器内无 docker CLI/socket，也无 root 安装），
  因此 `docker compose build/up` 未在本机实际跑过；Dockerfile 与 Compose 已做 YAML/结构核对，
  且同一启动命令（`python -m app.seed && uvicorn ...`）与同一 `ENERGY_DB` 卷路径已用临时
  SQLite 文件真实跑通并验证重启持久化。请在有 Docker 的环境按第 4 节首跑确认
  （依赖均为 PyPI 固定版本；测试依赖 pytest/httpx 未写入 requirements.txt，与基线一致）。
- 未做认证、授权与多租户（定位为内网能耗平台的切换控制面；如需可在网关或
  FastAPI 依赖中加 token/OAuth）。
- 未做前端页面；交互能力由 `/docs`、OpenAPI 与随附请求脚本覆盖。
- 本服务管理“目录与切换核定”，不持久化每日回路净电量明细；
  等价性由向量代数保证并可用 `verify/*` 传入任意数值复核。
- 资料表是快照的派生缓存：当前目录无字段/指标更新删除接口、版本快照不可变，
  因此资料与快照不会漂移；若将来开放目录改写或直接改库，需要在同一事务内失效/重建资料
  （prepare 接口与 CLI 可随时全量重建）。
- 时间模型按 **UTC 业务日 + 次日 UTC 时钟**建模；若车间日界采用其他时区，
  调用方应把业务日期换算为对应的 UTC 日期后传 `biz_date`（时钟比较本身不受影响）。
