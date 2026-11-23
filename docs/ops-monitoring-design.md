# ashare-fund-copilot 运维监控设计

> 版本：v1.0  
> 日期：2026-10-26  
> 状态：设计稿（待评审 / 未实施）  
> 适用：本机 Windows 单用户部署（127.0.0.1），Python 3.11+ / PostgreSQL 16 / FastAPI / APScheduler  
> 目标读者：项目维护者、后续实现者

---

## 0. 结论摘要

### 0.1 一句话方案

**先把“程序自己知道自己在干什么”做进应用（零外部依赖），再用一套可选的本机开源监控栈补齐历史、检索、看板和告警。**

分三层：

| 层 | 名称 | 是否必需 | 内容 | 作用 |
|---|---|---|---|---|
| L0 | 应用内建可观测层 | **必需** | 结构化日志、请求/任务关联 ID、任务台账、心跳、`/metrics`、`/livez`、`/readyz`、`/api/ops/status`、应用内“系统体检”页 | 即使不装任何中间件，也能回答“服务活着吗、任务跑了吗、数据新不新、哪里失败了” |
| L1 | 标准监控栈 | 推荐 | Prometheus + Grafana + Loki + Alloy + windows_exporter + postgres_exporter + blackbox_exporter + Alertmanager + ntfy | 历史趋势、日志检索、仪表盘、分级告警、值班通知 |
| L2 | 进阶能力 | 可选 | OpenTelemetry + Tempo、Uptime Kuma、GlitchTip、OpenObserve 替代验证 | 慢请求/慢 SQL 追踪、状态页、错误聚合、单进程一体化观测 |

### 0.2 五个关键决策

1. **数据新鲜度是第一 SLI，不是 CPU 使用率。** 本项目的核心风险是“页面正常、数据是三天前的、计划还在给价格”，而不是机器负载高。监控必须围绕收盘流水线是否按时完成、行情落后几个交易日来设计。
2. **不依赖 APScheduler 事件来判断任务成败。** 当前 `_guarded` 会把异常吞掉并返回 `None`（[app/scheduler/jobs.py:79](../app/scheduler/jobs.py#L79)），调度器层面看到的是“成功”。必须在任务包装器内部写台账。
3. **调度器是独立进程，必须被监督。** 当前桌面快捷方式只启动 Web（[scripts/launch.py:342](../scripts/launch.py#L342)），`afc scheduler` 需要另行启动（[app/cli.py:1863](../app/cli.py#L1863)）。不解决这件事，监控做得再好也只能看到“任务昨天跑过”。
4. **指标、日志、业务事实分开存。** 运维指标进 Prometheus，日志进 Loki，任务/LLM/模拟仓等业务事实仍以 PostgreSQL 为准，Grafana 用只读数据源查询，不把每只股票、每次调用都做成指标标签。
5. **默认只监听回环，默认不上云。** 这是个人投资数据，监控栈也不应把持仓、计划、提示词或日志发到外部服务。手机通知优先局域网 ntfy，公网方案另做安全评估。

### 0.3 资源预算（预估，实施后以实测为准）

| 档位 | 组件 | 常驻内存 | 磁盘（30 天） | 适用 |
|---|---|---|---|---|
| L0 | 应用内建 | +30～80 MB | +0.5～1 GB（日志/台账） | 机器内存紧张、只想“知道有没有出事” |
| L1 标准 | Prometheus + Grafana + Loki + Alloy + Alertmanager + exporters + ntfy | 约 0.8～1.3 GB | 约 2～5 GB | 默认推荐；16 GB 内存机器可接受 |
| L1 紧凑 | OpenObserve + Alloy + exporters + ntfy | 约 0.4～0.8 GB | 约 1～3 GB | 想少维护几个进程、接受较年轻的生态 |
| L2 | 增加 Tempo / Uptime Kuma / GlitchTip | +0.3～0.8 GB | +1～3 GB | 需要追踪慢请求、状态页、错误聚合时 |

> 监控栈本身也是程序，会占 CPU、内存、磁盘和端口。设计上必须允许“监控栈挂了，主程序照常工作”，而不是把监控变成新的单点。

### 0.4 实施顺序

| 阶段 | 内容 | 预计 | 验收标志 |
|---|---|---|---|
| P0 | 应用内建可观测层（日志、指标、任务台账、心跳、健康检查、系统体检页） | 2～3 天 | 不装任何外部组件也能看到任务成败、数据新鲜度、调度器心跳 |
| P1 | 标准监控栈 + 告警 + 看板 + 进程监督 + 看门狗 | 2～3 天 | 停 Web / 停调度器 / 停 PG / 任务超时，5 分钟内收到通知 |
| P2 | Loki 日志检索、PG 深度指标、备份与恢复验证、保留策略 | 2～3 天 | 能从日志定位一次真实失败；备份可恢复；磁盘有上限 |
| P3 | OpenTelemetry + Tempo、Uptime Kuma / GlitchTip / OpenObserve 评估 | 3～5 天 | 能回答“这次页面慢在哪一段”；不影响 P0/P1 稳定性 |

---

## 1. 现状评估

### 1.1 运行拓扑（现状）

```text
Windows 桌面
  ├─ 快捷方式 → pythonw scripts/launch.py
  │     └─ 启动 afc web（uvicorn，127.0.0.1:8848）
  │           ├─ Jinja2 旧看板 /
  │           ├─ React SPA /app
  │           ├─ JSON API /api/*
  │           └─ SSE /api/events
  ├─ 手动/任务计划 → afc scheduler（APScheduler 阻塞进程）
  │     ├─ 15:30 行情同步
  │     ├─ 16:00 评分与信号
  │     ├─ 16:05 消息面
  │     ├─ 16:15 模拟仓
  │     ├─ 16:20 交易计划
  │     ├─ 18:05 事件抽取
  │     └─ 18:10 日报
  └─ PostgreSQL 16（本机服务）
        ├─ 行情/基金/新闻/计划/模拟仓
        ├─ sync_state（同步水位）
        └─ llm_call（LLM 调用审计）
```

### 1.2 已有的观测能力（可复用，不要重造）

| 能力 | 位置 | 现状 | 可复用点 |
|---|---|---|---|
| 数据新鲜度 | [app/data/freshness.py:129](../app/data/freshness.py#L129) | 已有 `lag_trading_days`、`level`、中文提示、交易日历语义 | 直接作为核心 SLI；导出为指标；告警规则复用同一口径 |
| 数据质量检查 | [app/db.py:791](../app/db.py#L791) | 重复记录、异常价格、缺失交易日、净值缺口 | 定时任务写入指标/台账；不要在 `/metrics` 抓取时跑全量 |
| 同步水位 | `sync_state` 表 | `last_date`、`last_success_at`、`retry_count`、`last_error` | 数据源健康、积压、重试的现成事实源 |
| 任务日志 | [app/scheduler/jobs.py:79](../app/scheduler/jobs.py#L79) | `_guarded` 重试 3 次并写日志 | 保留重试语义，外面包一层任务台账 |
| 补深长任务 | [app/web/jobs.py:71](../app/web/jobs.py#L71) | 进度落盘、5 分钟无进展判卡、15 分钟看门狗、自动重试 | 这套“心跳 + 停滞判定”推广到所有长任务 |
| 请求缓存统计 | [app/utils/cache.py:92](../app/utils/cache.py#L92) | hit/miss/put、命中率 | 导出为指标，确认缓存真的生效 |
| LLM 审计 | `llm_call` 表 | tokens、cost_cny、latency_ms、cache_hit、fallback、error | Grafana 直接查 PG 做成本/延迟看板，不必逐条做指标 |
| 健康检查 | [app/web/routes.py:1262](../app/web/routes.py#L1262) | 进程存活 + 数据库连通 | 拆成 `/livez` 与 `/readyz`，补齐调度器/数据检查 |
| 结构化报告 | `SyncReport.summary()`、`NewsReport.summary()` | 标的数、成功/失败、源状态、耗时 | 写入任务台账的 `detail`，作为失败解释 |

### 1.3 六个盲区（本设计要解决的）

| # | 盲区 | 证据 | 后果 |
|---|---|---|---|
| B1 | 调度器不随 Web 启动，也没有被监督 | `launch.py` 只启动 `afc web`；`afc scheduler` 是独立命令 | 用户双击图标后以为“程序在跑”，实际定时任务从未启动；页面数据停在旧日期 |
| B2 | 任务失败被包装器吞掉 | `_guarded` 捕获所有异常、重试后返回 `None` | 调度器日志可能只有 ERROR，但没有任何结构化记录；外部事件监听会误判成功 |
| B3 | 没有任务历史表 | 只有文本日志，没有 `job_run` | 无法回答“昨天 16:15 的模拟仓为什么没跑”“最近 7 天成功率多少” |
| B4 | 日志不可检索、无请求/任务关联 | loguru 文本格式（[app/utils/logger.py:43](../app/utils/logger.py#L43)），无 `request_id` / `job_id` | 一次页面报错要在几 MB 日志里靠时间猜；数据源失败和任务失败对不上 |
| B5 | 没有指标端点和历史趋势 | 没有 `/metrics`，只有 `/api/health` | 无法看 CPU/内存/连接池/延迟/失败率趋势；无法做阈值告警 |
| B6 | 健康检查语义太粗 | `/api/health` 只查进程 + DB | “Web 活着但调度器死了”“DB 活着但数据落后 3 天”都显示正常 |

### 1.4 约束（设计必须遵守）

- **离线可用**：核心功能不得依赖外网、CDN、云服务；监控栈是可选增强。
- **本地单用户**：默认 `127.0.0.1`，不做多租户、不做登录体系；监控端口也不暴露到局域网。
- **Windows 单机**：要考虑 Windows 服务、任务计划、路径、编码、代理环境变量。
- **数据敏感**：持仓、交易计划、LLM 提示词/响应、数据库口令都不得进入指标标签或普通日志。
- **不自动下单**：监控只做观测和告警，不做交易自动补救；任何“自动修复”都必须幂等且可回滚。
- **个人维护成本低**：组件数量、升级频率、磁盘占用都要有上限；宁可少而稳，不要多而全。

---

## 2. 目标与非目标

### 2.1 目标

| 编号 | 目标 | 可验证结果 |
|---|---|---|
| G1 | 5 分钟内知道“服务/调度器/数据库”是否可用 | 停进程后收到 P1 通知 |
| G2 | 每个定时任务都有可查询的成败、耗时、重试、错误 | `ops_job_run` 可按 job/日期筛选；页面可见 |
| G3 | 收盘流水线是否按时完成、数据落后几天，一眼可见 | 总览看板 + 应用内体检页 + 告警 |
| G4 | 一次页面错误/一次数据源失败可以从日志定位到请求/任务 | `request_id` / `job_id` / `run_id` 贯穿 |
| G5 | 监控栈故障不影响主程序；监控栈自身有独立看门狗 | 停 Prometheus/Grafana 后主程序仍可用；看门狗发通知 |
| G6 | 所有监控数据留在本机，默认离线可用 | 端口仅回环；无远程写；无云依赖 |

### 2.2 非目标

- 不做 Kubernetes / 多机集群 / 服务网格。
- 不做 ELK 全量日志平台（JVM + Elasticsearch 对本项目过重）。
- 不做 7×24 值班、电话轮询、复杂 on-call 排班。
- 不监控每一只股票、每一次 LLM 调用、每个请求 ID 的指标（高基数）。
- 不做自动交易补救、自动改配置、自动绕过数据源限流。
- 不把持仓/计划/提示词上传到任何 SaaS。
- 不在本期实现分布式追踪全量采样；先预留 OTel 接口。

---

## 3. 观测模型

### 3.1 四类信号 + 一个领域信号

| 信号 | 回答的问题 | 本项目的落地 |
|---|---|---|
| Metrics | 趋势如何、是否越过阈值 | Prometheus 指标 + Grafana |
| Logs | 具体发生了什么、错误上下文 | JSONL + Loki/Alloy |
| Traces | 一次请求/任务慢在哪一段 | OTel + Tempo（P3） |
| Events / Job ledger | 某次任务什么时候开始、结束、失败、重试 | `ops_job_run` 表 + 应用内页面 |
| **Data freshness / quality** | **现在看到的数据是哪天的、是否可信** | freshness + sync_state + 数据质量检查 |

### 3.2 方法论映射

- **HTTP 用 RED**：Rate（请求量）、Errors（错误率）、Duration（延迟）。
- **主机/数据库用 USE**：Utilization（使用率）、Saturation（饱和度）、Errors（错误）。
- **数据管道用“新鲜度 + 完整度 + 成功率 + 时延”**：这是本项目最重要的部分，参考数据可观测性（data observability）的 freshness / volume / schema / distribution 思路。
- **业务指标只做上下文，不做告警主依据**：总资产、仓位、温度、计划条数适合放在看板顶部，不适合“总资产跌了 3% 就告警”（那是策略问题，不是运维问题）。

### 3.3 观测边界

```text
用户浏览器
   │ HTTP / SSE
   ▼
AFC Web ──► PostgreSQL
   │            ▲
   │            │
   └─ 任务调度器 ┘
        │
        ├─ 外部数据源（baostock / akshare / efinance / 新闻源）
        └─ LLM 提供方（DeepSeek 等）
```

监控要覆盖：浏览器到 Web、Web 到 PG、调度器到 PG、调度器到外部数据源、调度器到 LLM、以及“数据从外部到库、从库到页面”的时效。

---

## 4. 总体架构

### 4.1 分层架构

```text
┌─────────────────────────────────────────────────────────────────────┐
│ L2 可选：Tempo（追踪） / Uptime Kuma（状态页） / GlitchTip（错误聚合） │
├─────────────────────────────────────────────────────────────────────┤
│ L1 标准：Prometheus（指标）  Loki（日志）  Grafana（看板）            │
│          Alertmanager（告警路由） → 告警桥 → ntfy（通知）             │
│          windows_exporter / postgres_exporter / blackbox_exporter     │
├─────────────────────────────────────────────────────────────────────┤
│ L0 内建：/metrics  /livez  /readyz  /api/ops/*                       │
│          ops_job_run（任务台账）  ops_heartbeat（心跳）                │
│          JSONL 日志 + request_id / job_id / run_id                   │
│          应用内“系统体检”页                                           │
├─────────────────────────────────────────────────────────────────────┤
│ 被观测对象：AFC Web、AFC Scheduler、PostgreSQL、Windows 主机、数据源/LLM │
└─────────────────────────────────────────────────────────────────────┘
```

### 4.2 组件拓扑

```mermaid
flowchart LR
  subgraph HOST["Windows 单机（默认仅回环）"]
    WEB["AFC Web :8848\n/metrics /livez /readyz"]
    SCH["AFC Scheduler :8849\n/metrics /healthz"]
    PG[("PostgreSQL 16\npg_stat_statements")]
    LOG[("logs/*.log\nJSONL + 文本")]
    WE["windows_exporter :9182"]
    PE["postgres_exporter :9187"]
    BB["blackbox_exporter :9115"]
    P["Prometheus :9090"]
    L["Loki :3100"]
    A["Alloy :12345"]
    G["Grafana :3000"]
    AM["Alertmanager :9093"]
    BR["告警桥 :8090"]
    N["ntfy :8080"]
    WD["ops_watchdog\n独立看门狗"]
  end

  WEB -->|"/metrics"| P
  SCH -->|"/metrics"| P
  WE --> P
  PE --> PG
  PE --> P
  BB -->|"probe /livez /readyz"| WEB
  BB -->|"probe /healthz"| SCH
  BB --> P

  LOG --> A --> L
  P --> G
  L --> G
  PG -->|"只读视图"| G

  P -->|"rules"| AM --> BR --> N
  WD -->|"HTTP 检查 + 直发通知"| N
  WD --> WEB
  WD --> SCH
  WD --> P
  WD --> AM
  WD --> G
```

### 4.3 三档配置

| 档位 | 组件 | 适合 | 优点 | 代价 |
|---|---|---|---|---|
| **L0 最小** | 应用内建 + 独立看门狗 + ntfy | 不想装任何中间件；机器内存小 | 零外部依赖、离线、启动快 | 没有历史趋势、没有日志检索、没有漂亮看板 |
| **L1 标准（默认推荐）** | Prometheus + Grafana + Loki + Alloy + Alertmanager + 3 个 exporter + ntfy | 16 GB 内存、希望长期观测和告警 | 生态成熟、资料多、可迁移、PromQL 表达力强 | 约 1 GB 内存、多个进程/容器要维护 |
| **L1 紧凑** | OpenObserve + Alloy + exporter + ntfy | 想少几个进程、接受新生态 | 单进程统一日志/指标/追踪、内置 UI | AGPL、生态较年轻、查询语言非 PromQL、社区看板少 |
| **L2 进阶** | L1 + Tempo + OTel；可选 Uptime Kuma / GlitchTip | 需要定位慢请求、错误聚合、状态页 | 追踪定位强、状态页好看 | 更多内存/磁盘、更复杂的采集链 |

**默认选择 L1 标准**。理由：本项目的运维问题主要是“任务和数据”，Prometheus 的规则/告警生态、Grafana 的看板能力、Loki 的低成本日志检索最匹配；单机 2,000 条左右时间序列对 Prometheus 很轻。若机器内存低于 8 GB 或不想维护多容器，选 L0 或 L1 紧凑。

### 4.4 端口与进程

| 端口 | 进程 | 绑定 | 用途 | 是否必须 |
|---|---|---|---|---|
| 8848 | AFC Web | 127.0.0.1 | 页面、API、SSE、`/metrics` | 是 |
| 8849 | AFC Scheduler | 127.0.0.1 | `/healthz`、`/metrics`（轻量 HTTP 线程） | P1 推荐 |
| 5432 | PostgreSQL | 127.0.0.1 | 业务库 | 是 |
| 9090 | Prometheus | 127.0.0.1 | 指标存储/查询 | L1 |
| 3000 | Grafana | 127.0.0.1 | 看板 | L1 |
| 3100 | Loki | 127.0.0.1 | 日志存储/查询 | L1（日志档） |
| 12345 | Alloy | 127.0.0.1 | 采集/转发日志、OTLP | L1（日志档） |
| 9093 | Alertmanager | 127.0.0.1 | 告警路由 | L1 |
| 9182 | windows_exporter | 127.0.0.1 | Windows 主机指标 | L1 |
| 9187 | postgres_exporter | 127.0.0.1 | PostgreSQL 指标 | L1 |
| 9115 | blackbox_exporter | 127.0.0.1 | HTTP/TCP 探活 | L1 |
| 8080 | ntfy | 127.0.0.1 | 本地通知 | L1 |
| 8090 | 告警桥 | 127.0.0.1 | Alertmanager → ntfy 转换 | L1 |
| 3200 | Tempo | 127.0.0.1 | 追踪 | L2 |
| 3001 | Uptime Kuma | 127.0.0.1 | 状态页（可选） | L2 |
| 5080 | OpenObserve | 127.0.0.1 | 紧凑档一体化 | 替代 |

> Docker 端口映射必须写成 `127.0.0.1:9090:9090`，不要写 `9090:9090`（后者会监听 `0.0.0.0`）。Windows 防火墙不需要为这些端口开放入站。

---

## 5. 开源选型（参考 GitHub，取长补短）

### 5.1 选型表

版本为 2026-10-26 查询到的 GitHub 最新 release；许可证以仓库为准。

| 类别 | 选择 | 版本 | 许可证 | 为什么选 / 借鉴什么 |
|---|---|---|---|---|
| 指标存储 | **Prometheus** | v3.15.1 | Apache-2.0 | 拉取模型、PromQL、规则/告警生态成熟；单机 2k 序列足够。借鉴其“指标命名 + 标签纪律 + 规则单测” |
| 指标替代 | VictoriaMetrics | v1.155.0 | Apache-2.0 | 单二进制、低内存、高压缩；若 Prometheus 内存/磁盘扛不住可平滑替换。借鉴其“单机长保留”的取舍 |
| 看板 | **Grafana** | v13.2.4 | AGPL-3.0 | 数据源多、看板生态大、可 provisioning。借鉴其“看板即代码”和变量/下钻 |
| 看板替代 | Perses | v0.55.0 | Apache-2.0 | CNCF 项目、看板即代码；若在意 AGPL 可作为备选，但生态小于 Grafana |
| 日志存储 | **Loki** | v3.7.9 | AGPL-3.0 | 只索引标签、成本低；适合每天几 MB 日志。借鉴其“低基数标签 + 结构化元数据” |
| 日志采集 | **Grafana Alloy** | v1.21.2 | Apache-2.0 | Promtail 已于 2026-03-02 EOL；Alloy 是官方继任者，支持日志 + OTLP。借鉴其“采集即配置” |
| 日志采集替代 | Vector | v0.60.0 | MPL-2.0 | 转换能力强、可多 sink；本项目单机用 Alloy 足够 |
| 追踪 | Tempo + OpenTelemetry | Tempo v3.1.1 / OTel Python | AGPL-3.0 / Apache-2.0 | 只在 P3 引入；借鉴 OTel 语义约定，避免自造字段 |
| 告警路由 | **Alertmanager** | v0.34.1 | Apache-2.0 | 分组、抑制、静默、重发；规则与 Prometheus 同源。借鉴其“可行动告警 + 抑制” |
| 通知 | **ntfy** | v2.34.0 | Apache-2.0 | 单二进制、HTTP 发布、手机/桌面推送、可自托管。借鉴其“topic + priority + tags”简单模型 |
| 通知抽象 | Apprise | 活跃 | BSD-2-Clause | 需要邮件/多通道时用；本项目先用 ntfy，避免多一层 |
| Windows 指标 | **windows_exporter** | v0.32.0 | MIT | 官方社区维护，CPU/内存/磁盘/服务/进程齐全 |
| PostgreSQL 指标 | **postgres_exporter** | v0.20.1 | Apache-2.0 | 标准 `pg_*` 指标；配合 `pg_stat_statements` 看慢 SQL |
| 探活 | **blackbox_exporter** | v0.29.1 | Apache-2.0 | HTTP/TCP 探活，`probe_success` 直接告警；比 Uptime Kuma 更轻、更可组合 |
| 状态页 | Uptime Kuma | 2.5.7 | MIT | 可选；状态页漂亮、配置简单。借鉴其“面向人的状态页”，不作为指标/日志主存储 |
| 任务心跳 | Healthchecks | v5.0.2 | BSD-3-Clause | 可选；借鉴其 dead man's switch 思路。本项目优先用 `ops_job_run` 内建，减少一个服务 |
| 错误聚合 | GlitchTip | 活跃 | MIT | 可选；Sentry 兼容、比自建 Sentry 轻。先用日志错误率 + FastAPI 异常日志，P3 再评估 |
| Windows 服务 | WinSW | 活跃 | MIT | 把 Python 进程/原生 exporter 包成 Windows 服务，支持失败重启 |
| Python 指标 | prometheus_client | 活跃 | Apache-2.0 | 官方客户端；自定义 Collector + 缓存刷新 |
| FastAPI 指标 | prometheus-fastapi-instrumentator | 活跃 | ISC | 可选用；若标签控制不满足，自己写中间件更可控 |
| 一体化替代 | OpenObserve | v1.1.2 | AGPL-3.0 | 紧凑档候选：单进程日志/指标/追踪/看板；生态较年轻，故不作默认 |
| 微服务 APM | SigNoz | v0.147.0 | 见仓库 | 功能强但依赖 ClickHouse，单机个人项目偏重；不选 |
| 主机实时 | Netdata | 活跃 | GPL-3.0 | 秒级主机指标和自动告警很好；但长期存储/日志/应用指标不是强项。可作为补充面板，不作唯一方案 |

### 5.2 明确不选 / 不再选

| 组件 | 结论 | 原因 |
|---|---|---|
| **Promtail** | 不用 | 2026-03-02 EOL，官方要求迁移到 Alloy |
| **Grafana OnCall OSS** | 不用 | 2025-03-11 进入维护模式，2026-03-24 归档；用 Alertmanager + ntfy 替代 |
| Elasticsearch / ELK | 不用 | JVM + 堆内存 + 索引维护，对每天几 MB 日志过重 |
| Zabbix | 不用 | 主机/网络监控强，但代码级指标、任务台账、数据新鲜度不匹配 |
| Sentry 自建 | 不用 | Kafka/ClickHouse/Redis 等依赖重；需要时用 GlitchTip |
| Kafka / Redis | 不用 | 指标/日志量很小，不需要消息缓冲；引入后反而增加故障点 |
| Kubernetes | 不用 | 单机单用户，没有编排需求 |
| 云监控 / SaaS | 不用 | 个人持仓与日志隐私；离线要求；外部网络不可控 |
| Netdata 作为唯一方案 | 不选 | 主机实时指标优秀，但应用指标、日志检索、数据管道语义不足 |

### 5.3 版本策略

- 所有镜像/二进制固定版本，不使用 `latest`。
- 升级前读 release notes；先备份；在测试端口/测试库验证；保留上一个版本的回滚包。
- Grafana/Loki/Tempo 是 AGPL-3.0：本地个人使用没有问题；如果将来分发修改后的二进制/服务，需要履行 AGPL 义务。
- 原生二进制下载后记录 SHA256；Docker 镜像记录 digest，离线环境用 `docker save` 预置。

---

## 6. 应用侧设计（最重要）

> 这一层不依赖任何外部中间件，是整套方案的地基。先做 P0，再考虑 L1。

### 6.1 请求 / 任务上下文与中间件链

#### 6.1.1 目标

让每一条日志、每一个指标、每一次任务执行都能回答：

- 这是哪个请求？哪个任务？哪次运行？
- 它耗时多久？成功还是失败？失败原因是什么？
- 它对应哪个数据源、哪只标的、哪个页面路由？

#### 6.1.2 中间件顺序（FastAPI）

```text
请求进入
  → RequestContextMiddleware     生成/接收 request_id，绑定 loguru contextvar
  → MetricsMiddleware            计时、状态码、路由模板、in-flight
  → 业务路由
  → ExceptionLoggingMiddleware   未捕获异常：error_type + 堆栈 + request_id
  → 响应头 X-Request-ID
```

实现要点：

- `request_id` 用短 UUID/十六进制（如 12 位），**只在日志/响应头**，不作为指标标签。
- 如果请求带 `X-Request-ID`，仅在回环请求时接受；否则重新生成，避免外部注入奇怪字符。
- 路由标签用 `request.scope["route"].path`（模板，如 `/api/plans/{id}`），不要用原始 URL；未匹配路由统一记为 `__unmatched__`。
- 不记录请求体、Cookie、Authorization、LLM 提示词；只记录方法、路由、状态、耗时、响应大小（可选）。
- `/metrics`、`/static/*`、`/app/assets/*` 不进入 HTTP 指标，避免噪声。
- SSE `/api/events` 单独统计连接数和连接时长，不用普通 HTTP 延迟直方图（长连接会把 p95 拉爆）。

#### 6.1.3 任务上下文

调度器在每个任务开始时绑定：

```python
with logger.contextualize(job_id=job_id, run_id=run_id):
    ...
```

任务内部调用数据源/LLM 时，继续绑定 `source`、`task` 等字段；不要绑定每只股票代码到日志标签（只在具体失败行里写 `code`）。

### 6.2 指标设计

#### 6.2.1 命名约定

- 统一前缀 `afc_`。
- 计数器以 `_total` 结尾；时间戳以 `_timestamp_seconds` 结尾；时延/耗时以 `_seconds` 结尾；字节以 `_bytes` 结尾；金额以 `_cny` 结尾。
- 标签必须**有界**：`route`、`status`、`source`、`job`、`account`、`level`、`outcome` 等枚举值；**禁止** `request_id`、`stock_code`、`trade_date`、`error_message`、SQL 文本、文件路径。
- 优先在 Prometheus 里做聚合，不在应用里拼字符串。
- 每个指标写一句注释：它回答什么问题、谁更新它、更新频率。

#### 6.2.2 指标目录

**进程 / HTTP**

| 指标 | 类型 | 标签 | 说明 |
|---|---|---|---|
| `afc_app_info` | Gauge | `version` | 固定为 1，带版本信息 |
| `afc_app_start_time_seconds` | Gauge | - | 进程启动时间 |
| `afc_http_requests_total` | Counter | `method,route,status` | 请求总数；`status` 用精确状态码 |
| `afc_http_request_duration_seconds` | Histogram | `method,route` | 请求耗时；bucket 覆盖 5ms～10s |
| `afc_http_in_flight` | Gauge | - | 正在处理的请求数 |
| `afc_http_response_bytes_total` | Counter | `route` | 可选；排查大响应 |
| `afc_sse_connections` | Gauge | - | 当前 SSE 连接数 |
| `afc_sse_events_total` | Counter | `type` | `hello/task/data_updated/news_updated/ping/close` |
| `afc_sse_connection_seconds` | Histogram | - | SSE 连接存活时长 |

**数据库**

| 指标 | 类型 | 标签 | 说明 |
|---|---|---|---|
| `afc_db_up` | Gauge | - | 应用侧连通性（1/0） |
| `afc_db_pool_connections` | Gauge | `pool,state` | `pool=main/long`；`state=checkedout/checkedin/overflow/size` |
| `afc_db_query_duration_seconds` | Histogram | `operation` | `select/insert/update/delete`（不要 SQL 文本） |
| `afc_db_errors_total` | Counter | `type` | `timeout/operational/integrity/other` |
| `afc_db_slow_queries_total` | Counter | `operation` | 超过 1s 的查询计数 |
| `afc_db_pool_wait_seconds` | Histogram | `pool` | 从池里等连接的时间（可选） |

**任务 / 调度**

| 指标 | 类型 | 标签 | 说明 |
|---|---|---|---|
| `afc_scheduler_up` | Gauge | - | 调度器心跳是否新鲜（由 Web 读 DB 心跳计算） |
| `afc_scheduler_heartbeat_timestamp_seconds` | Gauge | `service` | 最近心跳 Unix 时间 |
| `afc_scheduler_next_run_timestamp_seconds` | Gauge | `job` | 下一次计划执行时间（可选） |
| `afc_job_runs_total` | Counter | `job,status` | `success/failed/skipped/partial/abandoned` |
| `afc_job_failures_total` | Counter | `job` | 最终失败（重试耗尽）次数 |
| `afc_job_last_success_timestamp_seconds` | Gauge | `job` | 最近一次成功完成时间 |
| `afc_job_last_duration_seconds` | Gauge | `job` | 最近一次耗时 |
| `afc_job_consecutive_failures` | Gauge | `job` | 连续失败次数 |
| `afc_job_expected_success_timestamp_seconds` | Gauge | `job` | 今天应完成时间；非交易日/禁用为 0 |
| `afc_job_missed_total` | Counter | `job` | APScheduler 报告的 missed/max_instances |
| `afc_trading_day` | Gauge | - | 今天是否交易日（1/0） |
| `afc_expected_running` | Gauge | - | 当前是否处于期望运行窗口（1/0） |

**数据管道 / 数据源**

| 指标 | 类型 | 标签 | 说明 |
|---|---|---|---|
| `afc_data_freshness_lag_trading_days` | Gauge | - | 当前落后交易日数（复用 `check_freshness`） |
| `afc_data_freshness_level` | Gauge | `level` | 当前等级：`ok/warn/stale/unknown`，当前等级为 1 |
| `afc_data_latest_trade_date_timestamp_seconds` | Gauge | - | 库里最新交易日 |
| `afc_data_expected_trade_date_timestamp_seconds` | Gauge | - | 按当前时间应到位的交易日 |
| `afc_sync_watermark_lag_trading_days` | Gauge | `data_type` | 各类数据水位落后交易日 |
| `afc_sync_retry_count` | Gauge | `data_type` | `sync_state.retry_count` 的最大值/汇总 |
| `afc_sync_failed_instruments` | Gauge | `data_type` | 最近一轮失败的标的数 |
| `afc_data_source_requests_total` | Counter | `source,outcome` | `success/failure/empty` |
| `afc_data_source_request_duration_seconds` | Histogram | `source` | 单次外部请求耗时 |
| `afc_data_source_rows_total` | Counter | `source` | 拉取行数 |
| `afc_data_source_up` | Gauge | `source` | 数据源最近一次是否成功（1/0） |
| `afc_data_source_last_success_timestamp_seconds` | Gauge | `source` | 数据源最近成功时间 |
| `afc_data_source_consecutive_failures` | Gauge | `source` | 连续失败次数 |
| `afc_news_items_today` | Gauge | - | 当日入库新闻数 |
| `afc_news_sources_failed` | Gauge | - | 最近一轮失败源数量 |
| `afc_data_quality_issues` | Gauge | `kind` | `duplicates/bad_prices/gaps/stale_nav` 的问题数 |
| `afc_data_quality_last_run_timestamp_seconds` | Gauge | - | 最近一次数据质量检查时间 |
| `afc_trade_calendar_coverage_days` | Gauge | - | 交易日历向前覆盖天数 |

**LLM**

| 指标 | 类型 | 标签 | 说明 |
|---|---|---|---|
| `afc_llm_requests_total` | Counter | `provider,model,task,outcome` | `ok/error/fallback/cache_hit` |
| `afc_llm_tokens_total` | Counter | `provider,model,task,direction` | `in/out` |
| `afc_llm_cost_cny_total` | Counter | `provider,model,task` | 估算成本累计 |
| `afc_llm_call_duration_seconds` | Histogram | `provider,model,task` | 调用延迟 |
| `afc_llm_daily_spend_cny` | Gauge | - | 当日累计花费（来自 `llm_call` 或网关内存） |
| `afc_llm_daily_budget_cny` | Gauge | - | 配置的日上限 |
| `afc_llm_fallbacks_total` | Counter | `reason` | 降级原因（`timeout/parse/disabled/...`） |

**模拟仓 / 业务上下文**（只做看板，不做主告警）

| 指标 | 类型 | 标签 | 说明 |
|---|---|---|---|
| `afc_sim_equity_cny` | Gauge | `account` | 各账户最新权益 |
| `afc_sim_watermark_timestamp_seconds` | Gauge | `account` | 模拟仓推进到哪一天 |
| `afc_sim_trades_total` | Counter | `account,side` | 模拟成交笔数 |
| `afc_portfolio_equity_cny` | Gauge | - | 组合总市值 |
| `afc_position_ratio` | Gauge | - | 权益仓位 |
| `afc_market_temperature` | Gauge | - | 市场温度 |
| `afc_plan_rows` | Gauge | `kind` | 当日计划条数（stock/fund/rebalance） |
| `afc_report_last_success_timestamp_seconds` | Gauge | - | 最近日报生成时间 |

**长任务 / 缓存 / 备份**

| 指标 | 类型 | 标签 | 说明 |
|---|---|---|---|
| `afc_deepen_running` | Gauge | - | 补深任务是否在跑 |
| `afc_deepen_pending` | Gauge | - | 待补深只数 |
| `afc_deepen_last_progress_timestamp_seconds` | Gauge | - | 最近心跳 |
| `afc_deepen_lock_held` | Gauge | - | PG advisory lock 是否被持有 |
| `afc_cache_hits_total` / `afc_cache_misses_total` | Counter | - | 进程内缓存命中/未命中 |
| `afc_cache_entries` | Gauge | - | 缓存条目数 |
| `afc_backup_last_success_timestamp_seconds` | Gauge | - | 最近备份成功时间 |
| `afc_backup_size_bytes` | Gauge | - | 最近备份大小 |
| `afc_disk_path_free_bytes` | Gauge | `path` | 关键目录剩余空间（logs/data/backups） |

#### 6.2.3 采集与刷新策略

- `/metrics` 使用 `prometheus_client.generate_latest()`，`Content-Type: text/plain; version=0.0.4`。
- **不要在抓取时跑重查询**：`check_data_quality()` 全量扫描约 39 秒（见 [app/db.py:791](../app/db.py#L791) 注释），绝不能放在 scrape 路径。
- DB 派生指标由后台刷新线程每 30 秒更新（`OpsMetricsRefresher`），或按 TTL 缓存；`/metrics` 只读内存。
- 任务/LLM/数据源指标在事件发生时更新；进程重启后计数器归零，Prometheus 用 `rate()`/`increase()` 处理。
- 抓取超时 10 秒；`/metrics` 目标 p95 < 100ms；指标条数控制在 5,000 以内。
- **同一逻辑指标只由一个进程导出**：`afc_trading_day`、`afc_expected_running`、`afc_data_freshness_*` 由 Web 导出；`afc_job_expected_success_timestamp_seconds` 及各任务指标由 Scheduler 导出。两个进程都注册会产生不同 `job` 标签的重复序列，`and on()` 聚合时容易出错。
- 如果 `web.host` 不是 `127.0.0.1`，默认关闭 `/metrics`，除非显式配置 `ops.metrics.token` 并由 Prometheus 带 `Authorization` 抓取。

#### 6.2.4 高基数防线

| 禁止 | 替代 |
|---|---|
| `stock_code` 作为指标标签 | 放进日志/追踪；指标只按 `data_type` 聚合 |
| `request_id` 作为标签 | 日志/追踪字段 |
| `trade_date` 作为标签 | 用时间序列本身；需要按日汇总用 PG 查询 |
| SQL 文本作为标签 | `operation` 枚举 + 慢查询日志 |
| 错误消息作为标签 | `error_type` 枚举 + 日志 |
| 每只基金/每个账户的无限标签 | 账户数有限可保留；标的数无限则不进指标 |

Grafana 里用 PostgreSQL 数据源查询业务事实，避免把业务明细硬塞进 Prometheus。

### 6.3 任务台账（Job Ledger）

#### 6.3.1 为什么不用 APScheduler 事件就够了

APScheduler 的 `EVENT_JOB_EXECUTED` / `EVENT_JOB_ERROR` 只能看到最外层函数是否抛异常。当前 `_guarded` 捕获所有异常、重试后返回 `None`（[app/scheduler/jobs.py:79](../app/scheduler/jobs.py#L79)），所以：

- 任务实际失败，事件却是“执行成功”；
- 重试了几次、每次什么错，事件里没有；
- 非交易日跳过、配置禁用，事件也没有语义；
- 进程重启/关机导致的 missed，需要在调度器层单独记录。

因此：**任务包装器内部写台账**，APScheduler 事件只用于补记 `missed` / `max_instances`。

#### 6.3.2 表结构（迁移 017）

```sql
CREATE TABLE IF NOT EXISTS ops_job_run (
    id              BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    run_id          UUID        NOT NULL UNIQUE,
    job_id          TEXT        NOT NULL,
    job_name        TEXT        NOT NULL DEFAULT '',
    trigger         TEXT        NOT NULL DEFAULT 'cron',
    scheduled_at    TIMESTAMPTZ,
    started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at     TIMESTAMPTZ,
    status          TEXT        NOT NULL DEFAULT 'running',
    attempts        INTEGER     NOT NULL DEFAULT 1,
    duration_ms     INTEGER,
    error_type      TEXT,
    error_message   TEXT,
    detail          JSONB       NOT NULL DEFAULT '{}'::jsonb,
    host            TEXT        NOT NULL DEFAULT '',
    app_version     TEXT        NOT NULL DEFAULT '',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_ops_job_status CHECK (
        status IN ('running','success','failed','skipped','partial','missed','abandoned')
    ),
    CONSTRAINT ck_ops_job_trigger CHECK (
        trigger IN ('cron','manual','startup','retry')
    )
);

CREATE INDEX IF NOT EXISTS idx_ops_job_run_job_time
    ON ops_job_run (job_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_ops_job_run_status_time
    ON ops_job_run (status, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_ops_job_run_started
    ON ops_job_run (started_at DESC);

CREATE TABLE IF NOT EXISTS ops_heartbeat (
    service     TEXT PRIMARY KEY,
    instance    TEXT NOT NULL,
    pid         INTEGER,
    version     TEXT,
    started_at  TIMESTAMPTZ,
    last_seen   TIMESTAMPTZ NOT NULL DEFAULT now(),
    detail      JSONB NOT NULL DEFAULT '{}'::jsonb
);
```

需要同步修改：

- [app/models.py](../app/models.py)：新增 `ops_job_run`、`ops_heartbeat` 的 `Table` 定义，并加入 `ALL_TABLES`；这两张表不需要加入业务 `CONFLICT_KEYS`（按 `run_id` 插入/更新）。
- `migrations/017_ops_observability.sql`：新增上述 DDL。
- `app/db.py` 的迁移执行逻辑会自动应用；测试库要补迁移。

#### 6.3.3 状态语义

| 状态 | 含义 | 例子 |
|---|---|---|
| `running` | 已开始、未结束 | 长任务、进程崩溃后残留 |
| `success` | 完成且结果正常 | 同步完成、日报生成 |
| `skipped` | 按规则跳过，不是失败 | 非交易日、`news.enabled=false`、`simulation.enabled=false` |
| `partial` | 主流程完成，但子步骤有失败 | 行情同步完成但新闻抓取失败（当前启动补全会把新闻失败写进 summary） |
| `failed` | 重试耗尽/明确失败 | 数据源全挂、日报异常 |
| `missed` | 调度器报告错过（misfire/max_instances） | 关机导致 16:15 没跑 |
| `abandoned` | 进程崩溃/关机留下的 `running` 行 | 启动时把超过阈值的 `running` 标记为 `abandoned` |

注意：**不要把所有“返回了字典”的任务都算 success**。`job_startup_backfill` 即使在新闻/模拟仓失败时也会返回 summary；需要按 `summary` 里的状态字段归类为 `partial`。`job_news_update` 的“已在库/无数据”要区分：`已在库` 是 success，`无数据` 是 partial 或 failed（按配置决定）。

#### 6.3.4 写入时机

```text
job wrapper 开始
  → INSERT ops_job_run(status='running', run_id, job_id, trigger, scheduled_at)
  → 如果同一 job 有旧的 running 行且超过 stale_running_hours，标记 abandoned
重试循环
  → 每次失败更新 attempts、error_type、error_message
  → 成功/最终失败：UPDATE finished_at, duration_ms, status, detail
异常向上抛之前
  → 确保台账已落库（最好独立连接/短事务，避免业务事务回滚把台账回滚掉）
```

关键点：

- 台账写入必须用**独立连接/短事务**，不能和业务事务共用；否则业务回滚会把“失败记录”一起回滚。
- `error_message` 截断到 2,000 字符，禁止写入 DSN、API Key、完整提示词；完整堆栈留在日志里。
- `detail` 存结构化的摘要：标的数、成功/失败数、失败源、耗时、状态文本；不要存整份 DataFrame。
- 进程启动时执行一次恢复：把 `status='running'` 且 `started_at < now() - stale_running_hours` 的行改为 `abandoned`，并写一条 WARNING 日志。**长任务（补深）例外**：它可能合法运行十几个小时，必须用 `ops_heartbeat(service='deepen-job')` 或 `detail.last_heartbeat_at` 判断，不能按 6 小时一刀切。
- 保留 180 天；每周清理一次。台账是运维元数据，不是业务审计，可清理；`llm_call`、`sim_trade`、`sync_state` 仍是业务事实。

#### 6.3.5 期望完成时间

每个 cron 任务在启动时计算“今天应完成时间”：

```text
expected = 今天的计划时间 + grace_minutes
如果今天不是交易日，或任务禁用 → expected = 0
```

导出 `afc_job_expected_success_timestamp_seconds{job}`。这样告警规则不需要在 PromQL 里硬编码 16:45/17:00，也不会在节假日误报。

注意：`expected=0` 表示“今天没有期望”。规则必须同时判断“当前时间已过 expected”和“last_success 小于 expected”，否则在 15:30 之前也会因为“昨天成功时间 < 今天 expected”而误报。正确的表达式见 8.4。

建议 grace：

| 任务 | 计划 | 期望完成 |
|---|---|---|
| 行情同步 | 15:30 | 15:50 |
| 评分与信号 | 16:00 | 16:15 |
| 消息面 | 16:05 | 16:20 |
| 模拟仓 | 16:15 | 16:30 |
| 交易计划 | 16:20 | 16:35 |
| 日报 | 18:10 | 18:25 |
| 事件抽取 | 18:05 | 18:30 |

grace 可在 `ops.alerts.grace_minutes` 统一配置，任务级可覆盖。

### 6.4 心跳与健康检查

#### 6.4.1 心跳

`ops_heartbeat` 每 30 秒更新一行：

| service | 谁写 | 用途 |
|---|---|---|
| `afc-web` | Web 进程 | Web 存活 |
| `afc-scheduler` | 调度器守护线程 | 调度器存活 |
| `deepen-job` | 补深任务 | 长任务存活/进度 |

- 调度器启动时 upsert，运行中每 30 秒更新 `last_seen`，退出时写 `detail={"state":"stopped"}`。
- **心跳线程必须在启动补全之前启动**：补全可能跑很久，否则 Web 会看到“调度器心跳从未出现”，把正常的长任务误判为进程死亡。
- Web 的 `/metrics` 刷新线程读 `ops_heartbeat`，导出 `afc_scheduler_heartbeat_timestamp_seconds`、`afc_scheduler_up`。
- 心跳陈旧阈值：`3 × interval`（默认 90 秒）为异常，`10 分钟`为 P1 告警。
- 如果调度器进程被强杀，心跳停止；Web 仍能报告“调度器心跳 3 分钟未更新”。

#### 6.4.2 健康端点

| 端点 | 语义 | 依赖 | 返回 |
|---|---|---|---|
| `/livez` | 进程活着 | 无 | 200 `{"ok":true}` |
| `/readyz` | 能对外服务 | DB 可连、迁移已应用 | 200/503，附 `checks` |
| `/api/health` | 兼容旧接口 | 进程 + DB | 保持现有形状，避免破坏旧看板 |
| `/api/ops/status` | 给人看的综合体检 | DB + 心跳 + freshness + 磁盘 + 备份 | JSON，见 6.8 |
| `/healthz`（调度器 8849） | 调度器活着 | 心跳线程 | 200/503 |

`/readyz` 的语义：

- DB 不可用 → 503。
- 迁移未完成 → 503。
- 数据陈旧 → **仍 200**，但 `status="degraded"`，因为页面设计允许在旧数据上展示并明确横幅；不要让编排系统因为数据旧而反复重启应用。
- 调度器不在 → 仍 200（Web 可以只读展示），但 `status="degraded"`，并在体检页提示。

#### 6.4.3 调度器轻量 HTTP

`afc scheduler` 目前是 `BlockingScheduler`，没有 HTTP。方案：

- 启动一个 daemon 线程，`ThreadingHTTPServer` 绑定 `127.0.0.1:8849`。
- 只提供 `/healthz` 和 `/metrics`，不暴露业务接口。
- 由 `blackbox_exporter` 探 `/healthz`；由 Prometheus 抓 `/metrics`。
- 如果不想加 HTTP 线程，最低限度也要写 `ops_heartbeat`，由 Web 导出心跳指标；但 blackbox 无法直接探调度器，只能靠心跳陈旧告警。

### 6.5 结构化日志

#### 6.5.1 双 sink

保留现有文本日志（人看、grep 方便），新增 JSONL sink（机器读）：

| sink | 文件 | 格式 | 保留 | 用途 |
|---|---|---|---|---|
| 文本 | `logs/app_YYYY-MM-DD.log` | 现有格式 | 30 天 | 终端、快速 grep |
| 错误文本 | `logs/error_YYYY-MM-DD.log` | 现有格式 | 90 天 | 快速定位 ERROR |
| JSONL | `logs/app_json_YYYY-MM-DD.log` | 每行一个 JSON | 14 天 | Loki/Alloy、自动分析 |
| 服务器输出 | `logs/server.log` | uvicorn/子进程 stdout | 2 MB × 2 | 启动失败排查 |
| 启动器 | `logs/launch.log` | 文本 | 2 MB × 2 | 双击启动问题 |
| 看门狗 | `logs/ops_watchdog.log` | 文本/JSONL | 14 天 | 监控自身故障 |

#### 6.5.2 日志字段（JSONL schema）

```json
{
  "ts": "2026-10-26T16:31:02.123+08:00",
  "level": "ERROR",
  "event": "job.failed",
  "logger": "app.scheduler.jobs",
  "module": "app.scheduler.jobs",
  "func": "run",
  "line": 94,
  "message": "定时任务 日报 重试 3 次均失败",
  "request_id": null,
  "trace_id": null,
  "job_id": "daily_report",
  "run_id": "9f2c1a7e5b3d4c60",
  "source": null,
  "code": null,
  "duration_ms": 18234,
  "status": "failed",
  "error_type": "OperationalError",
  "error": "connection timeout",
  "version": "0.1.0",
  "host": "DESKTOP-XXXX"
}
```

字段规则：

- 固定字段：`ts/level/event/logger/module/func/line/message/version/host`。
- 可选字段：`request_id/trace_id/job_id/run_id/source/code/duration_ms/status/error_type/error`。
- `event` 用点号命名，便于 LogQL：`http.request_failed`、`job.start`、`job.finish`、`job.failed`、`sync.source_failed`、`llm.call`、`sse.close`、`backup.finish`。
- `message` 是给人看的中文摘要；结构化字段给机器。
- 错误堆栈只放在 `logger.exception` 产生的文本/异常字段中，不进指标。

#### 6.5.3 日志级别策略

| 级别 | 用法 | 例子 |
|---|---|---|
| DEBUG | 只在排查时打开 | 缓存命中、SQL 细节 |
| INFO | 生命周期 + 每次任务摘要 | 启动、同步完成、任务结果 |
| WARNING | 可恢复降级 | 单标的失败、数据源切换、新闻源空 |
| ERROR | 需要人处理的失败 | 任务重试耗尽、日报失败、DB 不可用 |
| CRITICAL | 进程级不可继续 | 迁移失败、端口冲突 |

避免：每只股票一条 INFO（会把日志量放大 5,000 倍）；用汇总 + 失败明细。当前日志单日峰值约 2.5 MB，加 JSON 后预计 3～5 MB/天，Loki 14 天约 50～100 MB 压缩后。

#### 6.5.4 脱敏

- 继续使用 `diagnose=False`（[app/utils/logger.py:100](../app/utils/logger.py#L100)），不打印变量值。
- 新增 `redact` 过滤器：对 `password/passwd/pwd/secret/token/api_key/authorization/cookie/dsn` 等键做 `***`；对 `postgresql://user:pass@...` 做正则替换。
- 不记录请求头、Cookie、LLM 完整 prompt/response；LLM 只记录 `input_hash`、tokens、cost、latency、task。
- 新增测试：构造含口令/密钥/DSN 的日志，断言输出中不出现明文。
- 日志目录 ACL 限制为当前用户；不要放进同步盘/公开仓库。

#### 6.5.5 Loki 标签

- 标签：`service`（`afc-web`/`afc-scheduler`）、`level`、`host`、`job`（可选）。
- 结构化元数据（Loki 3.x）：`request_id`、`trace_id`、`source`、`code`、`event`。
- 不要给 `request_id`、`code`、`trade_date` 建标签；否则索引膨胀。
- Alloy 只采集 JSONL 文件，文本日志留在本地；避免重复入库。

### 6.6 数据可观测性

#### 6.6.1 复用现有口径

- `check_freshness()` 已经处理“交易日、15:30 前不算落后、周末/节假日”的语义（[app/data/freshness.py:129](../app/data/freshness.py#L129)）。监控必须复用它，禁止另写一套 `today - max(trade_date)`。
- `sync_state.retry_count/last_error/last_success_at` 是数据源健康的事实源；不要用日志条数猜。
- `check_data_quality()` 的重复/异常价格/缺失交易日/净值缺口，做成**每日/每周**任务，不做实时 scrape。
- `NewsReport.sources_ok/sources_failed`、`SyncReport.failed` 直接进任务台账 `detail`。

#### 6.6.2 数据质量任务

新增 `job_data_quality_snapshot`（建议每周六或每天 03:00 低峰）：

- 运行 `check_data_quality(recent_days=90)`，把结果写入 `ops_job_run.detail`，并更新指标：
  - `afc_data_quality_issues{kind=...}`，`kind` 取值为 `duplicates` / `bad_prices` / `gaps` / `stale_nav`
  - `afc_data_quality_last_run_timestamp_seconds`
- 同时检查：
  - `trade_calendar` 覆盖到今年年底（否则新鲜度会算错）；
  - `universe` 快照日期是否过旧；
  - `sim_equity` 每个账户的水位；
  - `news_items` 当日条数；
  - `fund_profile.fetched_at` 过旧的基金数量。
- 结果展示在体检页和数据质量看板；严重问题（重复/异常价格 > 0）发 P2。

#### 6.6.3 交易日程感知

- 应用导出 `afc_trading_day`（今天是否交易日）和 `afc_expected_running`（是否在 `ops.alerts.expected_window` 内）。
- 非交易日：不告警“流水线未完成”；但仍告警“服务不可用”（如果期望运行）。
- 交易日 09:00 前：不告警“今日数据未到”；使用 `expected_trade_date` 的语义。
- 节假日：以 `trade_calendar` 为准，不用简单周一至周五。
- 日历本身过期：`afc_trade_calendar_coverage_days` 告警，避免“日历没数据 → 天天以为休市”。

### 6.7 追踪（P3，可选）

只有出现“页面慢/同步慢/LLM 慢，日志看不出是哪一段”时再上。

- OpenTelemetry Python + FastAPI/SQLAlchemy/httpx/requests instrumentation。
- Alloy 接收 OTLP HTTP，转发 Tempo；Grafana 查 Tempo。
- 采样：`ParentBased(TraceIdRatioBased(0.2))`，错误强制采样；调度器任务根 span 强制采样。
- Span 属性：`afc.job_id`、`afc.run_id`、`afc.source`、`afc.llm.task`、`afc.code`（仅追踪，不进指标）、`http.route`。
- 典型用途：
  - 一次 `/api/plans` 请求里，DB 查询占多少、Python 计算占多少；
  - 一次行情同步里，哪个数据源、哪只股票最慢；
  - 一次 LLM 调用里，网络/排队/解析各占多少。
- Tempo 保留 7 天，本地文件存储；不要把完整 prompt 放进 span 属性。

### 6.8 应用内“系统体检”页

位置：SPA 系统组新增 `/ops`（或设置页新增“系统体检”Tab）。不依赖 Grafana，离线可用。

页面结构：

1. **总状态横幅**：`健康 / 降级 / 异常 / 未知`，一句话说明。
2. **检查卡片**（每张卡：状态、证据、操作）：
   - 数据库：可连、版本、迁移、连接池；
   - Web：`/livez`、最近重启时间；
   - 调度器：心跳年龄、下次任务时间；
   - 数据新鲜度：最新交易日、落后几天、等级；
   - 任务：最近 24 小时成功/失败/跳过；
   - 磁盘：日志/数据/备份目录剩余；
   - 备份：最近成功时间、大小；
   - 监控栈：Grafana/Prometheus/Loki 是否可达（可选，失败不影响总状态）。
3. **最近任务表**：时间、任务、状态、耗时、重试、错误摘要；点开看 `detail`。
4. **数据源健康**：每个源最近成功、连续失败、失败原因（来自 `sync_state`/`news`）。
5. **快捷操作**：
   - 复制诊断信息（脱敏后的版本/检查结果/最近错误）；
   - “启动调度器”（调用 `afc ops start-scheduler` 或提示命令）；
   - “打开 Grafana / 日志查询”（仅 L1 安装时显示）。
6. **不做的**：不嵌入 Grafana iframe（认证/跨域/主题问题多）；不显示完整堆栈；不显示密钥/DSN。

API 契约见附录 C。

---

## 7. SLI / SLO

> 初始目标按个人单机场景设定，实施 4 周后根据基线调整。不要一开始就追求 99.99%。

| 编号 | SLI | 定义 | 目标 | 窗口 | 错误预算 / 动作 |
|---|---|---|---|---|---|
| SLO-1 | 收盘流水线完成率 | 交易日 `daily_report` 在期望完成时间前成功 | ≥ 95% 交易日 | 每月 | 约 1 个交易日；超出则冻结新功能，先修流水线 |
| SLO-2 | 数据新鲜度 | 期望运行窗口内 `lag_trading_days <= 1` | ≥ 99% 检查点 | 每月 | 约 1%；`lag >= 2` 立即 P1 |
| SLO-3 | 服务可用性 | 期望窗口内 blackbox 探活成功 | ≥ 99% | 每月 | 约 38 分钟（按每日 3 小时窗口）；停服 P1 |
| SLO-4 | 任务成功率 | 非跳过任务中 success 占比 | ≥ 98% | 每月 | 连续 2 次失败升级 P1 |
| SLO-5 | API 延迟 | 非 SSE 只读 API p95 | < 500 ms | 7 天 | 持续 15 分钟 P2 |
| SLO-6 | API 错误率 | 5xx / 总请求 | < 1% | 7 天 | 持续 10 分钟 P2 |
| SLO-7 | 备份可恢复 | 每日备份成功 + 每月恢复演练 | 100% | 每月 | 连续 2 天失败 P1 |
| SLO-8 | 静默失败 | 失败但没有台账/告警的任务数 | 0 | 每月 | 任何一次都算事故复盘 |

PromQL 示例：

```promql
# SLO-2 数据新鲜度（在期望运行窗口内）
afc_expected_running == 1
and on()
afc_data_freshness_lag_trading_days > 1

# SLO-4 任务成功率（30 天）
sum(rate(afc_job_runs_total{status="success"}[30d]))
/
clamp_min(sum(rate(afc_job_runs_total{status=~"success|failed|partial"}[30d])), 0.001)

# SLO-5 API p95（排除 SSE）
histogram_quantile(
  0.95,
  sum by (le) (rate(afc_http_request_duration_seconds_bucket{route!="/api/events"}[5m]))
)

# SLO-6 5xx 比例
sum(rate(afc_http_requests_total{status=~"5.."}[5m]))
/
clamp_min(sum(rate(afc_http_requests_total[5m])), 0.001)
```

SLO 使用原则：

- SLO 是“是否值得继续加功能”的信号，不是 KPI；个人项目可以用它约束自己，不要用它制造焦虑。
- 错误预算耗尽时，优先修数据管道和告警准确性，不先做漂亮面板。
- 每月复盘一次：哪些告警是噪声、哪些故障没被发现、哪些 SLO 不切实际。

---

## 8. 告警设计

### 8.1 原则

1. **可行动**：每条告警都要有明确的下一步（runbook），否则删掉或降级为看板。
2. **少而准**：第一版只上 8～10 条；先跑两周，再逐步增加。
3. **交易日感知**：非交易日、非期望窗口不报“数据未更新”。
4. **抑制与分组**：Web 挂了，不再报“数据旧”“API 错误率高”；PG 挂了，不再报依赖它的任务失败。
5. **分级**：P1 立即通知；P2 工作时间内通知；P3 只看板/日报。
6. **可静默**：维护/重装/长时间关机前，设置带过期时间的 silence，不允许永久静默。
7. **谁监控监控**：独立看门狗不依赖 Prometheus/Alertmanager/Grafana。

### 8.2 分级与路由

| 级别 | 含义 | 通知方式 | 重复 | 例子 |
|---|---|---|---|---|
| P1 | 需要立刻处理；数据/服务不可用 | ntfy 高优先级 + 桌面弹窗；手机（局域网） | 1 小时 | Web 挂、调度器挂、PG 挂、数据落后 ≥2 天、流水线未完成、备份连续失败 |
| P2 | 需要当天处理；功能降级 | ntfy 普通 + 桌面 | 4 小时 | 单任务失败、数据源失败率高、API 5xx、磁盘 85%、LLM 预算 80% |
| P3 | 观察/趋势；不影响当天 | ntfy 低优先级 / 看板 | 24 小时 | 磁盘 80%、日志错误突增、单个 exporter down、非关键任务慢 |

路由：

```text
Prometheus rules → Alertmanager
  → group_by: [alertname, service]
  → 抑制规则（WebDown 抑制同 service 的 P2/P3；PGDown 抑制依赖告警）
  → 路由到告警桥（127.0.0.1:8090）
  → 告警桥转 ntfy（topic/priority/tags）
  → 桌面/手机
```

### 8.3 告警目录（第一版）

| 告警 | 条件（简写） | for | 级别 | 人应该做什么 |
|---|---|---|---|---|
| `AfcWebDown` | 期望窗口内，`probe_success{instance=~".*8848.*"} == 0` | 3m | P1 | 看 `launch.log`/`server.log`、端口、PG、磁盘；重启 Web |
| `AfcSchedulerDown` | 期望窗口内，探活失败或 `afc_scheduler_up == 0`（心跳 > 90s） | 2m | P1 | 启动调度器；看 `logs/error_*`；确认不是关机 |
| `AfcPostgresDown` | `pg_up == 0` | 1m | P1 | 看 Windows 服务、磁盘、PG 日志；恢复后再看数据水位 |
| `AfcPipelineStageOverdue` | `afc_trading_day == 1`、当前时间已过 `afc_job_expected_success_timestamp_seconds`，且 `afc_job_last_success_timestamp_seconds` 小于该期望时间 | 5m | P1 | 看对应 job 的台账/日志；手动 `afc scheduler --once` 或单任务补跑 |
| `AfcDataStale` | `afc_data_freshness_lag_trading_days >= 2` 且在期望窗口 | 5m | P1 | 看同步失败原因/数据源；不要急着改策略 |
| `AfcJobFailed` | `increase(afc_job_failures_total[10m]) > 0` | 1m | P1/P2 | 看 `error_type`、`detail`；重试前确认幂等 |
| `AfcDataSourceFailureRate` | 某源失败/空返回率 > 50% 且请求数 > 0 | 10m | P2 | 切换源优先级、降低频率、检查网络/代理 |
| `AfcApiErrorRate` | 5xx 比例 > 2% | 10m | P2 | 看日志 `http.request_failed`、最近部署、DB |
| `AfcApiLatency` | p95 > 2s | 15m | P2 | 看慢查询、缓存、外部源/LLM |
| `AfcDeepenStalled` | `afc_deepen_running == 1` 且 15m 无心跳 | 5m | P2 | 看进度/网络；必要时停止并重跑（幂等） |
| `AfcDiskLow` | C/D 盘使用率 > 90% | 10m | P2 | 清日志/旧备份/调整保留；不要删 PG 数据 |
| `AfcBackupStale` | 最近备份 > 36h | 5m | P1 | 手动备份；查磁盘/权限/pg_dump 版本 |
| `AfcLLMBudget` | 日花费 > 80% 预算 | 5m | P2 | 检查是否重复抽取/重放；不盲目提高上限 |
| `AfcDataQualityIssue` | `afc_data_quality_issues{kind="duplicates"} > 0` 或 `afc_data_quality_issues{kind="bad_prices"} > 0` | 1h | P2 | 看数据质量明细；确认是否数据源异常；必要时重同步 |
| `AfcLogErrorSpike` | ERROR 日志 > 20 条/分钟 | 10m | P3 | 看 Loki/error 日志；确认是否同一错误刷屏 |
| `AfcMonitoringTargetDown` | 非关键 exporter/Prometheus 自身 target down | 5m | P3 | 重启对应组件；看门狗会兜底 |
| `AfcTradeCalendarStale` | `afc_trade_calendar_coverage_days < 90` | 1h | P2 | 更新交易日历；否则新鲜度判断会错 |

### 8.4 规则示例

```yaml
groups:
  - name: afc-pipeline
    rules:
      - alert: AfcPipelineStageOverdue
        expr: |
          afc_trading_day == 1
          and on()
          afc_job_last_success_timestamp_seconds
            < afc_job_expected_success_timestamp_seconds
          and on(job)
          time() > afc_job_expected_success_timestamp_seconds
        for: 5m
        labels:
          severity: P1
          service: afc-scheduler
        annotations:
          summary: "任务 {{ $labels.job }} 未在预期时间完成"
          description: "请查看任务台账与 logs/error_*.log，确认是否数据源失败或调度器未运行。"
          runbook_url: "docs/ops-runbook.md#pipeline-overdue"

      - alert: AfcDataStale
        expr: |
          afc_expected_running == 1
          and on()
          afc_data_freshness_lag_trading_days >= 2
        for: 5m
        labels:
          severity: P1
          service: afc-data
        annotations:
          summary: "行情数据已落后 {{ $value }} 个交易日"
          description: "所有信号与计划都建立在这批旧数据上。先查同步任务，不要先改策略。"
          runbook_url: "docs/ops-runbook.md#data-stale"
```

### 8.5 Alertmanager 示例

```yaml
route:
  receiver: ntfy-bridge
  group_by: [alertname, service]
  group_wait: 30s
  group_interval: 5m
  repeat_interval: 4h
  routes:
    - matchers: [severity="P1"]
      receiver: ntfy-bridge-urgent
      repeat_interval: 1h
    - matchers: [severity="P3"]
      receiver: ntfy-bridge-low
      repeat_interval: 24h
      mute_time_intervals: [night]
    - matchers: [severity="P2"]
      receiver: ntfy-bridge
      repeat_interval: 4h
      mute_time_intervals: [night]

inhibit_rules:
  - source_matchers: [alertname="AfcWebDown"]
    target_matchers: [severity=~"P2|P3", service="afc-web"]
    equal: [service]
  - source_matchers: [alertname="AfcPostgresDown"]
    target_matchers: [severity=~"P2|P3"]
  - source_matchers: [alertname="AfcPostgresDown"]
    target_matchers: [alertname=~"AfcSchedulerDown|AfcDataStale"]
  - source_matchers: [alertname="AfcSchedulerDown"]
    target_matchers: [alertname=~"AfcPipelineStageOverdue|AfcJobFailed"]

time_intervals:
  - name: night
    time_intervals:
      - weekdays: [monday, tuesday, wednesday, thursday, friday, saturday, sunday]
        times:
          - start_time: "23:00"
            end_time: "07:00"

receivers:
  - name: ntfy-bridge
    webhook_configs:
      - url: http://127.0.0.1:8090/alertmanager
        send_resolved: true
  - name: ntfy-bridge-urgent
    webhook_configs:
      - url: http://127.0.0.1:8090/alertmanager?priority=5
        send_resolved: true
  - name: ntfy-bridge-low
    webhook_configs:
      - url: http://127.0.0.1:8090/alertmanager?priority=3
        send_resolved: true
```

告警桥（约 50～100 行 FastAPI 服务）：

- 接收 Alertmanager webhook JSON；
- 取 `status`、`alerts[].labels.alertname/severity/service`、`annotations.summary/runbook_url`；
- 生成标题 `[P1] AfcWebDown` 和正文（含实例、摘要、恢复状态、看板链接）；
- POST 到 ntfy：`http://127.0.0.1:8080/afc-alerts`，带 `Title`、`Priority`、`Tags`、`Click`；
- 失败时写本地日志并返回 5xx，让 Alertmanager 重试；
- 可选：同时调用 Apprise 发邮件/桌面通知；可选：写 Windows 事件日志。

### 8.6 降噪

- 第一版只上 P1/P2 核心 10 条；P3 先放看板，观察两周再决定是否通知。
- 所有规则先 `for` 一段时间，避免瞬时抖动。
- 使用 `keep_firing_for`（Prometheus 3.x）避免边界抖动反复触发/恢复。
- 同一根因只报一次：Web 挂 → 抑制数据/API 告警；PG 挂 → 抑制依赖告警；调度器挂 → 抑制流水线告警。
- 维护窗口用 silence，必须设置过期时间；到期自动恢复。
- 每月统计：告警总数、误报数、平均确认时间；误报 > 20% 的规则重写或删除。
- 告警内容必须包含：是什么、影响什么、先看哪里、怎么恢复、runbook 链接；不要只写“任务失败”。

### 8.7 谁监控监控（watchdog）

独立脚本 `scripts/ops_watchdog.py`，由 Windows 任务计划每 5 分钟运行一次，不依赖 Docker/Prometheus/Alertmanager：

检查项：

- `http://127.0.0.1:8848/livez`、`/readyz`；
- `http://127.0.0.1:8849/healthz`（或 DB 心跳）；
- `http://127.0.0.1:9090/-/healthy`；
- `http://127.0.0.1:9093/-/healthy`；
- `http://127.0.0.1:3000/api/health`；
- `/api/freshness` 的 `lag_trading_days`；
- 关键目录磁盘剩余；
- 最近备份时间（读 `ops_job_run` 或标记文件）。

Web/Scheduler/新数据的检查受 `ops.alerts.expected_window` 约束，避免半夜关机时误报；PG 服务、磁盘、备份、监控栈自身可 24 小时检查。如果你希望 24 小时都监控 Web，把 expected_window 设为 `00:00-23:59`，但要接受“关机即告警”。

行为：

- 状态变化时发 ntfy（正常→异常、异常→恢复），避免每 5 分钟刷屏；
- 状态写入 `logs/ops_watchdog_state.json`，带时间戳和指纹；
- 自己失败时写 `logs/ops_watchdog.log`，下次运行继续；
- 提供 `--dry-run` 和 `--once`，便于测试；
- 如果整台机器关机，watchdog 也停；这是单机方案的固有限制，不引入外部 SaaS 来“监控关机”。

---

## 9. 看板设计

| 看板 | 主要数据源 | 内容 | 面向 |
|---|---|---|---|
| **D1 AFC 总览** | Prometheus + PG | 总状态、SLO、流水线时间线（15:30→16:45）、数据新鲜度、最近任务、磁盘/备份、活跃告警、关键业务数字 | 每天打开的第一屏 |
| **D2 数据管道** | PG（`ops_job_run`/`sync_state`/`llm_call`）+ Prometheus | 任务甘特/耗时/成败、重试、标的数、失败源、数据源成功率、新闻条数、事件抽取、因子样本 | 排查“为什么数据没更新” |
| **D3 服务性能** | Prometheus | QPS、p50/p95/p99、5xx、SSE 连接数、DB 连接池、慢查询、缓存命中率 | 排查页面慢/报错 |
| **D4 主机与 PG** | windows_exporter + postgres_exporter | CPU/内存/磁盘/网络、PG 连接数/缓存命中/DB 大小/长事务/锁等待/慢 SQL | 排查资源与数据库 |
| **D5 日志** | Loki | ERROR 趋势、按 event/job 聚合、数据源失败、慢任务、最近异常 | 定位具体错误 |
| **D6 业务上下文** | PG 只读视图 | 总资产、仓位、回撤、市场温度、计划条数、模拟仓权益曲线 | 看运维对业务的影响，不做告警主依据 |

设计要点：

- 看板全部用 **provisioning**（JSON + YAML）放入仓库，不在 UI 里手改；`ops/grafana/dashboards/*.json`。
- 统一时区 `Asia/Shanghai`，统一刷新 30s（D1/D3/D4），D2 1m，D5 手动/1m。
- 变量：`instance`、`job`、`source`、`account`；不要做 `code` 变量（高基数）。
- D1 顶部固定“数据新鲜度”和“流水线是否完成”，与页面横幅口径一致。
- D2 的“任务时间线”用 PG 的 `started_at/finished_at` 画甘特图；这是 Prometheus 指标做不到的。
- D3 的 p95 排除 SSE 和 `/metrics`；否则长连接会污染。
- D5 提供保存的 LogQL 查询：`job.failed`、`sync.source_failed`、`http.request_failed`、`llm.call`、`backup.*`。
- 所有面板加单位、阈值线、链接到 runbook；不要做 3D 饼图/仪表盘堆砌。

---

## 10. 部署与运维

### 10.1 目录结构

```text
ops/
  compose.yaml                 # L1 标准栈（Docker）
  .env.example                 # 端口/密码/路径模板（不含真实密钥）
  prometheus/
    prometheus.yml
    rules/afc.yml
    tests/afc_rules_test.yml   # promtool 单测
  alertmanager/
    alertmanager.yml
  alert-bridge/
    bridge.py                  # Alertmanager → ntfy
  grafana/
    provisioning/datasources/afc.yaml
    provisioning/dashboards/afc.yaml
    provisioning/alerting/     # 可选（若用 Grafana 告警）
    dashboards/*.json
  loki/
    loki-config.yml
  alloy/
    config.alloy
  ntfy/
    server.yml
  native/
    winsw/afc-web.xml
    winsw/afc-scheduler.xml
    winsw/afc-prometheus.xml
    winsw/afc-grafana.xml
    install-services.ps1
  scripts/
    backup.ps1
    ops_watchdog.py
  data/                        # 运行时数据，gitignore
  images/                      # 离线镜像 tar，gitignore
  README.md
```

`.gitignore` 增加：

```text
ops/data/
ops/images/
ops/**/.env
ops/**/secrets/
```

### 10.2 启动与进程监督

推荐两种部署方式：

**A. Docker Compose（监控栈）+ 原生进程（AFC/exporters）**

- AFC Web、AFC Scheduler、windows_exporter、postgres_exporter 用 WinSW 包成 Windows 服务；
- Prometheus/Grafana/Loki/Alloy/Alertmanager/ntfy 用 Docker Compose，`restart: unless-stopped`；
- Alloy 挂载 `D:\code\investment\logs:/logs:ro`；
- 所有端口映射到 `127.0.0.1`；
- **windows_exporter 必须在宿主机运行**（容器拿不到 Windows 性能计数器）；postgres_exporter 也建议原生运行，避免 Docker 网段连 PG 的 `pg_hba` 配置问题。如果 Grafana 在容器里查 PG，需要放行 Docker 网段或改用 `host.docker.internal` 并配置 `pg_hba.conf`；
- Docker Desktop 需要开机自启；若不希望 Docker 常驻，改用 B。

**B. 全原生（无 Docker）**

- 所有组件用官方 Windows 二进制 + WinSW；
- 适合不想装 Docker Desktop / 内存紧张的机器；
- 升级需要手动替换二进制，但依赖最少。

**启动顺序**：

```text
PostgreSQL（Windows 服务，自动）
  → AFC Scheduler（WinSW，依赖 PG）
  → AFC Web（WinSW，依赖 PG）
  → exporters（WinSW）
  → Prometheus / Alertmanager / Loki / Alloy / ntfy / Grafana（Compose 或 WinSW）
  → ops_watchdog（任务计划，每 5 分钟）
```

**WinSW 要点**：

- `<onfailure action="restart" delay="10 sec"/>`，避免进程崩溃后不再启动；
- `<logpath>` 指到 `ops/data/logs`，`<log mode="roll-by-size">`；
- Web/Scheduler 的 `<env>` 注入 `AFC_DATABASE__PASSWORD` 等密钥（不要写进 XML 明文；用 Windows 服务账户环境或凭据管理器）；
- `<depend>` 声明 PostgreSQL 服务依赖；
- 安装/卸载脚本 `ops/native/install-services.ps1` 需要管理员权限，执行前打印将要做的变更。

**`launch.py` 的改造**：

- 保留现有“双击启动 Web”的体验；
- 增加“如果 `schedule.enabled=true` 且调度器心跳不存在，启动调度器”逻辑（可配置 `ops.start_scheduler_with_web`）；
- stale 检测增加“Web 新、调度器旧/不在”的提示；
- 页面顶栏/体检页显示调度器状态，避免“Web 正常 = 一切正常”的错觉。

### 10.3 配置

在 `config.yaml` 增加（默认值即推荐值）：

```yaml
ops:
  enabled: true
  profile: "standard"          # minimal | standard | compact
  metrics:
    enabled: true
    path: "/metrics"
    cache_seconds: 30
    token: ""                  # 仅当 web.host 非 127.0.0.1 时建议设置
  jobs:
    retention_days: 180
    stale_running_hours: 6
  heartbeat_seconds: 30
  logs:
    json: true
    retention_days: 14
    redact: true
  alerts:
    expected_window: ["15:20", "18:30"]
    grace_minutes: 15
    channel: "ntfy"
    ntfy_url: "http://127.0.0.1:8080"
    ntfy_topic: "afc-alerts"
  backup:
    enabled: true
    dir: "D:/afc-backups"
    keep_daily: 7
    keep_weekly: 4
  start_scheduler_with_web: true
```

环境变量覆盖示例：

```powershell
$env:AFC_OPS__ALERTS__NTFY_URL="http://127.0.0.1:8080"
$env:AFC_OPS__BACKUP__DIR="E:/afc-backups"
```

注意：

- `ops.metrics.token` 为空且 `web.host=127.0.0.1` 时，`/metrics` 不鉴权；这是可接受的本地边界。
- 不要把 `ntfy` 的访问令牌、Grafana 管理员密码、PG 口令写进 `config.yaml`；用环境变量/服务账户/凭据管理器。
- `expected_window` 默认覆盖收盘处理；如果你经常晚上才开机，可放宽到 `["15:20","23:30"]`，但不要把窗口设成 24 小时，否则“关机”也会被告警。

### 10.4 保留与容量

| 数据 | 位置 | 保留 | 清理方式 | 预估 |
|---|---|---|---|---|
| 应用文本日志 | `logs/app_*.log` | 30 天 | loguru 自动 | 100 MB 内 |
| 错误文本日志 | `logs/error_*.log` | 90 天 | loguru 自动 | 50 MB 内 |
| JSONL 日志 | `logs/app_json_*.log` | 14 天 | loguru 自动 | 100 MB 内 |
| server/launch | `logs/server.log` | 2 MB × 2 | launch.py 轮转 | 4 MB |
| 任务台账 | `ops_job_run` | 180 天 | 每周 DELETE | < 50 MB |
| Prometheus | `ops/data/prometheus` | 30 天 / 5 GB | 启动参数 | 200～500 MB |
| Loki | `ops/data/loki` | 14 天 | compactor | 100～300 MB |
| Tempo | `ops/data/tempo` | 7 天 | compactor | 100～300 MB |
| Grafana | `ops/data/grafana` | 不清理 | 备份 | < 100 MB |
| 备份 | `D:/afc-backups` | 7 日 + 4 周 | 脚本 | 取决于库大小 |
| 补深/模拟仓备份 | `data/*.json` | 手动 | 脚本 | 现有 5 MB 级 |

容量规则：

- 为监控数据单独预留 5～10 GB；不要和 PostgreSQL 数据目录抢同一块盘。
- 磁盘 80% 警告、85% P2、90% P1；先清日志/旧备份/缩短保留，不要删 PG 数据。
- 每月检查一次 `ops_job_run` 行数、Prometheus `prometheus_tsdb_head_series`、Loki 磁盘；发现异常增长先查标签基数。
- 日志量突然翻倍通常意味着某个失败在刷屏；先修问题，不要只调大保留。

### 10.5 备份与恢复

**备份对象**：

1. PostgreSQL 业务库（最重要）：`pg_dump -Fc`。
2. `config.yaml` + `.env`（密钥放密码管理器，备份中加密）。
3. Grafana 配置/看板（看板在仓库；`grafana.db` 可选）。
4. 监控规则/Alertmanager 配置（在仓库，无需单独备份）。
5. `ops_job_run` 可选（运维历史，价值低于业务数据）。

**每日备份**：

```powershell
# 伪代码，实际脚本带错误处理/日志/台账
pg_dump -Fc -f "D:/afc-backups/afc_$(Get-Date -Format yyyyMMdd).dump" ashare_fund
pg_restore --list "D:/afc-backups/afc_$(Get-Date -Format yyyyMMdd).dump" > $null
```

- 成功/失败写 `ops_job_run(job_id='backup')`，导出 `afc_backup_last_success_timestamp_seconds`。
- 保留 7 个日备 + 4 个周备；周备复制到第二块盘/移动硬盘（BitLocker 加密）。
- 不默认上传云盘；如果必须，先加密并评估隐私。

**每月恢复演练**：

1. 创建 `ashare_fund_restore_test`；
2. `pg_restore -d ashare_fund_restore_test ...`；
3. 跑 `afc doctor`/关键查询（表行数、最新交易日、模拟仓权益）；
4. 记录耗时与问题；
5. 删除测试库。

**恢复真实库**：停 Web/Scheduler → 备份当前库 → 恢复到新库 → 校验 → 切换连接 → 启动 → 看 freshness/任务。不要直接覆盖唯一副本。

### 10.6 安全

| 项 | 要求 |
|---|---|
| 绑定 | 所有监控端口只绑 `127.0.0.1`；Docker 映射写 `127.0.0.1:host:container` |
| 防火墙 | 不为 3000/9090/3100/8080 等开放入站 |
| Grafana | 强管理员密码；禁止匿名；禁止注册；关闭 analytics/update check；不装来源不明插件 |
| Prometheus | 不开 `--web.enable-lifecycle` 给外部；不配 remote_write；不暴露到 LAN |
| PostgreSQL | 监控用户 `afc_monitor` 仅 `pg_monitor`；Grafana 用户 `afc_grafana` 只读视图；不用超级用户 |
| DSN/密钥 | 只从环境变量/服务账户读取；日志脱敏；不写进 Git、Grafana JSON、Prometheus 配置 |
| 日志 | 目录 ACL 限制；不记录请求体/Cookie/LLM 提示词；保留期到即删 |
| 指标 | 无股票代码/请求 ID/错误消息标签；业务金额只在本地 |
| ntfy | 仅回环；若手机经 LAN 访问，启用 auth + TLS/VPN；不使用公共 ntfy.sh 发持仓相关告警 |
| 供应链 | 固定版本/校验和；升级前读 release notes；不从不明镜像源拉取 |
| 遥测 | 关闭 Grafana/Loki/ntfy/Uptime Kuma 的云功能与使用统计 |

### 10.7 升级与离线

- 每月或每季度升级一次；安全修复例外。
- 升级前：备份 PG；导出当前配置；记录版本；在测试端口验证。
- Docker：`ops/versions.env` 固定 tag/digest；`docker compose pull`；`docker compose up -d`；`promtool check rules`；烟测。
- 原生：保留上一版二进制目录；替换后重启服务；失败回滚。
- 离线：在联网机器 `docker save` 所有镜像到 `ops/images/`；原生二进制 + SHA256 放 `ops/bin/`；目标机 `docker load`/解压；不依赖 CDN。
- Grafana 插件：默认不装；需要时提前下载并校验。

### 10.8 Runbook 索引（摘要）

| 症状 | 首查 | 处置 |
|---|---|---|
| 页面打不开 | `logs/launch.log`、`logs/server.log`、8848 端口、PG 服务、磁盘 | 重启 Web；修 PG/磁盘；不要反复双击 |
| 数据没更新 | `/api/freshness`、调度器心跳、`ops_job_run`、`sync_state`、数据源日志 | 启动调度器/单任务补跑；切换数据源；网络/代理 |
| 任务失败 | 台账 `error_type/detail`、`logs/error_*`、对应 job 日志 | 确认幂等后重试；修根因；不要直接改库 |
| PG 连不上 | Windows 服务、连接数、磁盘、PG 日志 | 重启服务；释放连接；恢复备份（最后手段） |
| 磁盘满 | 日志/旧备份/Prometheus/Loki/PG WAL | 清可清理项；缩短保留；扩盘 |
| 告警风暴 | Alertmanager、抑制规则、根因 | 先 silence 带过期；修根因；重写规则 |
| 监控自身挂了 | watchdog 日志、`docker ps`、端口、配置 | 重启组件；看门狗会通知；不要同时重启全部 |
| 备份失败 | 磁盘、权限、`pg_dump` 版本、库连接 | 手动跑一次；修权限；验证 `pg_restore --list` |
| 数据源限流/被封 | 失败率、`sync_state.retry_count`、源日志 | 降频/切换源/等待；不要绕过限流 |
| 时钟/时区异常 | Windows Time 服务、Grafana 时区、交易日历 | 同步时间；核对 `Asia/Shanghai`；更新日历 |

完整 runbook 建议在实施 P1 时落成 `docs/ops-runbook.md`，每条包含命令、预期输出、回滚步骤。

---

## 11. 实施计划

### P0：应用内建可观测层（2～3 天）

**改动文件（建议）**

| 文件 | 改动 |
|---|---|
| `app/config.py` | 新增 `OpsSettings`，接入 `AppSettings`；环境变量前缀 `AFC_OPS__` |
| `config.example.yaml` / `config.yaml` | 新增 `ops:` 段 |
| `app/models.py` | `ops_job_run`、`ops_heartbeat` 表定义；加入 `ALL_TABLES` |
| `migrations/017_ops_observability.sql` | 新增 DDL |
| `app/ops/context.py` | `request_id`/`job_id`/`run_id` contextvar；loguru patch |
| `app/ops/metrics.py` | Prometheus registry、HTTP/DB/pool/SSE/cache 指标、后台刷新 |
| `app/ops/ledger.py` | 任务台账开始/结束/重试/恢复、心跳 upsert |
| `app/ops/health.py` | `/livez`、`/readyz`、综合体检计算 |
| `app/ops/redact.py` | 日志脱敏过滤器 |
| `app/utils/logger.py` | JSONL sink、context 字段、脱敏、保留期 |
| `app/scheduler/jobs.py` | 任务包装器写台账；`_guarded` 失败分类；心跳线程；missed/max_instances 监听；expected 时间 |
| `app/web/app.py` | 中间件、`/metrics`、`/livez`、`/readyz`、`/api/ops/*` |
| `app/web/api_ops.py` | `status`、`jobs`、`checks` 只读 API |
| `app/data/sources/base.py` | 数据源请求/耗时/行数/失败指标 |
| `app/llm/gateway.py` | LLM 调用/成本/延迟/降级指标 |
| `app/web/events.py` | SSE 连接/事件指标 |
| `app/web/jobs.py` | 补深任务指标/心跳（复用状态文件） |
| `web/src/pages/Ops.tsx` + 路由/导航 | 系统体检页 |
| `tests/test_ops_*.py` | 指标、台账、健康、脱敏、日志 schema 测试 |

**P0 验收**

- 不装 Prometheus/Grafana，打开 `/api/ops/status` 能看到 DB/调度器/新鲜度/任务/磁盘检查。
- 手动停调度器，体检页 90 秒内显示“调度器心跳陈旧”，Web 仍正常。
- 手动让任务失败（测试注入），`ops_job_run` 有 `failed` 行，`error_type/detail` 可读，日志有 `job.failed`。
- `/metrics` 能被 `curl --noproxy '*'` 抓取，p95 < 100ms，指标条数 < 5,000。
- 日志中不含口令/API Key/DSN 明文（测试覆盖）。
- 全量 pytest/ruff 通过；现有功能无回归。

### P1：标准监控栈 + 告警（2～3 天）

**交付**

- `ops/compose.yaml`（或 native WinSW）跑通 Prometheus/Grafana/Loki/Alloy/Alertmanager/ntfy；
- windows_exporter/postgres_exporter/blackbox_exporter；
- `ops/prometheus/rules/afc.yml` 第一版 10 条告警；
- `ops/alertmanager/alertmanager.yml` + 告警桥 + ntfy topic；
- `ops/grafana/dashboards/` D1/D2/D3/D4 初版；
- `ops/scripts/ops_watchdog.py` + 任务计划；
- `afc ops` CLI（`up/down/status/doctor/backup`）与 WinSW 服务；
- `launch.py` 启动调度器/心跳提示。

**P1 验收**

- 停 Web：3 分钟内 ntfy 收到 `AfcWebDown`；恢复后收到 resolved。
- 停调度器：3 分钟内 `AfcSchedulerDown`；体检页同步变红。
- 停 PG：1 分钟内 `AfcPostgresDown`；Web `/readyz` 503；恢复后自动恢复。
- 模拟任务失败：`AfcJobFailed` 通知带 job/error 摘要。
- 关掉 Prometheus：watchdog 5 分钟内直接发 ntfy，不依赖 Alertmanager。
- Grafana 看板离线可打开，D1 能看到流水线时间线和数据新鲜度。
- 重启机器后：PG→调度器→Web→监控栈按顺序起来，看板 targets 全绿。

### P2：日志、PG 深度、备份、保留（2～3 天）

- Alloy → Loki 日志检索；D5 日志看板；3 条日志告警。
- postgres_exporter + `pg_stat_statements`；D4 慢 SQL/连接/锁/DB 大小。
- `afc ops backup` / 每日任务 / 恢复演练；`AfcBackupStale`。
- 保留策略、清理任务、磁盘告警调优。
- Grafana PostgreSQL 只读数据源 + 视图（`ops_v_job_run`、`ops_v_llm_daily`、`ops_v_sim_equity`）。
- 完整 `docs/ops-runbook.md`。

### P3：追踪与可选组件（3～5 天）

- OTel Python 接入 FastAPI/SQLAlchemy/httpx/requests；Alloy → Tempo；Grafana 追踪面板。
- 可选 Uptime Kuma 状态页（只做展示，不做主告警）。
- 可选 GlitchTip（前端/后端异常聚合）。
- 可选 OpenObserve 紧凑档验证（与标准栈二选一，不并行跑两套）。
- SLO 基线复盘、告警降噪、月度运维报告。

**不要做的事**：P0 没稳定就上 Loki/Tempo；为了“看起来专业”加一堆无行动告警；把监控数据放到公网；让监控栈成为主程序的启动依赖。

---

## 12. 验收清单

### 可观测性

- [ ] `/metrics` 可抓取，指标命名/单位/标签符合规范，条数 < 5,000。
- [ ] HTTP、DB 连接池、任务、数据源、LLM、SSE、缓存、备份、补深均有指标。
- [ ] 每个定时任务都有 `ops_job_run` 记录，状态语义正确（含 skipped/partial）。
- [ ] 进程崩溃/关机留下的 `running` 行会在启动时标记 `abandoned`。
- [ ] `request_id` 出现在响应头和该请求的所有日志中。
- [ ] `job_id/run_id` 出现在任务日志和台账中。
- [ ] JSONL 日志可被 Alloy 解析，Loki 标签基数可控。
- [ ] 日志脱敏测试通过：无口令、API Key、DSN、Cookie、LLM prompt。
- [ ] `/livez` 不依赖 DB；`/readyz` 正确区分 DB 不可用与数据陈旧。
- [ ] 调度器心跳在 90 秒内可见，停调度器后 10 分钟内告警。

### 告警与看板

- [ ] P1 告警在 5 分钟内到达 ntfy，恢复通知正常。
- [ ] Web 挂时，数据/任务类 P2/P3 被抑制，不刷屏。
- [ ] 非交易日不会误报“流水线未完成”。
- [ ] 数据滞后 ≥2 天会 P1，且告警文案明确“旧数据”影响。
- [ ] 每条告警有 runbook 链接和明确动作。
- [ ] D1/D2/D3/D4 看板能在断网环境打开，数据源全部本地。
- [ ] 告警规则有 `promtool test rules` 单测，覆盖交易日/非交易日/边界。
- [ ] 每月告警误报率可统计（目标 < 20%）。

### 运维与安全

- [ ] 所有监控端口仅回环；`netstat` 检查无 `0.0.0.0` 暴露。
- [ ] Grafana 匿名/注册/遥测关闭；管理员密码不在仓库。
- [ ] PG 监控用户/ Grafana 用户为最小权限，非超级用户。
- [ ] 每日备份成功、保留策略生效；至少完成一次恢复演练。
- [ ] 磁盘 80/85/90% 三级告警生效；保留策略不会撑爆磁盘。
- [ ] 重启机器后服务按顺序自动启动；watchdog 正常运行。
- [ ] 监控栈整体停机时，主程序仍可启动/使用。
- [ ] 升级/回滚流程演练过一次，版本固定，无 `latest`。
- [ ] 离线安装包/镜像可用，不依赖外网 CDN。

---

## 13. 风险与 ADR

### 13.1 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| Docker Desktop 常驻占内存/开机慢 | 监控栈拖慢开发 | 用原生 WinSW 方案；或只在需要时启动监控栈 |
| 监控栈自身故障 | 告警盲区 | 独立 watchdog；监控栈不阻塞主程序；定期演练 |
| 告警疲劳 | 用户忽略真正问题 | 第一版少而准；抑制/分组；每月复盘；删除无行动告警 |
| 指标高基数 | Prometheus 内存/磁盘爆 | 标签白名单；禁止股票代码/request_id；监控 series 数 |
| 日志含敏感数据 | 隐私泄漏 | 脱敏过滤器 + 测试；不记录 body/prompt；目录 ACL |
| 调度器未被启动 | 数据静默不更新 | 心跳 + 体检页 + 启动器改造 + 告警 |
| 日历过期 | 新鲜度判断错误 | 日历覆盖告警；定期更新 |
| 备份不可恢复 | 灾难性数据丢失 | 每月恢复演练；校验 `pg_restore --list`；异盘保存 |
| 磁盘被日志/指标撑满 | PG/系统不可用 | 保留上限 + 磁盘告警 + 监控数据独立盘 |
| Windows 关机/休眠 | 监控也停 | 单机固有限制；期望窗口 + 开机补全；不引入云 |
| AGPL 许可 | 分发修改版时有义务 | 本地个人使用；如需分发，评估合规 |
| 时区/时钟漂移 | 告警/交易日错位 | Windows Time 同步；Grafana 时区；指标用 UTC 存储 |
| 代理环境变量 | 本机探活失败 | 探活显式 no-proxy；文档注明 `curl --noproxy '*'` |
| `pg_stat_statements` 需重启 PG | 维护窗口 | 安排在非交易时段；先备份；确认扩展可用 |

### 13.2 ADR（架构决策记录）

| 编号 | 决策 | 理由 | 替代/放弃 |
|---|---|---|---|
| ADR-001 | 应用内建可观测层优先，监控栈可选 | 离线/零依赖约束；避免“没装监控就完全瞎” | 直接上 Prometheus |
| ADR-002 | 指标用 Prometheus exposition，日志用 JSONL | 标准、可迁移、工具多；后端可换 VictoriaMetrics/OpenObserve | 私有协议/仅数据库 |
| ADR-003 | 默认标准栈，紧凑档作为低资源替代 | 生态成熟 vs 资源/维护成本 | 只上 OpenObserve |
| ADR-004 | 调度器保持独立进程，用心跳/服务监督 | 与 Web 故障隔离；uvicorn reload 不适合内嵌调度 | 并入 Web lifespan |
| ADR-005 | 告警必须可行动 + 交易日感知 | 减少噪声；数据管道是核心风险 | 所有指标都告警 |
| ADR-006 | 所有监控端口仅回环，不上云 | 个人金融数据隐私/离线要求 | 云监控/SaaS |
| ADR-007 | 不使用 EOL/归档组件（Promtail/OnCall） | 避免无维护依赖 | 继续用旧组件 |
| ADR-008 | 任务台账与业务审计分离 | 台账可清理；业务事实不可篡改 | 用 `llm_call` 兼做运维 |
| ADR-009 | 业务明细用 Grafana PostgreSQL 数据源，不硬塞指标 | 避免高基数；保留 SQL 查询能力 | 全部指标化 |
| ADR-010 | 监控栈不阻塞主程序启动 | 监控是增强，不是依赖 | 强依赖监控 |

---

## 14. 参考项目

> 版本/状态为 2026-10-26 查询；只列本项目实际参考或明确评估过的项目。

| 项目 | 版本/状态 | 许可证 | 借鉴点 | 链接 |
|---|---|---|---|---|
| Prometheus | v3.15.1 | Apache-2.0 | 拉取模型、PromQL、规则单测 | https://github.com/prometheus/prometheus |
| Grafana | v13.2.4 | AGPL-3.0 | 看板即代码、数据源、变量 | https://github.com/grafana/grafana |
| Loki | v3.7.9 | AGPL-3.0 | 标签索引、低成本日志 | https://github.com/grafana/loki |
| Alloy | v1.21.2 | Apache-2.0 | 日志/OTLP 采集（Promtail 继任） | https://github.com/grafana/alloy |
| Tempo | v3.1.1 | AGPL-3.0 | 追踪存储、TraceQL | https://github.com/grafana/tempo |
| Alertmanager | v0.34.1 | Apache-2.0 | 分组、抑制、静默、路由 | https://github.com/prometheus/alertmanager |
| windows_exporter | v0.32.0 | MIT | Windows 主机指标 | https://github.com/prometheus-community/windows_exporter |
| postgres_exporter | v0.20.1 | Apache-2.0 | PG 指标、`pg_stat_statements` | https://github.com/prometheus-community/postgres_exporter |
| blackbox_exporter | v0.29.1 | Apache-2.0 | HTTP/TCP 探活 | https://github.com/prometheus/blackbox_exporter |
| VictoriaMetrics | v1.155.0 | Apache-2.0 | 单机低资源、长保留 | https://github.com/VictoriaMetrics/VictoriaMetrics |
| Netdata | 活跃 | GPL-3.0 | 秒级主机指标、自动告警 | https://github.com/netdata/netdata |
| OpenObserve | v1.1.2 | AGPL-3.0 | 单进程日志/指标/追踪 | https://github.com/openobserve/openobserve |
| SigNoz | v0.147.0 | 见仓库 | 微服务 APM、OTel 原生 | https://github.com/SigNoz/signoz |
| Uptime Kuma | 2.5.7 | MIT | 面向人的状态页 | https://github.com/louislam/uptime-kuma |
| Healthchecks | v5.0.2 | BSD-3-Clause | dead man's switch / 任务心跳 | https://github.com/healthchecks/healthchecks |
| ntfy | v2.34.0 | Apache-2.0 | 简单推送、topic/priority | https://github.com/binwiederhier/ntfy |
| Apprise | 活跃 | BSD-2-Clause | 多通道通知抽象 | https://github.com/caronc/apprise |
| WinSW | 活跃 | MIT | Windows 服务包装、失败重启 | https://github.com/winsw/winsw |
| prometheus_client | 活跃 | Apache-2.0 | Python 指标客户端 | https://github.com/prometheus/client_python |
| prometheus-fastapi-instrumentator | 活跃 | ISC | FastAPI 指标中间件 | https://github.com/trallnag/prometheus-fastapi-instrumentator |
| OpenTelemetry Python | 活跃 | Apache-2.0 | 追踪/日志/指标语义约定 | https://github.com/open-telemetry/opentelemetry-python |
| Perses | v0.55.0 | Apache-2.0 | 看板即代码（Grafana 替代） | https://github.com/perses/perses |
| Vector | v0.60.0 | MPL-2.0 | 日志转换/多 sink | https://github.com/vectordotdev/vector |
| GlitchTip | 活跃 | MIT | Sentry 兼容错误聚合 | https://gitlab.com/glitchtip/glitchtip |
| Promtail（不选） | 2026-03-02 EOL | Apache-2.0 | 历史方案；已由 Alloy 替代 | https://grafana.com/docs/loki/latest/send-data/promtail/ |
| Grafana OnCall（不选） | 2026-03-24 归档 | AGPL-3.0 | 历史 on-call 方案；已归档 | https://grafana.com/blog/grafana-oncall-maintenance-mode/ |

---

## 15. 附录

### A. 指标命名约定

| 规则 | 示例 | 反例 |
|---|---|---|
| 统一前缀 | `afc_http_requests_total` | `http_requests_total`（可能与其他应用冲突） |
| 计数器 `_total` | `afc_job_failures_total` | `afc_job_failures` |
| 时间戳 `_timestamp_seconds` | `afc_job_last_success_timestamp_seconds` | `afc_job_last_success` |
| 时长 `_seconds` | `afc_http_request_duration_seconds` | `afc_http_latency_ms` |
| 字节 `_bytes` | `afc_backup_size_bytes` | `afc_backup_size_mb` |
| 金额 `_cny` | `afc_llm_cost_cny_total` | `afc_llm_cost` |
| 标签小写+下划线 | `status="failed"` | `Status="Failed"` |
| 标签值有界 | `source="akshare"` | `error="<完整异常>"` |

### B. 日志 JSON 示例

```json
{"ts":"2026-10-26T16:15:02.113+08:00","level":"INFO","event":"job.finish","logger":"app.scheduler.jobs","module":"app.scheduler.jobs","func":"_advance_simulation","line":362,"message":"模拟仓已推进：3/3 个账户共补 1 个交易日","request_id":null,"trace_id":null,"job_id":"sim_update","run_id":"6b0f4d2a9c1e4f87","source":null,"code":null,"duration_ms":8421,"status":"success","error_type":null,"error":null,"version":"0.1.0","host":"DESKTOP-XXXX"}
```

### C. Ops API 契约（P0）

```text
GET /api/ops/status
{
  "data": {
    "overall": "ok|degraded|fail|unknown",
    "version": "0.1.0",
    "server_time": "2026-10-26T16:30:00+08:00",
    "uptime_seconds": 12345,
    "checks": [
      {"id":"db","status":"ok","message":"PostgreSQL 16.x，连接池 2/15","details":{}},
      {"id":"scheduler","status":"fail","message":"心跳 42 分钟未更新","action":"afc ops start-scheduler"},
      {"id":"freshness","status":"warn","message":"落后 1 个交易日","details":{"lag_trading_days":1}},
      {"id":"jobs","status":"ok","message":"最近 7 天 42/43 成功","details":{}},
      {"id":"disk","status":"ok","message":"D: 剩余 42%","details":{}},
      {"id":"backup","status":"unknown","message":"备份任务未启用","details":{}}
    ],
    "links": {
      "grafana": "http://127.0.0.1:3000/d/afc-overview",
      "loki": "http://127.0.0.1:3000/explore"
    }
  },
  "meta": {"server_time": "...", "version": "0.1.0"}
}

GET /api/ops/jobs?limit=20&status=failed&job_id=daily_report
{
  "data": {
    "items": [
      {
        "run_id": "6b0f4d2a9c1e4f87",
        "job_id": "daily_report",
        "trigger": "cron",
        "status": "failed",
        "started_at": "2026-10-26T16:30:01+08:00",
        "finished_at": "2026-10-26T16:30:19+08:00",
        "duration_ms": 18234,
        "attempts": 3,
        "error_type": "OperationalError",
        "error_message": "connection timeout",
        "detail": {}
      }
    ],
    "total": 1
  },
  "meta": {"server_time": "...", "version": "0.1.0"}
}
```

约定：

- 沿用 `{data, meta}` / `{error:{code,message,details}}` 信封；不要用 `HTTPException` 返回裸 `detail`。
- `error_message` 已脱敏/截断；`detail` 大小上限 8 KB。
- `status` 枚举与 `ops_job_run` 一致。
- 只读接口，不做修改/重跑（重跑走 CLI，避免误触）。

### D. 待确认参数（默认值可直接用）

| 参数 | 默认 | 影响 |
|---|---|---|
| `ops.profile` | `standard` | 文档/脚本选择；不影响运行时 |
| `ops.alerts.expected_window` | `15:20-18:30` | 告警的时间窗口；按你的开机习惯调整 |
| 监控栈内存预算 | ≤ 1.5 GB | 超过则改紧凑档 |
| 监控数据保留 | Prometheus 30d / Loki 14d / Tempo 7d | 磁盘占用 |
| 备份目录 | `D:/afc-backups` | 是否异盘/加密 |
| 手机通知 | 局域网 ntfy | 是否需要 auth/TLS/VPN |
| 是否安装 Docker Desktop | 视机器而定 | 决定 Compose 还是全原生 |
| 是否接受 AGPL | 本地使用通常可以 | 若未来分发需评估 |

---

## 16. 结语

这套设计的核心不是“装多少中间件”，而是把三件事做成制度：

1. **任何任务失败都必须留下结构化痕迹**，不能只写一行日志然后返回 `None`。
2. **任何“数据是旧的”都必须比“服务是活的”更早被看见**。
3. **任何告警都必须能指向一个具体动作**，否则它只是噪声。

P0 做完，即使不装 Prometheus/Grafana，你也能在应用内回答“现在到底有没有出事”；P1 做完，才有历史、检索、看板和手机通知。顺序不能反。
