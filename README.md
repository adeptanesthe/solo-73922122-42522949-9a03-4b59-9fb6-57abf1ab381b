# 含息债券 · 单券过户与补息演练台

用 Flask + SQLite 实现的单券（单只债券）付息登记演练页，Docker Compose 一键启动并内置合成样例。
全部金额以**整数分**记账与计算，持仓/成交以**整数张**计。

## 1. 业务规则与实现对应

| 题目要求 | 实现 |
|---|---|
| 网页可填期初持仓、备付款、每张票息 | 账户表新增/冻结前可改期初持仓与备付款；冻结卡片填写每张票息（整数分/张，页面附元换算）；`POST /params/coupon` 可仅保存票息 |
| 冻结付息名册前录含息成交 | 未冻结阶段开放「录含息成交」（编号、买方、卖方、张数，编号唯一、买卖不可同人）；冻结后关闭录单 |
| 冻结前后都能逐笔报过户 | 每笔成交一行「报过户」按钮，独立 `transfer_log`；自动判定 `before_freeze / after_freeze` |
| 冻结时按实有持仓核算发行票息 | 冻结事务内以「期初 + 已报过户净变动」定格 `coupon_entitlement`：票息 = 名册持仓 × 每张票息 |
| 尚未过户的成交由卖方按张数×每张票息补买方 | 冻结时对 `recorded` 成交逐笔生成 `makeup_item`（payer=卖方，payee=买方，amount=qty×coupon） |
| 之后过户，名册和补息照旧 | 冻结后过户只改成交/过户流水与「当前持仓」视图；`coupon_entitlement`、`makeup_item`、分组净额全部定格 |
| 直接或间接补息往来的账户同组 | 补息图上并查集求连通分量，链式 A→C→B 也归同组（样例 G1 即此情形） |
| 组内按户净额同时收付备付款 | 每组 `group_account` 算毛应付/毛应收/净轧差；结算时净付款户扣备付款、净收款户加备付款，同一事务内写分录与流水 |
| 任一净付款户缺款，整组待付，其余组照办 | `settle_group` 办理时重算：有缺口则组置 `short`、记各户缺款、**不发生任何资金变动**；`run_all` 继续处理后续组 |
| 网页可查各户票息、补息及缺款 | 账户台账列：名册持仓、票息、补息应付/应收、组内净额、备付款、实时缺款；组卡与结算/流水/日志区可查 |
| 补款后可续办 | 每账户「补款」表单写 `cash_movement(topup)`；再点「逐组办理 / 续办」即重算并结清 |
| 中断后重启续办，已结清组只付一次 | 每组结算一个 `BEGIN IMMEDIATE` 事务，组状态/结算单持久化；`run_all` 只选未结清组；`settlement.group_id` 唯一；重复调用返回空 |
| Docker Compose 启动、内置合成样例 | `docker compose up --build`；命名卷 `/data` 存 SQLite；首次启动空账套自动 `app.cli seed` 合成样例；页顶也可随时「载入合成样例」 |

## 2. 账务流程

```
建账(账户: 期初持仓/备付款) ── 设每张票息
        │
录入含息成交 T（未过户）
        │
逐笔报过户（冻结前）──► 改变冻结时实有持仓
        │
   ┌──── 冻结名册（单事务）──────────────────────────┐
   │ 1. 定格各户名册持仓，核算票息 coupon_entitlement  │
   │ 2. 未过户成交 → 补息义务（卖方→买方, 张数×票息） │
   │ 3. 补息图连通分量 → 结算组；组内户净额            │
   └──────────────────────────────────────────────────┘
        │
逐笔报过户（冻结后，跨登记）──► 只更新当前持仓/过户日志，名册补息不变
        │
办理结算（逐组、每组一事务）
   ├─ 款足：写结算单/分录/备付款流水，补息置 settled，组 settled
   └─ 缺款：组 short + 各户缺款，整组不动；其他组继续
        │
补款(topup) ──► 续办 ──► 全部 settled
        │
进程中断/重启 ──► 新进程打开同一 SQLite ──► 续办（已结清组跳过，只付一次）
```

## 3. 目录结构

```
/workspace
├── Dockerfile                 # python:3.12-slim + gunicorn，入口 deploy/docker-entrypoint.sh
├── docker-compose.yml         # 8000:8000，命名卷 bond-coupon-drill-data:/data
├── requirements.txt           # Flask 3.1.3 / gunicorn 23.0.0
├── .dockerignore / .gitignore
├── deploy/docker-entrypoint.sh# 建表 → 首次自动播种 → gunicorn app.wsgi:app
├── app/
│   ├── db.py                  # SQLite 连接、SCHEMA、重置（显式事务、WAL、FK）
│   ├── domain.py              # 全部业务规则：冻结/分组/净额/结算/续办/看板
│   ├── seed.py                # 内置合成样例（8 户 6 笔 3 组，含缺款与跨登记）
│   ├── server.py               # Flask 路由（表单 PRG + /api/state + healthz）
│   ├── cli.py                 # init/seed/freeze/transfer/topup/settle/status
│   ├── wsgi.py                # gunicorn 入口 app.wsgi:app；亦可 python -m app.wsgi
│   ├── templates/base.html, index.html
│   └── static/style.css       # 纯本地样式，无 CDN/前端框架
├── tests/test_workflow.py     # 13 个 unittest（领域 + Flask 测试客户端双 app 重启）
└── scripts/
    ├── e2e_http.py           # 纯标准库 HTTP 演练驱动（phase1/phase2/all，61 项断言）
    ├── e2e_restart.py         # 真实双进程：阶段1→结束进程→新进程同库续办
    ├── verify_local.sh        # 一键：unittest + e2e_restart
    └── test_docker.sh         # Docker 主机编排：compose 启动→phase1→restart→phase2
```

## 4. Docker Compose 启动（推荐）

```bash
cd /workspace
docker compose up --build        # 前台启动；或 docker compose up -d --build
# 浏览器打开 http://localhost:8000
```

- 首次启动时容器入口执行 `python -m app.cli init`，检测到账户数为 0 后自动载入内置合成样例（停在「未冻结」演练态，T01 已做冻结前过户）。
- SQLite 账套在命名卷 `bond-coupon-drill-data` 的 `/data/drill.db`，`docker compose restart web` 或重建容器都不丢账。
- 健康检查：`GET /healthz` → `{"ok": true, ...}`；状态 JSON：`GET /api/state`。
- 页顶「载入合成样例」会重置当前账套并重新播种；「清空重置」得到空账套。
- 停止：`docker compose down`（加 `-v` 会删除数据卷）。

> 说明：本交付所在的构建沙箱没有安装 Docker CLI/守护进程，因此 Compose 未能在该机实际 `up`；
> 已用容器同款 WSGI 入口（gunicorn `app.wsgi:app`）+ 完整 HTTP E2E + 真实双进程重启 E2E 等效验证，
> 并提供 `scripts/test_docker.sh` 在有 Docker 的机器上一键跑「compose 启动 → 中断 → `compose restart` → 续办」。

## 5. 本地运行（无 Docker）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python -m app.cli seed            # 可选：直接播种样例（默认库 data/drill.db）
python -m app.wsgi                # 开发服务器 http://127.0.0.1:8000
# 或：gunicorn -w 1 --threads 8 -b 127.0.0.1:8000 'app.wsgi:app'
```

自定义数据库路径：`DRILL_DB=/path/drill.db`。自动化核对：

```bash
bash scripts/verify_local.sh      # 13 个 unittest + 双进程重启 E2E
# 或单独：
python -m unittest tests.test_workflow -v
python scripts/e2e_restart.py     # 会自行拉起/结束/重启 Web 进程（默认端口 8023）
```

## 6. 内置合成样例（数字均可在页面 / `/api/state` 复核）

每张票息 **400 分/张（4.00 元）**。

### 账户（期初持仓单位：张；备付款单位：分）

| 代码 | 名称 | 期初持仓 | 备付款 |
|---|---|---:|---:|
| A | 甲 · 清源证券 | 1000 | 120,000 |
| B | 乙 · 澜石基金 | 500 | 60,000 |
| C | 丙 · 衡安银行 | 200 | 30,000 |
| D | 丁 · 远桥保险 | 800 | 200,000 |
| E | 戊 · 宁和资管 | 300 | 40,000 |
| F | 己 · 盛元信托 | 100 | 60,000 |
| G | 庚 · 同泰私募 | 400 | **5,000（缺款户）** |
| H | 辛 · 嘉禾理财 | 150 | 90,000 |

### 成交（均为冻结前录入的含息成交）

| 编号 | 买方 | 卖方 | 张数 | 冻结时过户状态 | 补息（分） |
|---|---|---|---:|---|---:|
| T01 | B | A | 100 | 样例加载时已**冻结前过户** | 0（无补息） |
| T02 | C | A | 50 | 未过户 → 冻结后做跨登记过户 | 20,000 |
| T03 | B | C | 30 | 未过户 → 冻结后做跨登记过户 | 12,000 |
| T04 | E | D | 100 | 未过户 | 40,000 |
| T05 | F | E | 60 | 未过户 | 24,000 |
| T06 | H | G | 80 | 未过户 | 32,000 |

### 冻结结果

- 名册持仓（T01 已动账）：A 900、B 600、C 200、D 800、E 300、F 100、G 400、H 150，合计 3,450 张。
- 发行票息合计 **1,380,000 分**（A 360,000 / B 240,000 / C 80,000 / D 320,000 / E 120,000 / F 40,000 / G 160,000 / H 60,000）。
- 补息合计 **128,000 分**，分 3 组：

| 组 | 连通关系（含间接） | 户净额（+净付/−净收，分） | 办理预判 |
|---|---|---|---|
| G1 | A→C（T02）、C→B（T03） | A +20,000；C −8,000；B −12,000 | A 备付 120,000 足，可结 |
| G2 | D→E（T04）、E→F（T05） | D +40,000；E −16,000；F −24,000 | D 备付 200,000 足，可结 |
| G3 | G→H（T06） | G +32,000；H −32,000 | G 备付仅 5,000，**缺 27,000，整组待付** |

- 给 G 补款 27,000 并续办后，全部结清。最终备付款：

| A | B | C | D | E | F | G | H |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 100,000 | 72,000 | 38,000 | 160,000 | 56,000 | 84,000 | **0** | 122,000 |

资金守恒：初始备付款合计 605,000 + 补款 27,000 = 632,000，与终态合计一致；组内轧差只在组内移动，补款是唯一外部注入。

## 7. 网页演练路径（对应三个规定试办场景）

1. 打开 `http://localhost:8000`，点「载入合成样例」（Docker 首次启动已自动载入，可跳过）。
2. **跨登记过户**：确认 T01 显示「已过户 · 冻结前」；在③冻结卡片核对每张票息 400，点「冻结名册并核算」。
   冻结后到②对 **T02、T03 点「报过户」**——状态变为「已过户 · 冻结后·跨登记」，账户「当前持仓」变化
   （A 850 / C 220 / B 630），但①表中「冻结名册持仓」与票息、T02/T03 补息金额/组别保持不变。
3. **缺款**：冻结后①表 G 行与④G3 卡立即红色提示缺款 27,000（实时预判）；
   也可直接点「逐组办理 / 续办全部待付组」：G1、G2 当场结清，G3 置「缺款 · 整组待付」且资金分文不动。
   在①表 G 行补款框输入 `27000` 点「补款」，G3 提示变为「缺款已补足」，再点办理 → G3 结清。
4. **中断重办**：在④办理框的「故障演练」输入 `1` 后点办理——批次在 G1 结清后模拟中断（页面黄色提示）；
   Docker 下执行 `docker compose restart web`（或本地杀掉/重启进程），刷新页面可见 G1 已结清、S1 结算单与 8 条分录中的 G1 三条；
   点「逐组办理 / 续办」继续剩余组。全部结清后再点一次办理：结算单始终 3 张、分录 8 条、各户余额不变（幂等，只付一次）。

手工演练自己的数据：「清空重置」→ 用①表单加账户（代码/名称/期初张数/备付款分）→ ②表单录成交 → 按需逐笔过户 → ③填票息冻结 → ④办理/补款续办。

## 8. 实测结果（本次交付环境真实执行）

环境：Python 3.11.2（系统，无 pip）+ 独立 venv 安装 Flask 3.1.3；本机无 Docker；沙箱禁止 `kill` 系统调用。

| 核对项 | 命令 | 结果 |
|---|---|---|
| 单元/集成测试 | `/tmp/drill-venv/bin/python -m unittest tests.test_workflow -v` | **13/13 通过**（冻结数字、连通分组净额、缺款整组阻塞、补款续办、故障后新连接续办、跨登记不变定格、重复过户/重复冻结拦截、整数解析、Flask 客户端全流程+第二 app 模拟重启、非法表单不崩溃） |
| 双进程中断重启 E2E | `E2E_PORT=8024 python scripts/e2e_restart.py` | 阶段1 **17 项** + 阶段2 **44 项 = 61 项断言全部 PASS**；第一个 Web 进程退出后，新进程挂载同一 SQLite 完成续办/缺款/补款/跨登记/幂等 |
| gunicorn + HTTP E2E | `gunicorn -w 1 --threads 8 -b 127.0.0.1:8000 'app.wsgi:app'` 后 `python scripts/e2e_http.py --phase all` | **61/61 PASS，退出码 0**；覆盖表单 POST、`/api/state`、首页四大区块渲染 |
| CLI 进程级中断 | `python -m app.cli settle --fault-after 1` | 输出中断提示并**退出码 3**；G1 已落账（S1，A 100000/C 38000/B 72000） |
| CLI 新进程续办 | 依次 `settle` → `topup G 27000` → `settle` → `transfer T02/T03` → `settle` | G2 结清；G3 首次 `SHORT {G: 27000}`；补款后 G3 结清单 S3；跨登记过户 phase=after_freeze；末次 `settle` 返回 `[]`；终态余额与第 6 节表完全一致；settlement=3、lines=8 |
| 页面三态渲染 | 测试客户端分别渲染 setup / short / settled | 未冻结首屏 38,907 字节含全部表单；缺款态 1 张 `status-short` 卡 + 2 张 settled 卡且含「缺款合计 27,000」；办结态 3 张 settled 卡、0 short、无 `{{`/`{%` 残留 |
| 交付文件语法 | `bash -n` 三个 shell 脚本；PyYAML 解析 compose；`python -m compileall app tests scripts` | 全部通过；compose 服务/端口/卷/健康检查结构正确 |

关键实测数字（与设计值一致）：票息合计 1,380,000 分、补息合计 128,000 分、缺款 27,000 分、3 组 / 3 张结算单 / 8 条分录、终态备付款合计 632,000 分。

在有 Docker 的机器上，`bash scripts/test_docker.sh` 会实际构建镜像、`docker compose restart web` 做真实容器重启并跑同一套 phase1/phase2 断言。

## 9. HTTP 与 CLI 一览

网页表单路由（均 POST，302 回首页；除 `/api/state`、`/healthz`）：

- `POST /admin/load-sample`、`POST /admin/reset`
- `POST /accounts/add`；`POST /accounts/<id>/setup`（冻结前）；`POST /accounts/<id>/topup`
- `POST /params/coupon`；`POST /freeze`（表单带 `coupon_cents`）
- `POST /trades/add`；`POST /trades/<id>/transfer`
- `POST /settle/run`（可选 `fault_after=N` 演练中断）
- `POST /admin/shutdown`（仅当 `DRILL_ALLOW_SHUTDOWN=1`，供自动化进程重启演练；Compose 默认不开启）
- `GET /api/state`：完整看板 JSON（账户/成交/组/结算单/分录/流水/事件/统计）

CLI：`init | seed | reset | count-accounts | freeze [--coupon N] | transfer <REF> | topup <CODE> <分> | settle [--fault-after N] | status`。

## 10. 实现要点与可靠性

- **整数分**贯穿 SQLite INTEGER、领域计算与断言；展示层用 `yuan()` 做纯换算，表单只接受整数字符串（小数/负数/空值直接报错）。
- **冻结是一个事务**：名册快照、票息、补息义务、分组与户净额、元数据同生共死；失败回滚。
- **每组结算一个 `BEGIN IMMEDIATE` 事务**：结算单（`settlement.group_id` UNIQUE）、账户余额、分录、资金流水、补息状态、组状态原子提交；进程在组间中断无歧义，组内中断整体回滚。
- **幂等续办**：办理只选 `status != 'settled'` 的组；已结清组 `settle_group` 直接跳过；重复运行不产生新单/新流水。
- **SQLite WAL + busy_timeout + 外键**；Flask 每请求一个连接，gunicorn 单 worker 多线程，适配演练规模。
- 看板对未结清组提供**实时缺款预判**（按当前备付款 vs 冻结净额），办理时再以事务内重算为准落 `shortfall_cents`。
- 前端为服务端渲染 + 原生 CSS，无外部资源，离线可用；所有危险操作有 `confirm`。

## 11. 已知边界与余项

1. **未在本机实际运行 Docker Compose**：构建沙箱无 Docker 且禁止信号系统调用；Compose/Dockerfile 已静态校验，应用已用 gunicorn 同入口与双进程 E2E 验证。在 Docker 主机执行 `scripts/test_docker.sh` 可补做容器级实测（脚本会 `docker compose restart`）。
2. **票息的发行兑付资金流未接入净额引擎**：本演练按题意把「发行票息」作为冻结核算结果留账展示（名册 × 票息），结算引擎只闭环**补息**的组内净额与备付款收付；若需要，可再加「发行人→名册户」的票息兑付批次与资金流水。
3. 演练页**无登录/权限/CSRF 防护**，绑定端口可经 compose 调整，仅供本机/内网演练，不要直接暴露公网。
4. 只建模题目要求的「张数 × 每张票息」补息与备付款净额；未涉及债券净价/全价、应计利息、税费、交易对手限额等真实市场细节。
5. 单券、单账套、单 gunicorn worker；多券/多账套可按 `DRILL_DB` 分库或扩展 `bond_id` 维度。
6. 样例库 `data/drill.db` 与 `__pycache__` 已被 `.gitignore` 排除；仓库交付的是源码、容器定义、测试与脚本。
