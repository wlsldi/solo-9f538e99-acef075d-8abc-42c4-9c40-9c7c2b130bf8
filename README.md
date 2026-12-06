# NUMA 同区准入演练台（Flask + Docker Compose）

给低延迟收包 Kubernetes Pod 做的准入演练：用 Flask 模拟**一台有两个 NUMA 区的节点**，
在网页上提交 Pod 的独占核数、大页数和是否需要网卡 VF；模拟设备插件的分配回执可以
**扣住 → 放行 / 拒绝**。回执等待期间其他申请照常办结；核/大页支持「先预留」与
「回执后再分」两种时机；所有资源必须在**同一个 NUMA 区**领齐才准入；预留/已分配资源
不可重领，任何失败都归还本单已领和预留的资源；页面展示每单状态、分配区、各区余量和
VF 领还台账。

## 1. 快速启动

### 方式 A：Docker Compose（题目要求的交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
# 健康检查： curl http://localhost:8000/api/health
```

- `Dockerfile` 基于 `python:3.11-slim`，安装 `Flask` + `gunicorn`；
- Compose 固定 **1 个 gunicorn worker + 8 线程**：状态在进程内存，多 worker 会各自持有
  一份状态，单 worker 是正确性前提；线程锁保证并发记账安全；
- 内置 `healthcheck` 访问 `/api/health`；端口映射 `8000:8000`。

> 本仓库的验证环境没有安装/启动 Docker 守护进程（`docker: command not found`，无
> `/var/run/docker.sock`，且容器内无 `CAP_SYS_ADMIN`/无法创建 user namespace，装不了
> daemon），因此镜像构建与 `compose up` 未能在该沙箱内实跑；已用与 Dockerfile 完全
> 相同的启动命令 `python -m gunicorn -w 1 --threads 8 -b 0.0.0.0:8000 app.server:app`
> 在本地验证（78/78 演练核对通过 + 真实页面 JS 的 jsdom 流程核对通过），
> 并用 PyYAML 校验了 `docker-compose.yml` 结构。

### 方式 B：本地直接运行

```bash
python3 -m pip install -r requirements.txt   # 若系统 Python 受 PEP 668 限制：加 --user --break-system-packages
PYTHONPATH=. python3 -m app.server            # 默认 0.0.0.0:8000，可用 HOST/PORT 环境变量覆盖
```

### 一键端到端核对（服务启动后另开终端）

```bash
python3 scripts/drill.py --base-url http://127.0.0.1:8000 \
  --json scripts/drill-report.json
```

输出每一项 `[PASS]/[FAIL]` 与汇总，任何核对失败退出码为 1。

### 单元 / HTTP 测试

```bash
python3 -m unittest discover -s tests -v
```

### 一键本地交付核对（测试 + 起服务 + 演练 + 自动关服务）

```bash
bash scripts/verify.sh          # 默认端口 8000，可传参：bash scripts/verify.sh 8010
```

本次交付前该脚本实测：30/30 测试通过、演练 **78/78** 核对项通过、退出码 0。

## 2. 样例节点与演练剧本

默认节点（可在页面「节点库存配置」里改两区数值后重置）：

| 区 | 独占核 | 大页 | 网卡 VF |
|---|---:|---:|---:|
| NUMA0 | 2 | 2 | 1（`numa0-vf0`） |
| NUMA1 | 2 | 0 | 0 |

即**两区各 2 核；全节点只有 2 个大页、1 个 VF，且都在 NUMA0**。

题面剧本（页面左栏有两个自动演练按钮，分别跑两个分支；`scripts/drill.py` 两个分支都跑）：

1. 提交 **O1：2 核 + 2 大页 + VF**，勾选「扣住回执」，策略「先预留」；
   → O1 `waiting_receipt`，NUMA0 的 2 核/2 页/1 VF 立即被本单预留，余量 `0/0/0`。
2. 提交 **O2：2 核 + 2 大页、无 VF**；
   → 唯一满足同区全部需求的是 NUMA0，但已被 O1 预留占满；NUMA1 有 2 核但 0 大页；
   → **O2 立即办结为 `failed`**（原因里逐区列出缺口），且没有领取任何资源；
   O1 仍在等回执，互不阻塞。
3. 分别处理 O1 回执：
   - **放行分支**：O1 → `admitted`（NUMA0）。终态余量：NUMA0 `{核0,页0,VF0}`，
     NUMA1 `{核2,页0,VF0}`；VF 台账有 `claim`+`confirm`、无 `return`。
   - **拒绝分支**：O1 → `receipt_rejected`，本单核/大页/VF 全部归还。
     终态余量恢复样例：NUMA0 `{2,2,1}`、NUMA1 `{2,0,0}`；VF 台账有一对
     `claim(numa0-vf0)` / `return(numa0-vf0)`。
4. 补充场景 C：申请 **3 核** → 全节点共 4 核但单区最多 2 核，
   「总量够、单区不够」→ `failed`，库存不变；对照 `2 核 + 1 大页` 可在 NUMA0 准入。
5. 补充场景 D（策略对照）：O1 用「回执后分配」扣住回执时，核/大页不扣（NUMA0 仍
   `2/2`，仅 VF 被设备插件选定预留）；O2 无 VF 单随即在 NUMA0 准入并拿走核/页；
   此时放行 O1 → 同区核/页已耗尽，O1 `failed` 并回滚已预留的 VF。
6. **手动重置两阶段**（演练页「重置为样例节点」与「应用配置并列出待重置清单」两处）：
   先列出目标配置和本次会清掉的待回执单、已准入单，值班员确认后才真正重置；
   确认期间其他窗口可照常提交申请、处理回执；清单过期则拒绝确认并按最新状态重新
   列出清单（详见第 3 节「手动重置」）。

## 3. 实现内容

```
/workspace
├── app/
│   ├── __init__.py
│   ├── numa_engine.py      # 纯内存引擎：库存/owner 记账、同区选区、状态机、台账、两阶段重置、线程锁
│   ├── server.py           # Flask 路由：页面 + /api/state|reset|resets|orders|receipts/...
│   ├── templates/index.html# 单页控制台（拓扑/表单/订单表/VF 台账/事件流/自动演练日志）
│   └── static/style.css     # 控制台样式（状态色、资源 chip、响应式）
│   └── static/app.js       # 轮询渲染、表单、放行/拒绝、页面内自动演练与自动核对
├── scripts/drill.py        # 标准库端到端核对脚本（78 项断言，含 JSON 报告）
├── tests/
│   ├── test_engine.py      # 引擎单测：两分支、回滚、同区约束、策略对照、两阶段重置、40 线程并发
│   └── test_server.py      # Flask 测试客户端：页面/API/状态码/完整 HTTP 剧本/重置清单过期 409
├── requirements.txt        # Flask + gunicorn
├── Dockerfile              # python:3.11-slim + gunicorn 单 worker 多线程
├── docker-compose.yml      # 端口 8000、健康检查、restart 策略
└── README.md
```

### 核心模型与规则

- **资源实例化**：每个核/大页/VF 都有具体 ID（如 `numa0-core0`、`numa0-hp1`、
  `numa0-vf0`），全局 `owners[id] -> 订单号 | None`。认领只从 owner 为空的资源中
  选取，检查与占用在同一把 `RLock` 内完成，因此**预留/已分配资源不可能被第二单重领**；
  `tests/test_engine.py` 的 40 线程并发用例验证了无双重占用与余量守恒。
- **同区准入**：`_find_zone` 只接受「单个区同时满足 核≥需求、大页≥需求、VF≥需求」
  的区，按 NUMA 序号选第一个可行区；失败原因逐区给出缺口（区分「总量够」与
  「单区够」）。
- **订单状态机**：
  `waiting_receipt`（等回执）→ `admitted`（终态）；
  或 → `receipt_rejected`（回执被拒，回滚终态）；
  提交即发现无可行区、或回执放行时资源已被他单拿走 → `failed`（回滚终态）。
- **回执模拟**：带 VF 的申请会生成回执 `R<n>`；`hold_receipt=true` 时回执为 `held`
  （页面显示「放行/拒绝」按钮），否则设备插件即时 `approved`。回执操作只改内存状态、
  不阻塞请求线程，所以扣住回执期间其他 `POST /api/orders` 立即得到终态结果。
  每张回执只能处理一次，重复操作返回 `409`；未知回执 `404`；参数非法 `400`。
- **两种分配时机**：
  - `reserve_first`（默认剧本）：提交即在目标区认领核/大页（phase=`reserved`），
    回执放行后把本单资源批量转为 `allocated`；回执拒绝则全部归还。
  - `after_receipt`：提交时只认领 VF（VF 与回执是设备插件侧的分配凭证）并登记计划区，
    核/大页在回执 `release` 时才检查并认领；若届时同区余量不足，整单失败并归还 VF。
- **失败归还**：`_rollback` 遍历本单 `resources`，凡 owner 仍是本单的资源一律清空
  并写 `return` 事件，订单资源列表清空。拒绝回执、容量失败后的二次分配失败都走同一路径。
- **台账**：`ledger` 记录每次 `claim/return/confirm/receipt_created/receipt_release/
  receipt_reject/submit/admit/rollback/capacity_denied/node_reset`；页面单独抽取
  `vf_ledger` 展示 VF 领还记录，另有完整事件流可展开。
- **前端**：每秒轮询 `/api/state` 重绘两区资源 chip（空闲虚线灰 / 预留琥珀 / 正式
  分配蓝，chip 上带 owner 单号）、订单表（状态徽章、分配区、资源明细、逐单原因、
  回执操作按钮）、VF 台账与事件流；左栏「运行：放行/拒绝分支」会在浏览器里复现
  整套剧本并把 ✓/✗ 核对过程打到演练日志面板。

### 手动重置（两阶段确认）

演练页有两处手动重置：顶栏「重置为样例节点」与配置卡「应用配置并列出待重置清单」。
两者都不再一键清空，而是走同一套服务端协议 `prepare_reset → confirm_reset`：

1. **列清单**（`POST /api/resets`）：按当前状态登记一份 `pending plan`，返回目标配置
   （样例或表单里的自定义值）以及本次会清掉的**待回执单**、**已准入单**、其他已办结
   单数量、回执数量。此步不改动订单/回执/库存/台账，也不持有锁跨请求。
2. **确认**（`POST /api/resets/<Pid>/confirm`）：值班员确认后按清单里的**目标配置**
   重置。确认请求在引擎锁内完成"校验清单是否仍有效 → 重建节点"，其他窗口的
   提交/回执处理照常进行。
3. **清单过期**：确认时若发现清单已越过当前状态，**不重置**，返回 `409` 并附带
   按最新状态重新列出的清单 `P<n>`，订单、回执、库存、台账原样保留，值班员须重新
   核对后再确认。判为过期的情形：
   - 已切到新一轮（`reset_count` 变化；即使容量与单号都相同也算）；
   - 当前节点配置已与列清单时不同；
   - 清单内任一订单状态变化（含待回执转已准入、回执被拒等）；
   - 清单内任一回执状态变化（放行/拒绝）；
   - 列出清单后新增了**占用资源**的申请（待回执 / 已准入 / 回执被拒等）。
4. **只多出未占资源的失败单**（容量不足、未领任何资源）不算过期：原确认仍可
   沿用生效，响应里的 `failed_orders_added` 会列出这些随重置一并清空的单号。
5. 另提供 `POST /api/resets/<Pid>/cancel` 取消待确认清单；同时只保留最近
   `MAX_PENDING_RESETS=64` 份清单，防止无人确认的清单无限堆积。

自动化演练/命令行仍用 `POST /api/reset` **立即重置**（不经过确认），因此页面内
「运行：放行/拒绝分支」和 `scripts/drill.py` 照旧工作。

### HTTP API

| 方法与路径 | 说明 |
|---|---|
| `GET /` | 演练控制台页面 |
| `GET /api/health` | 健康检查 |
| `GET /api/state` | 全量快照：`zones`（总量/空闲/每个资源 owner）、`orders`、`receipts`、`ledger`、`vf_ledger`、`config` |
| `POST /api/reset` | 立即重置（自动化用，**不经过确认**）；body 为空用样例配置，或 `{"zones":[...]}` |
| `POST /api/resets` | 手动重置第 1 步：列清单；body 同上（`{}`=样例，`{"zones":[...]}`=自定义） |
| `POST /api/resets/<Pid>/confirm` | 第 2 步：确认并重置；清单过期返回 `409` + 新清单 |
| `POST /api/resets/<Pid>/cancel` | 取消待确认清单（不改动节点） |
| `POST /api/orders` | 提交：`{cores, hugepages, vf:bool, policy:"reserve_first"|"after_receipt", hold_receipt:bool}` |
| `POST /api/receipts/<Rid>/release` | 放行扣住的回执 |
| `POST /api/receipts/<Rid>/reject` | 拒绝扣住的回执 |

业务性容量失败返回 HTTP 201/200 且订单 `status=failed`（方便演练脚本观察）；
参数错误 400、回执/清单不存在 404、回执已处理 409、重置清单过期 409。

## 4. 实测结果（本次交付前已执行）

- `python3 -m unittest discover -s tests -v`：**30/30 通过**
  （19 个引擎用例，含新增的两阶段重置/过期/新一轮/失败单/并发确认；7 个 HTTP 用例；
  1 个 40 线程并发抢占不变量用例等）。
- `python3 scripts/drill.py` 对 `python -m app.server`（Flask threaded）：
  **核对项 78/78 通过，退出码 0**（报告：`scripts/drill-report.json`）。
- 同一脚本对 Dockerfile 等价命令 `gunicorn -w 1 --threads 8 app.server:app`：
  **78/78 通过**。
- `bash scripts/verify.sh`（测试 + 起服务 + 演练 + 自动关服务）：**30/30、78/78、退出码 0**。
- 前端真实页面流程：用 jsdom 加载 `index.html` + `app.js` 打真实 API，23 项点击
  核对全部通过（两处手动重置先出清单、过期后刷新清单、确认后生效、自定义配置、
  取消等），对 Flask 与 gunicorn 两种启动方式都跑过。
- 静态资源 `/`、`/static/style.css`、`/static/app.js` 均 200；`node --check app.js`
  语法通过；JS 引用的 30 个元素 id 与 `index.html` 全部交叉匹配；`docker-compose.yml`
  YAML 解析与关键字段校验通过。

两个题面分支的关键终态（脚本实测摘录）：

| 核对点 | 放行分支 | 拒绝分支 |
|---|---|---|
| O1 提交后 | `waiting_receipt` @ NUMA0，回执 R1 held，NUMA0 余量 `0/0/0` | 同左 |
| O2（2核/2页/无VF） | **`failed`**：NUMA0 核需2仅余0、大页需2仅余0；NUMA1 大页需2仅余0；未领资源 | 同左 |
| O2 办结时 O1 | 仍 `waiting_receipt`（互不阻塞） | 同左 |
| O1 回执处理后 | `admitted` @ NUMA0 | `receipt_rejected` |
| NUMA0 终态余量 | `{核0,页0,VF0}` | `{核2,页2,VF1}`（恢复样例） |
| NUMA1 终态余量 | `{核2,页0,VF0}` | `{核2,页0,VF0}` |
| O1 的 VF 台账 | `claim numa0-vf0` + `confirm`，无 `return` | `claim numa0-vf0` + `return numa0-vf0` |
| O2 终态 | `failed`（保持） | `failed`（保持） |
| 重复操作回执 | HTTP 409 | HTTP 409 |

补充场景实测：3 核申请 `failed`（两区均「核需3仅余2」）且库存不变；
`2核+1大页` 对照单 `admitted` @ NUMA0；`after_receipt` 对照中 O2 抢先准入后
O1 放行失败、VF 自动归还（NUMA0 终态 `{核0,页0,VF1}`，O2 持有核/页）。

手动重置实测（`scripts/drill.py` 的「手动重置」与「交错」两节）：

| 场景 | 实测结果 |
|---|---|
| 样例配置列清单 | 列出待回执 O1、已准入 O2、其他已办结 1；目标 `NUMA0 2/2/1`；订单/回执/库存/台账均未变 |
| 列出清单后另一窗口提交新申请（占资源） | 新单正常准入；确认旧清单 `409`，订单/库存/台账原样保留；409 带回含新单的新清单 |
| 确认新清单 | 按样例配置重置，余量 `2/2/1`、`2/0/0`，台账记录「值班员确认后重置」 |
| 自定义配置（NUMA0 4核/8页/1VF） | 清单展示目标配置；确认后按自定义值重置 |
| 列出清单后另一窗口**放行**回执（待回执→已准入） | 放行照常生效；确认旧清单 `409` 且订单/回执/库存/台账保留；新清单把 O1 列为已准入 |
| 列出清单后另一窗口**拒绝**回执 | 拒绝照常生效、资源归还；确认旧清单 `409`，台账保留 |
| 只多出未占资源的失败单 | 原确认仍有效，`failed_orders_added` 标注随重置清空 |
| 切到新一轮且容量/单号都相同 | 旧清单确认 `409`，提示「已切换到新一轮」；新一轮 O1 与台账保留 |
| 非法配置列清单 / 未知清单确认 | `400` / `404` |

## 5. 待补项 / 已知限制

1. **未在真实 Docker 守护进程中构建运行**：验证沙箱没有 docker CLI/daemon，且无
   `CAP_SYS_ADMIN`、user namespace 被禁用，无法安装 daemon；Compose/Dockerfile 已做
   YAML 与启动命令（gunicorn 单 worker 8 线程）等价验证。在装有 Docker 的机器上执行
   `docker compose up --build` 即可做最终确认。
2. **纯内存状态**：重启容器/重置即清空，不做持久化；演练工具定位如此。若要长期
   审计可把台账落 SQLite/日志文件。待确认的重置清单也在内存，进程重启即失效。
3. **确认期间没有"锁定"节点**：协议按题面只要求"列出清单→确认"与过期再确认，
   并不暂停其他窗口；因此高并发下可能连续几次确认都因清单过期被拒，需要
   再次核对。这是有意的安全取舍（宁可多确认一次，不误清别窗口的单），不是缺陷。
4. **模拟而非真实 Kubernetes/设备插件**：没有对接 kubelet、Topology Manager、
   SR-IOV Device Plugin 与 CRD；回执扣住是演练台内置的可控钩子（按单 `hold_receipt`），
   后续可把 `numa_engine` 的状态机替换为真实 K8s 调度/设备插件交互（或用 kind +
   假 device plugin 做集成测试）。
5. **单节点、固定两区**：配置接口支持改两区数量，但没有多节点、跨节点调度和
   Pod 启动失败重试/事件（K8s Events）等语义。
6. **前端自动化用 jsdom 而非真浏览器**：沙箱无 Chromium；已用 jsdom 执行真实
   `app.js` 并点击按钮、打真实 API 验证两处重置流程与过期刷新，但未覆盖真实
   浏览器渲染差异（样式/动画）。
7. **无鉴权/限流**：演练台默认监听 0.0.0.0:8000，仅适合本地/隔离网络演练，
   不要直接暴露到公网。任何能访问页面的人都能列清单并确认重置。
8. 资源计数为整数容量模型，未模拟 CPU 拓扑（超线程、cache、NUMA 亲和掩码）、
   大页尺寸（2Mi/1Gi）差异与 VF 驱动/网络策略。
