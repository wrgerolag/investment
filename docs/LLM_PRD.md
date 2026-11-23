# PRD · 大模型证据层（LLM Evidence Layer）

> 项目：ashare-fund-copilot
> 版本：v1.0
> 日期：2026-10-20
> 状态：**L0 已交付并合入**；L1～L4 待评审后逐个启动
> 关联文档：[PLAN.md](PLAN.md)｜[STRATEGY_RESEARCH.md](STRATEGY_RESEARCH.md)｜[TRADING_STANDARDS.md](TRADING_STANDARDS.md)

---

## 0. 一句话定位

> **大模型只做「证据抽取」与「文字表述」，不做「选股、择时、定仓位」。**

它把一个本来不可审计的东西（"我觉得这条新闻很重要"）变成**可复核、可回放、可关闭**的结构化数据。
它不是一个更聪明的策略，而是**一个更诚实的特征工厂**。

---

## 1. 背景与问题定义

### 1.1 现状（引用本项目自己的实测结论）

| 现状 | 出处 | 对本需求的意义 |
|---|---|---|
| 三个策略年化 0.5%～3.4%，t 值 0.25～1.16，**p = 0.12～0.40** | README §11.5 | 6.8 年样本**无法检出 3% 年化**。任何新信号都难以在本样本内被证明有效 |
| C 策略回看期 60 天 → 回撤 **-23.3%**，120 天 → **-13.8%** | README §11.5 | 结论对参数高度敏感，新因子的边际贡献极易被噪声吞掉 |
| 换手 4.23/年、费用占初始资金 **2.16%** | README §11.5 | 唯一"确定性为正"的优化是**降低摩擦**，不是加因子 |
| 新闻只有**关键词规则打分**，且三个策略**都不使用** | `app/data/news.py` 模块 docstring、README §11.6 | 这是全系统**唯一未被利用的信息入口**，也是**唯一承认"自己不够好"的环节** |
| `MarketContext.news` 已定义、已被引擎注入，但**无人消费** | `app/strategies/base.py`、`app/sim/engine.py` | **接口接缝已经存在**，不需要改策略契约 |
| 基金基本面"**我没有逐一核实**（规模、基金经理、是否限购）" | README §11.6 已知限制 | 这是**硬失败模式**（买不进的方案），大模型最擅长、且属于降风险而非找 alpha |

### 1.2 问题陈述

1. **证据层太弱**：关键词打分无法区分"确认"与"传闻"，也无法把新闻落到**具体标的**上，因此只能当装饰。
2. **执行层有盲区**：程序不知道"这只基金已经限购"，会产出**根本执行不了**的方案。
3. **表述层成本高**：日报/台账/复盘的说服力依赖文字，人工写费时间；机器写的又容易"数字对不上"。

这三件事**都不需要预测价格**，因此都可以交给大模型而**不破坏**本项目的核心资产。

### 1.3 为什么"直接让大模型选股"不是本需求

| 后果 | 说明 |
|---|---|
| **不可回放** | 同一输入两次调用结果不同，`sim run --backtest --reset` 的复现承诺作废 |
| **训练语料含未来** | 模型"已经知道"2020 年后发生了什么；回测里这是**审计不到的作弊** |
| **无风险模型** | 给不出 ATR、跌停价约束、`16% ÷ 8 = 每笔 2%`；截断风控链一环即整体失效 |
| **不可证伪** | 本样本已测不出 3% 年化，加一个高方差黑箱只会扩大方差，**永远不会知道它有没有用** |

---

## 2. 目标与非目标

### 2.1 目标（可验收）

| 编号 | 目标 | 验收方式 |
|---|---|---|
| G1 | 大模型能被**安全地引入**：默认关闭时，全系统行为与引入前**逐字节一致** | 关闭状态下跑全量测试 + 关键命令，输出与基线一致 |
| G2 | 每一次调用都**可审计**：谁、何时、哪个任务、哪个模型、哪个提示词版本、多少 token、多少钱 | `llm_call` 表 + `afc llm stats` |
| G3 | 回放**只读缓存**：历史结论不依赖"今天再问一次模型" | `llm.replay=true` 时缓存缺失**抛错**而不是静默降级 |
| G4 | 抽取结果**可证伪**：事件必须带原文引用，引用不在原文里即丢弃 | 子串校验 + `news_event.evidence_span` |
| G5 | 失败**不阻塞主流程**：新闻、模拟仓、日报在模型挂掉时照常产出 | 断网/超时/坏 JSON 的降级测试 |
| G6 | 只外发**公开文本**，绝不上传持仓与账户数据 | payload 白名单构造 + 代码评审 + 测试 |

### 2.2 非目标（明确不做）

1. ❌ 不做"AI 选股""AI 择时""AI 仓位"。
2. ❌ 不改 A/B/C 三个模拟账户**一个字节**。
3. ❌ 不把新闻直接接进仓位计算（新增的 D 账户是**并行实验**，不是替代）。
4. ❌ 不做 RAG 知识库、不做对话式投顾、不做自动下单。
5. ❌ 不引入重型依赖（不上 langchain/llama-index；只用标准库 `urllib`）。

---

## 3. 设计原则（六条不可协商的不变量）

| # | 不变量 | 落地方式 |
|---|---|---|
| **I1** | **旁路**：大模型不在任何成交路径上 | `app/llm` 不 import `app.sim.*`；失败只降级，不抛到调度器 |
| **I2** | **只读**：大模型输出是"数据"，不是"决策" | 输出落库；策略只读数值因子；没有任何"模型直接改 target_weight"的代码路径 |
| **I3** | **可回放**：历史结论可复现 | 内容寻址缓存 + `replay` 模式 + 缓存缺失抛 `LLMReplayMiss` |
| **I4** | **可关闭**：默认 `enabled: false` | 关闭时全部调用返回 `fallback=True`，业务走规则实现 |
| **I5** | **可审计**：每次调用留痕 | `llm_call` 表（只追加）+ 提示词版本号 + 模型名 + 成本 |
| **I6** | **最小外发**：只发公开文本 | payload 由调用方显式构造；**禁止** `vars(settings)` / `df.to_dict()` 全量透传 |

### 3.1 失败的两类处理（这是本 PRD 最重要的一条工程约定）

| 失败类型 | 举例 | 行为 |
|---|---|---|
| **业务不可用** | 未启用、无密钥、超预算、超时、HTTP 错误、返回坏 JSON、校验不通过 | 返回 `LLMResult(fallback=True)`，**记日志、记审计、用规则值继续** |
| **完整性被破坏** | `replay=true` 但缓存缺失 | **抛 `LLMReplayMiss`**，让回测立刻失败 |

> 为什么区分：静默降级在**生产**是宽容，在**回测**是造假。

---

## 4. 用户故事

| # | 角色 | 故事 | 价值 |
|---|---|---|---|
| US-1 | 我（投资者） | 我想知道"今天这 60 条新闻里，哪几条真的会影响 A 股、影响哪个板块" | 从"看标题"升级到"看事件" |
| US-2 | 我 | 我想让程序告诉我"这只基金能不能买、规模够不够、经理刚换没换" | **避免买入不可执行的标的** |
| US-3 | 我 | 我想让日报把我自己的台账翻译成人话，但**数字一个字都不能错** | 节省阅读成本，不损失可信度 |
| US-4 | 我 | 我想在一年后回答"大模型到底有没有帮我多赚钱" | 用对照组与统计口径，而不是感觉 |
| US-5 | 我 | 我想随时**一键关掉**大模型，程序回到今天的样子 | 可控、可退 |

---

## 5. 分期与准出条件

| 阶段 | 内容 | 工作量 | 准出条件 | 状态 |
|---|---|---|---|---|
| **L0** | 管道：配置、网关、缓存、审计、预算、回放、诊断命令 | 0.5 天 | 见 §5.1 | ✅ 已交付 |
| **L1** | 新闻事件抽取 + 事件因子 + 评估命令 + 试验计数 | 2–3 天 | 见 §7.2 否决线 | ✅ 已交付（已有 1 天真实样本，见 §7.6；远不足以判定） |
| **L1.5** | `news_factor` 物化 + 只在**过线后**才接进策略 | 0.5 天 | L1 判定为 pass | ⏳ 待启动 |
| **L2** | 基金资料核查（申购状态/规模/清盘线/持有期）+ 执行闸门 | 2 天 | 见 §8.3 | ✅ 已交付（数据源优先，**模型不参与**） |
| **L3** | 日报/台账表述层 + 数字守卫 + 理由-成交一致性审计 | 1 天 | 见 §9 | ✅ 已交付 |
| **L4** | 新账户 `D-news-event`（**仅在 L1 过线后**） | 1 天 | 见 §10.5 | ✅ 已交付（默认不启动，闸门读数据库） |

### 5.1 L0 验收清单（本次已全部满足）

| # | 验收项 | 证据 |
|---|---|---|
| A1 | `llm.enabled` 默认 `false`，关闭时不发任何网络请求 | `test_llm_disabled_by_default`、`test_disabled_returns_fallback_without_calling_provider` |
| A2 | 网关是唯一入口，统一处理降级/缓存/审计/预算 | `app/llm/gateway.py`（业务代码只允许 import `LLMGateway`） |
| A3 | 缓存是内容寻址（任务+模型+提示词版本+system+输入），命中不再调用 | `test_cache_hit_avoids_second_call_and_is_audited`、`test_cache_key_includes_model_version_system_and_payload` |
| A4 | `replay=true` 且缓存缺失时**抛错** | `test_replay_miss_raises`、`test_replay_serves_cache_without_calling_provider` |
| A5 | 日成本上限生效（超限不调用） | `test_budget_cap_blocks_call` |
| A6 | 每次调用落 `llm_call`（离线测试用内存存储验证） | `test_provider_failure_degrades_and_is_audited`、`test_invalid_json_degrades_and_is_not_cached` |
| A7 | `afc llm doctor` 能在**未配置/未建库/未联网**时给出可照做的提示 | 本机实测：未建表时显示"不可用（ProgrammingError），先运行 init-db"；关闭时 `--ping` 不发请求 |
| A8 | 全量测试通过，且无新增第三方依赖 | `pytest` **814 个用例通过、0 失败**（新增 29 个离线用例）；`requirements.txt` 未改 |

> **L0 实测记录**（本机 Windows / Python 3.12 / PostgreSQL 16）：
> `afc migrate` 成功应用 `011_llm`（15 条语句）；`scripts/check_schema.py`
> 确认 **22 张表与 `app/models.py` 完全一致**；用本地假端点跑通完整链路
> （真实调用 → 写审计 → 二次调用命中缓存 → 命中那次计费为 0），验证后已清理测试数据。

### 5.2 L1 交付记录与**重要前提**

本次交付的是**机制**，不是"因子有效"的结论：

| # | 验收项 | 证据 |
|---|---|---|
| B1 | 事件必须通过结构校验（枚举/范围/布尔值陷阱）才可能入库 | `tests/test_news_event.py` 的参数化用例 |
| B2 | `evidence_span` 必须是原文子串（NFKC + 去空白归一化），否则整条丢弃 | `test_evidence_ok_*`、`test_build_event_rejects_fabricated_quote` |
| B3 | 实体**只做精确映射**（错映射比不映射危险） | `test_map_entities_is_exact_match_only` |
| B4 | 三类结果分开记账：采纳 / 丢弃（引用对不上）/ 降级（模型不可用） | `test_extract_day_separates_accepted_rejected_and_fallback` |
| B5 | 幂等：同一新闻、同一提示词版本不重复调用模型 | 端到端实测：第二次 `候选 0` |
| B6 | 换提示词版本 = 新的一行，历史不被覆盖 | 唯一键含 `prompt_version`；`012` 迁移 |
| B7 | 评估按**事先写死**的否决线判定，并强制登记试验 | `test_judge_ic_follows_pre_registered_thresholds`、`afc llm eval --record` |
| B8 | 全量测试 + Lint 通过 | **862 个用例通过**（新增 48 个）、`ruff` 全绿 |

> ⚠️ **现在还没有任何"事件因子有效性"的结论。**
> 原因：`llm.enabled` 默认为 false，本机没有密钥，因此
> `news_event` 表里**一行真实事件都没有**。要得到结论必须先：
> ① 打开大模型并配置密钥；② `afc llm news-extract` 跑出样本；
> ③ `afc llm labels init` 人工标注 ≥ 30 条（PRD 目标是 200）；
> ④ `afc llm labels score` 与 `afc llm eval --record`。
>
> 在完成这四步之前，**任何"大模型能提高收益"的说法都是没有证据的**。

---

## 6. 功能需求（L0）

### FR-1 配置（默认关闭）

```yaml
llm:
  enabled: false                 # 默认关闭：关掉时行为与不引入大模型完全一致
  provider: openai_compatible    # 任何 OpenAI 兼容端点：DeepSeek / Qwen / vLLM / Ollama
  base_url: https://api.deepseek.com/v1
  model: deepseek-chat
  api_key: null                  # 绝不写进 YAML；用 .env 的 AFC_LLM__API_KEY
  temperature: 0.0               # 固定 0：同一输入尽量同一输出
  max_tokens: 1024
  timeout_seconds: 30
  max_retries: 2
  cache_enabled: true
  replay: false                  # 回测/复盘时必须为 true
  use_json_mode: true            # 端点不支持 response_format 时自动降级一次
  daily_cost_cap_cny: 5.0        # 超限即停，绝不"跑着跑着账单爆炸"
  price_in_per_1k_cny: 0.001
  price_out_per_1k_cny: 0.002
  tasks: {}                      # 可选：按任务覆盖 model / temperature / max_tokens
```

**要求**：`api_key` 支持 `SecretStr`，任何日志/输出**不得**打印明文；`doctor` 只显示掩码。

### FR-2 网关（唯一入口）

```python
gateway = LLMGateway(settings)
result = gateway.complete("news_event", {"title": title, "summary": summary}, trade_date=day)
if result.ok:
    event = result.payload          # 已通过 schema 校验的 dict
else:
    event = rule_based_event(...)   # 规则兜底
```

**要求**：
1. 所有任务必须走 `complete()`，不允许业务代码直接实例化 provider。
2. 返回值是**不可变** `LLMResult`，含 `cached / fallback / error / cost_cny / prompt_version`。
3. 未注册的任务名 → 抛 `ValueError`（这是编码错误，不是运行故障）。

### FR-3 缓存（内容寻址）

* `cache_key = sha256(task | model | prompt_version | 渲染后的 user prompt)`。
* 同一 key **只写一次**（`ON CONFLICT DO NOTHING`）：第一次的响应被**冻结**，保证回放稳定。
* 命中时 `hit_count + 1`，并写一条 `cache_hit=true` 的审计记录。
* `cacheable=false` 的任务（如 `ping`）不读写缓存。

### FR-4 审计

`llm_call` **只追加、不更新**。字段：任务、提供方、模型、提示词版本、输入哈希、
`cache_hit / ok / fallback / error`、tokens、成本、延迟、交易日。

> 这张表回答两个问题：**花了多少钱**、**降级率多高**。降级率持续偏高说明配置或提示词有问题。

### FR-5 预算

* 当日成本（按 `llm_call.called_at` 的本地日期聚合）≥ `daily_cost_cap_cny` → **不发起调用**，返回 fallback。
* `daily_cost_cap_cny <= 0` 表示不限制（不推荐，但允许）。
* 成本按配置单价**估算**，用于自我约束，不作为对账依据。

### FR-6 回放

* `replay=true`：**只读缓存**；命中即返回（`cached=true`）；缺失抛 `LLMReplayMiss`。
* 回放模式下**绝不**发起网络请求（即使 `enabled=true`）。

### FR-7 提示词注册表（版本化）

```python
PromptSpec(
    name="news_event",
    version="v1",
    system="...",
    user_template="...{title}...{summary}...",
    expects_json=True,
    validator=_validate_news_event,
    cacheable=True,
)
```

* 版本号是**缓存键的一部分**：改提示词 = 换 key，旧缓存自然失效，不会"改完提示词却读回旧结果"。
* 模板缺字段时抛 `ValueError`，并在消息里点名缺哪个字段（避免"空字符串喂给模型"这种静默错误）。

### FR-8 诊断命令

| 命令 | 作用 | 是否联网 | 是否需库 |
|---|---|---|---|
| `afc llm doctor` | 打印生效配置、密钥状态（掩码）、今日花费、缓存条数、已注册任务 | 否 | 否（有库则补充统计） |
| `afc llm doctor --ping` | 发起一次真实探针调用，打印延迟/tokens/成本/错误 | 是 | 否 |
| `afc llm ping` | 同上的独立命令 | 是 | 否 |
| `afc llm stats --days 7` | 按任务聚合调用数、缓存命中率、降级率、成本 | 否 | 是 |

### FR-9 降级契约

| 场景 | 返回 | 是否记审计 |
|---|---|---|
| `enabled=false` | fallback，`error="llm.enabled=false"` | ❌ 不记（默认状态，记了会污染统计） |
| 无密钥 / provider=none | fallback，错误信息点名缺什么 | ✅ |
| 超预算 | fallback，`error="daily_cost_cap"` | ✅ |
| 网络/超时（重试后仍失败） | fallback | ✅ |
| 非 JSON / schema 校验失败 | fallback | ✅（**不写缓存**，避免污染） |
| replay 缺缓存 | **抛 `LLMReplayMiss`** | ❌ |

---

## 7. L1 需求（已交付）

### 7.1 新闻事件抽取

**输入**：一条新闻的 `title` + `summary`（**逐条，不做跨日汇总**）。

**输出**（`news_event` 表，只追加）：

| 字段 | 取值 | 说明 |
|---|---|---|
| `event_type` | 货币政策/财政政策/监管政策/宏观经济/海外市场/行业动态/资金面/公司公告/其他 | 与现有 `CATEGORY_RULES` 对齐，便于对比 |
| `direction` | `-1 / 0 / 1` | 对 A 股整体的方向，不是对个股 |
| `magnitude` | `1 / 2 / 3` | 影响量级 |
| `certainty` | `confirmed / rumor / analyst` | **这是关键词打分做不到的事** |
| `horizon_days` | `1 / 5 / 20 / 60` | 预期影响的时间尺度 |
| `entities` | `["600011", "银行"]` | 必须能映射到 `instruments` 或行业词表 |
| `evidence_span` | 原文句子 | **必须能在原文里找到**，否则整条丢弃 |
| `model / prompt_version / extracted_at` | | 可追溯 |

**硬性要求**：
1. **逐条抽取**，绝不"结合上下文判断"（模型的上下文里含未来）。
2. **引用校验**：`evidence_span` 必须是 `title/summary` 的子串（去空白后），否则丢弃。
3. 只输出**事实**，不输出"建议买入"。
4. 落库**只追加**：重跑不覆盖历史（用 `extracted_at` 与 `prompt_version` 区分批次）。

### 7.2 事件因子与评估（含**事先写好的否决线**）

| 指标 | 定义 | 否决线 |
|---|---|---|
| 事件级 precision | 人工标注 200 条，事件类型与方向都对的占比 | **< 0.70 → 砍** |
| Rank IC | 事件因子（按 `direction × magnitude × certainty` 加权）与 T+5 超额收益的截面秩相关 | **< 0.03 → 砍** |
| 增强效果 | 在 C 策略上加/不加事件 tilt 的样本外差异（2023-01 起） | 无改善 → 不加 |
| 可执行性 | 被事件层标记为"高置信负面"的标的中，实际发生 -5% 以上的比例 | 仅作观察 |

> **否决线必须在动手前写进 PRD**。事后调整阈值等于自欺。

**实现口径（以代码为准，避免"看起来更专业"的混淆）**

| 口径 | 定义 | 本阶段是否报告 |
|---|---|---|
| **时序 IC** | 每日市场级因子 f_t（−1～1）对 T+h 基准收益；n = 有事件的天数 | ✅ `afc llm eval` |
| **截面 Rank IC** | 同一天跨股票排序，对各自未来收益 | ❌ 新闻多为市场级、个股映射稀疏，报它只会掩盖样本不足 |
| **事件命中率** | 人工标注里 `event_type ∧ direction` 都对的比例 | ✅ `afc llm labels score` |

因子定义（确定性、可单测）：`factor = Σ(direction × magnitude × certainty权重) / Σ(magnitude × certainty权重)`，
其中权重 `confirmed 1.0 / analyst 0.6 / unknown 0.5 / rumor 0.3`。
**中性事件也进分母**——一堆中性新闻本身就说明"没什么事"，排除它们会让单条利好直接顶到 +1.0。

判定规则（`judge_ic`）：样本 < 30 天 → `inconclusive`；IC < 0.03 → `fail`；
过线但 p ≥ 0.10 → 仍判 `inconclusive`（看起来有效，更可能是运气）。

### 7.3 试验计数（防"用大模型过拟合"）

* 每试一个新提示词/新因子/新窗口，必须往 `research_trial` 记一笔（谁、什么时候、什么假设、结果）。
* 最终判定用 **deflated Sharpe**（Bailey & López de Prado）或 **White's Reality Check** 校正。
* **未登记的试验 = 无效试验**：不能进结论，也不能进 README。

### 7.4 数据模型

```sql
news_event(id, news_id, news_date, source, title_hash, event_type, direction, magnitude,
           certainty, horizon_days, entities_json, codes_json, evidence_span,
           model, prompt_version, extracted_at)
research_trial(id, created_at, hypothesis, config_json, result_json, verdict)
-- news_factor(trade_date, code, factor, value, source_version) 之前不建：
-- 因子还没过否决线，先物化它就是给"还没被证明的东西"修仓库。
-- 等 L1 判定 pass、真的要接进策略时再建（L1.5）。
```

### 7.5 命令（已实现）

```powershell
# 1) 抽取（幂等：已抽过的新闻不会重复调用模型；--limit 是每天的条数上限）
python -m app.cli llm news-extract --days 30 --limit 40 [--date 2026-10-20] [--dry-run]

# 2) 评估：时序 IC + 近似显著性 + 否决线判定
python -m app.cli llm eval [--from 2024-01-01] [--horizon 5] [--record]

# 3) 人工标注（先导出模板，人工填 5 列，再算命中率）
python -m app.cli llm labels init --days 60 --n 200
python -m app.cli llm labels score --file data/news_event_labels.csv

# 4) 试验登记（结论只有在登记后才算数）
python -m app.cli research list
python -m app.cli research add "事件因子在 T+5 上 IC ≥ 0.03" --verdict pending
```

### 7.6 提示词迭代记录（2026-10-20，`deepseek-flash`，谷时）

**调研依据（不靠感觉改提示词）**

* FinGPT（[arXiv:2306.06031](https://arxiv.org/html/2306.06031v2)）指出金融文本的三个特征：
  **高度时序敏感、持续变化、信噪比低**；它的情绪标签由**价格变化阈值**定义
  （正 / 负 / 中性），并强调 prompt engineering 是关键且需要迭代。
  它给出的基线也值得记住：**zero-shot ChatGPT 在金融情绪上 Acc 63.4 / Macro-F1 61.7** ——
  这类任务的零样本上限本来就不高，PRD 里 0.70 的否决线不是白送的。
* 结构化抽取的通行做法（[Pristren 指南](https://pristren.com/blog/prompting-for-data-extraction-guide/)）：
  给完整 JSON schema、给 few-shot 示例、显式声明缺失字段规则；
  并给出精度预期——**显式字段 95–99%，需要推断的字段 70–85%**。
  我们的 `direction` 正属于"需要推断"那一档。

**四版对比（同一批 25 条：2026-10-15）**

| 版本 | 改动 | 方向分布 | 非零占比 | 暴露的问题 |
|---|---|---|---|---|
| v1 | 初版："拿不准填 0" | 0:25 | 0% | 因子恒为 0，完全无信息 |
| v2 | 明确"该有时必须有方向" | -1:2 / 0:20 / +1:3 | 20% | 有改善，但把常规资本运作当利好 |
| v3 | few-shot 5 例 + 相关性闸门 + magnitude 分档 | -1:2 / 0:12 / +1:11 | 52% | 定增获批/项目投产被判 +1，**系统性偏多** |
| v4 | + 两条校准（资本运作看盈利预期；汇总新闻取一条）+ 第 6 例 | -1:2 / 0:17 / +1:6 | 32% | 分布回到合理区间；准不准要等标注 |

**成本**：25 条 × 4 版 = 100 次调用，**0.2371 元**（约 0.0024 元/条）。

> **到此停止迭代。** 再改就是在 25 条样本上调参——正是 PRD 要防的过拟合。
> 下一步必须是 `llm labels init` → 人工标注 → `llm labels score`；
> 没有标注，v4 比 v3 好在哪只是"看起来更顺眼"。

**附带发现（L3 叙述层，真跑才看得见）**

| 现象 | 修复 | 效果 |
|---|---|---|
| 正文里出现 `0.733317790373243`、`10191.25804600399` | **修数据源而不是求模型**：发请求前把浮点收敛（\|v\|≥10 留 2 位，否则 4 位） | 正文变成 `73.33%` / `10191.26`，可读且守卫照样通过 |
| 日报 JSON 15 万字符，`signals` 一项占 13 万（**87%**），单次叙述 **0.134 元** | 超长列表截断到 12 条 + 只给总数 | 体积降到 14%，单次成本 **0.0235 元**（5.7 倍），正文质量不变 |

**首次运行的其它数据**：探针 906 ms / 29 tokens / 0.000066 元；抽取 25/25 采纳、
0 丢弃（每条引用都通过原文子串校验）；实体 4/25 精确映射（新洁能→605111、
三峡能源→600905、汉缆股份→002498、源杰科技→688498、翔丰华→300890）；
评估因前视收益不存在而 sample=0，判定 `inconclusive`，已登记试验 #4、#5。

> 这次运行的价值**不是**"因子有效"，而是证明了这条链路能在一个晚上抓出
> 两个会让结果失真的错误（direction 恒为 0、叙述把原始浮点抄进正文）。
> 如果只把提示词当装饰、不看分布与成品，它们会安静地活到 D 账户上线之后。

### 7.7 修正：**不需要人工标注**（对非专业使用者的适配）

原计划要求人工标 200 条（类型 + 方向 + 量级 + 确定性 + 期限）。这个要求对
**非专业使用者不成立**：

* 标错的方向会直接污染命中率，而标注者**无法自查**；
* 五个字段里只有 `direction` 真正进入因子，其余三个是描述性字段；
* 让用户当"人肉裁判"，等于把评估的可靠性押在他最不确定的地方。

改用**市场标签**（[FinGPT](https://arxiv.org/html/2306.06031v2) 的做法）：
标签 = 事件之后 N 日收益的符号。不需要任何人判断、可复现、可审计，
也不会因为标注者的主观偏好而漂移。

| 指标 | 定义 | 用途 |
|---|---|---|
| **方向命中率（日级）** | `sign(当日因子)` 与 `sign(基准 T→T+5 收益)` 一致的比例 | 给非专业使用者看的那个数 |
| **时序 IC** | 因子值与未来收益的秩相关 | 主判定指标（§7.2 否决线） |
| 个股命中率 | 事件映射到代码时，`sign(direction)` 与个股 T→T+5 收益符号一致 | 补充证据（样本更小） |

`llm labels init/score` 保留，但**降级为可选**：它服务于"愿意当裁判的人"，
不是通过评估的前提。

**历史样本从哪来**：真实快讯源（财联社/东财/同花顺）只返回最新 N 条，没有存档。
能按日期回溯的只有 `cjzc`（东财财经早餐，每个交易日 06:00 一条）。它是**开盘前**的
隔夜信息流，对事件因子反而更干净（不会被当天的行情解释）。命令：

```powershell
python -m app.cli news backfill --days 400   # 按发布日期入库（不是按运行日期）
```

> 注意：早间新闻的方向在**开盘前的隔夜跳空**里就已经反映了一部分，
> 而评估用的是收盘→收盘收益，所以这个口径对因子是**保守**的（会低估而不是高估）。

### 7.8 首个真实结论：**否决**（2026-10-20）

用 `cjzc` 归档回溯 260 天，抽取 260 条事件（0 丢弃 / 0 降级），物化 260 天因子，
再与沪深300 的 T+5 收益对齐：

| 指标 | 数值 |
|---|---|
| 样本 | **253 天**（事件 285 条，含当日 25 条） |
| IC（时序） | **-0.0058** |
| t / p | -0.09 / 0.93（与 0 无法区分） |
| 方向命中率 | **49.5%**（有方向 198 天，中性 55 天不计入） |
| 判定 | **fail**（IC < 0.03） |
| 试验登记 | #6，`verdict=fail` |

**因子分布**：260 天里 164 天为正、41 天为负、55 天为中性，**均值 +0.47**。

> 这暴露了第二个设计问题：因子几乎恒为正，即使它有信息，`factor × 0.2` 也会被
> 上限截成恒定的 +5pp——**倾斜变成常数，等于没有倾斜**。
> 一个可用的 tilt 因子必须**零附近波动**，而不是"总体偏乐观"。

**这个结论证明了什么、没证明什么**

* 证明：**这个因子**（早间财经早餐的新闻语调，T+5，2025-09～2026-10）没有信息含量。
* 没证明：所有 LLM 新闻因子都无效——换信息源（财联社单条快讯）、换窗口、
  换聚合方式（去偏、滚动标准化）都可能不同；但**在同一份数据上继续换窗口去救它，
  就是多重检验**，必须在 PRD 里先登记为一次新的试验。
* 也不影响 L0/L2/L3 的价值：网关、审计、证据校验、执行闸门、数字守卫
  都**不依赖因子有效性**，它们解决的是"别花错钱、别买不进、别写错数"。

**决定**：D 账户保持关闭（闸门本来就要求 `pass`，现在是 `fail`）；
事件因子的 alpha 路线**到此冻结**，不再在样本上迭代。

### 7.9 冻结的操作含义（怎么关、怎么复活）

| 项 | 状态 | 位置 |
|---|---|---|
| D 账户 | 不装配 | `simulation.news_event_account.enabled: false`（默认）+ 闸门要求 `pass` |
| 定时抽取 | **默认停止** | `llm.auto_extract: false`（默认）；18:05 的任务会跳过并说明原因 |
| 手动抽取/评估 | 保留可用 | `llm news-extract` / `llm eval` / `news backfill` 都还在 |
| 已产生的数据 | 保留 | `news_event` 285 条、`news_factor` 260 天、试验 #4/#5/#6 |

**复活流程（必须按顺序，否则就是偷偷调参）**

1. 先登记新试验：`afc research add "<这次要验证什么>" --verdict pending`；
2. 打开 `llm.auto_extract: true`（或手动 `news backfill` + `news-extract`）；
3. 攒够样本（≥30 个交易日，最好 100+）；
4. `afc llm eval --record`，让判定写入 `research_trial`；
5. 只有拿到 `pass`，D 账户才会被装配。

> 冻结不等于删除。代码、数据、否决线都留着，**下次失败也能复现**；
> 这正是一个研究程序该有的样子。

---

## 8. L2 需求：基金资料核查与执行闸门（已交付；含一次**范围修正**）

**背景**：README 已承认"我没有逐一核实这些基金的基本面（规模、基金经理、是否限购）"。

### 8.0 修正：这一层**不用**大模型（原计划用，已改）

原计划让模型从文本里抽"规模/经理/是否限购"。动手时发现关键事实**有更好的来源**：

| 事实 | 原计划 | 实际做法 | 为什么 |
|---|---|---|---|
| 是否限购 / 日限额 | 模型抽取 | `akshare.fund_purchase_em()` 全市场快照（27,836 行） | 模型对"**今天**是否限购"没有可靠知识，凭记忆回答等于编造 |
| 规模 / 成立日 / 经理 | 模型抽取 | `akshare.fund_individual_basic_info_xq()` | 结构化、可复核、零 token |
| 最短持有期 | 名称解析（已有） | 复用 `holding_period.parse_holding_period` | 已有实现且被测过 |

> **这是一次刻意的"不用"**。判断标准很简单：这条结论会不会直接决定要不要下单？
> 会 → 事实必须来自数据源。模型可以说错话，但数据源错了可以复现、可以投诉、可以换源。

### 8.1 输出（`fund_profile` 表，只放数据源事实）

`code / name / fund_type / company / manager / scale_cny / inception_date /
purchase_status / redeem_status / daily_limit_cny / min_purchase_cny / fee_rate /
lock_days / source / fetched_at`。`source` 只有 `akshare`（数据源）与 `manual`（人工录入）。

### 8.2 判决口径（**谁能拦、谁只能提醒**）

| 结论 | 条件 |
|---|---|
| `blocked`（真的做不了） | 数据源明示：`暂停申购`；或 `限大额` 且计划金额 > 日限额 |
| `warn`（提醒，不阻断） | 限大额但金额在额度内、规模 < 5000 万、成立 < 1 年、有最短持有期、状态未知、资料过期 > 7 天 |
| **永不 blocked** | `source != akshare` 的任何结论（人工录入/推断） |

> 宁可少拦一条，也不能因为一条过期数据让你错过可执行的机会；
> 但"暂停申购还让你去买"这种错误，一次就够亏掉信任。

### 8.3 验收记录

| 项 | 结果 |
|---|---|
| 真实抓取 | `afc fund refresh 018846 009267 008163 110022` 成功 4 只：规模/成立日/经理/申购状态/持有期全部正确 |
| 拦截生效 | `009267`（限大额 1000 万）+ 计划 2000 万 → **⛔ 不可执行**；2000 万以下 → 仅提醒 |
| 持有期 | `018846` 自动识别 180 天（名称"6个月持有"）→ 提醒"180 天内不能赎回" |
| 单元测试 | `tests/test_fund_profile.py` **36 例**（含"人工来源永不阻断""过期资料降级提醒"） |

---

## 9. L3 需求：表述层与数字守卫（已交付）

**输入**：已经结构化好的日报 JSON（`daily_reports.content_json`）。
**输出**：3-5 句中文叙述段落。

**数字守卫（已实现，`app/llm/narrative.py`）**：

```
输出文本里出现的每一个数字  ⊆  输入 JSON 里出现过的数字
```

不满足 → **整段拒收**（不是改写、不是截断），CLI 明确打印违规数字。

| 细节 | 规则 | 为什么 |
|---|---|---|
| 千分位 / 空格 | `1,234.5` 与 `1234.5` 等价 | 表示形式不是事实 |
| 百分比换算 | 输入 `0.138` 允许输出 `13.8%`（仅当 0<abs≤1 或 abs≥100） | 同一事实的两种写法 |
| **符号** | `-13.8` 不允许写成 `13.8` | 负号是结论的一部分（"回撤" vs "收益"） |
| 中文数字 | 不参与校验 | 行文中通常不是数据；提示词要求只写阿拉伯数字 |

> 守卫的边界也写清楚了：它抓的是**编造的量级**，不是语义。
> 写着"回撤 13.8%"但上下文是收益，它能抓；写着"回撤"但数字全对，它抓不到。

**理由-成交一致性审计（已实现，`app/analysis/decision_audit.py`，`afc sim audit`）**：

| 类型 | 判定 |
|---|---|
| `exit_but_bought` | 目标权重从 >0 清零，当天却净买入 |
| `target_up_but_sold` | 目标权重上调，当天却净卖出 |
| `target_up_no_action` | 目标上调、无成交、**且台账里没有拒绝原因**（T+1/不足一手/涨跌停会出现在 `skipped_json`，不算问题） |

**验收**：`tests/test_narrative.py`（15 例，含符号严格性与百分比换算）、
`tests/test_decision_audit.py`（11 例，含"有拒绝原因不误报"）；真实日报上实测：
编造 `99.9` 被拦下、合规文本放行。

---

## 10. L4 需求：D 账户（已交付，**默认不启动**）

### 10.1 前提是**证据**，不是配置

```yaml
simulation.news_event_account:
  enabled: true      # 这一行只说"我想开"
```

真正决定它能不能跑的是数据库：

```sql
SELECT COUNT(*) FROM research_trial
WHERE subject = 'news_event' AND verdict = 'pass';
```

为 0 → `SimRunner.accounts()` **不会装配 D 账户**，并记一条 WARNING 说明原因。
配置与数据各管一件事：**配置表达意愿，数据提供资格**。
没有这道闸门，任何人都能在没跑过评估的情况下把第四个账户打开，
再拿它的收益率去说服自己——这正是本项目要防的事。

### 10.2 策略规则（`app/strategies/news_event.py`）

| 规则 | 值 | 理由 |
|---|---|---|
| 基准权益仓位 | 上升 80% / 震荡 50% / 下降 25% / 危机 0% | 与 A/B/C 共用同一套 regime 识别 |
| 因子敏感度 | `factor × 0.20` | 因子 +1.0 最多想加 20 个点 |
| **偏移上限** | **±5 个百分点**（`max_tilt`） | 事件只能"微调"，不能变成择时 |
| 单权益标的上限 | 50%（`max_single_weight`） | 防御资产吃剩余，不套此限 |
| **没有因子数据** | **返回当前持仓，不调仓** | "没数据"≠"中性"，更≠"清仓" |
| 缺失行情的标的 | 跳过，其份额留在防御资产 | 不因一个数据问题被动加集中度 |

### 10.3 无未来函数的接法

* 因子在 `load_market_data()` 时一次性装入内存（`MarketData.factors`）；
* `_build_context()` 注入**决策日或之前 `factor_max_age_days`（默认 3）天内最近的一次**因子；
* 超过窗口 = 没有这个 key，策略据此选择"不交易"。

> 为什么允许 3 天而不是"只认当天"：
> ① 周末与短假没有新闻，只认当天会让策略每周一都"没有数据"；
> ② **谷时抽取**（18:05）晚于 16:15 的模拟仓，当天因子要到下一次补跑才被消费。
>
> **但绝不允许无限前值填充**：拿上周的新闻调今天的仓，就是新型的未来函数。
> 窗口是有名字、有默认值、可审计的配置项，不是"顺手取最近一个"。

### 10.4 谷时调用（省钱，且不承担任何风险）

官方定价：**空闲时段是高峰时段的一半**（输入 2→1 元/百万，输出 8→4 元/百万）。

| 项 | 值 |
|---|---|
| 高峰时段 | 周一至周五 **09:00–12:00、14:00–18:00**（本地时区，左闭右开） |
| 谷时 | 其余时间 + **周末与法定节假日全天**（用项目自己的交易日历判断，不是看星期几） |
| 配置 | `llm.off_peak_only: true` + `llm.peak_windows` |
| 网关行为 | 高峰时**不调用**，返回 `fallback`，`error="peak_hours"`（记为 INFO，不是故障） |
| 例外 | `ping` 探针（几十 token）允许高峰执行，否则没法在上班时间诊断 |
| 命令 | `llm news-extract` / `llm labels score` 在高峰**直接拒绝**，加 `--force` 才执行 |
| 自动运行 | 定时任务 `schedule.llm_time`（默认 **18:05**）抽取事件 + 物化因子 |

> 拦截装在**网关**而不是命令行：界面只能拦住人手跑的，定时任务、脚本、
> 将来的新命令都绕不过网关。成本闸门必须装在唯一入口上。

### 10.5 关停条件（人工执行，代码只提醒）

* 连续 60 个交易日跑输 A/B/C 中位数；
* 回撤超过预算（与 A/B/C 同口径）。

关停方式：`simulation.news_event_account.enabled: false`，账户与流水保留不删。
**不做自动关停**：自动关停会在最难受的时候替你做决定，而那时往往是噪声。

### 10.6 验收记录

| 项 | 结果 |
|---|---|
| 默认不装配 | 配置 `enabled: false`（默认）→ `sim status` 仍只有 A/B/C 三个账户 |
| 闸门生效 | `tests/test_news_event_strategy.py`：无 pass → 3 个账户 + `event_account_blocked=True`；有 pass → 4 个 |
| tilt 边界 | 因子 +1.0 只加到 +5pp（`tilt=0.05`），不是 +20pp |
| 缺数据不交易 | 无 `market_dir` → 返回当前持仓 |
| 因子有新鲜度上限 | 3 天内取最近值；第 4 天 → `{}`（`test_engine_factor_is_bounded_asof`） |
| 谷时边界 | 09:00/14:00 算高峰、12:00/18:00 不算；周末全天谷时（`tests/test_llm_peak.py`，25 例） |
| 高峰拦截 | 网关 fallback 且不发请求；`ping` 例外放行 |
| A/B/C 未变 | 全量用例通过；`sim status` 输出与改动前一致 |

---

## 11. 评估协议（贯穿所有阶段）

1. **样本外切分沿用现有约定**：训练段 2020-01-02～2022-12-30，验证段 2023-01-03～2026-10-15。**不在验证段上调参**。
2. **每个结论必须报告三件事**：样本外表现、统计显著性、参数敏感性。
3. **参数敏感性优先于点估计**：一个只在某个参数上有效的因子，视为**无效**。
4. **试验计数**：见 §7.3。
5. **对照组**：A/B/C 永远是基线；任何"提升"都必须相对基线、同区间、同费率。

---

## 12. 安全与隐私

| 规则 | 说明 |
|---|---|
| **只外发公开文本** | 新闻标题/摘要、基金公告。**绝不**外发持仓、成本、账户余额、成交记录 |
| **密钥只从环境/.env** | `AFC_LLM__API_KEY`；`config.yaml` 里写 `api_key` 会被代码注释劝阻 |
| **日志脱敏** | 异常消息截断 500 字符；不打印请求体中的完整持仓上下文（本来也不该有） |
| **默认关闭** | 不配置、不联网、不产生任何数据外流 |
| **本地可替代** | `base_url` 可指向本机 vLLM/Ollama，`provider` 不变 |

---

## 13. 失败模式与降级矩阵

| 失败 | 检测 | 行为 | 用户可见 |
|---|---|---|---|
| 未启用 | 配置 | fallback | `llm doctor` 显示"未启用" |
| 无密钥 | 调用时 | fallback + 审计 | doctor 显示"未配置密钥" |
| 端点 4xx | HTTP | 不重试，fallback | 审计 `error` 有状态码与响应片段 |
| 端点 5xx/429/超时 | HTTP/网络 | 重试（指数退避），仍失败 → fallback | 审计 + 日志 WARNING |
| 返回非 JSON | 解析 | fallback，**不缓存** | 审计 `error="json_parse"` |
| schema 校验失败 | validator | fallback，**不缓存** | 审计 `error="schema"` |
| 超预算 | 日聚合 | 不调用，fallback | doctor/stats 显示已用额度 |
| 回放缺缓存 | replay | **抛 `LLMReplayMiss`** | 回测中断，提示先跑抽取 |
| 数据库不可用 | 连接异常 | 缓存/审计降级为 no-op（警告一次），**业务继续** | 日志 WARNING |

---

## 14. 成本与依赖

* **新增第三方依赖：0**（只用标准库 `urllib` / `json` / `hashlib`）。
* 单条新闻约 800–1200 输入 token、120–200 输出 token。50–80 条/天 ≈ 6～10 万 token/天。
* 按默认估算单价（1 元/百万输入、2 元/百万输出）≈ **0.1～0.3 元/天**；实际请按供应商官网填 `price_*`。
* 硬上限 `daily_cost_cap_cny` 默认 5 元/天，超限即停。

---

## 15. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 用大模型做**过拟合机器** | 流畅的叙事掩盖 0 alpha | 试验计数 + 否决线 + 对照组 + 样本外 |
| **训练语料含未来** | 回测虚高 | 逐条抽取、不跨日总结、replay 只读缓存 |
| **提示词漂移** | 今天和昨天的"同一策略"不是一回事 | 版本号进缓存键、进审计、进事件表 |
| **成本失控** | 账单 | 日上限 + 缓存 + 只对增量新闻抽取 |
| **密钥泄露** | 安全 | 环境变量 + 掩码 + 不入库 |
| **过度信任** | 把模型当预言机 | 输出层只给"事实"，不给"建议"；README 明示 |

---

## 16. 交付物清单

| 文件 | 内容 | 阶段 |
|---|---|---|
| `docs/LLM_PRD.md` | 本文件 | L0 |
| `migrations/011_llm.sql` | `llm_call` / `llm_cache` | L0 |
| `app/models.py` | 四张表的 Core 定义 | L0+L1 |
| `app/config.py` | `LLMSettings`（默认关闭） | L0 |
| `app/llm/` | 类型 / 提示词注册表 / 提供方 / 存储 / 网关 | L0 |
| `app/cli.py` | `afc llm doctor/ping/stats/news-extract/eval/labels`、`afc research` | L0+L1 |
| `tests/test_llm_gateway.py` | 网关离线测试（29 例） | L0 |
| `config.example.yaml` | `llm:` 段落（带逐项中文说明） | L0 |
| `migrations/012_news_event.sql` | `news_event` / `research_trial` | L1 |
| `app/data/news_event.py` | 词表 + 提示词 v1 + 结构校验 + 引用校验 + 实体映射 + 抽取 + 因子聚合 | L1 |
| `app/analysis/event_eval.py` | IC / 显著性 / 否决线判定 / 标注对比 / 试验登记 | L1 |
| `tests/test_news_event.py` | 抽取契约测试（离线） | L1 |
| `tests/test_event_eval.py` | 统计与判定口径测试（离线） | L1 |
| `app/data/fund_profile.py` | 申购状态/规模/持有期核查 + 执行风险判定（数据源，非模型） | L2 |
| `migrations/013_fund_profile.sql` · `tests/test_fund_profile.py` | 资料快照表 + 36 例判定测试 | L2 |
| `app/llm/narrative.py` | 表述层 + **数字守卫** | L3 |
| `app/analysis/decision_audit.py` | 意图 vs 成交一致性审计 | L3 |
| `migrations/014_news_factor.sql` | `news_factor` 物化表 + `research_trial.subject` | L4 |
| `app/analysis/news_factor.py` | 因子物化 + **过线闸门**（`factor_approved`） | L4 |
| `app/strategies/news_event.py` | D 策略：受限 tilt（缺数据不交易） | L4 |
| `app/sim/runner.py` | 装配闸门（无 pass 试验则不装 D） | L4 |
| `app/sim/engine.py` | 因子注入（只注入决策日当天值，不做前值填充） | L4 |
| `tests/test_news_event_strategy.py` | D 策略 + 闸门 + 因子注入测试 | L4 |

---

## 17. 未决问题（Open Questions）

1. **去重口径**：同一事件被 7 家媒体报道，`evidence_span` 不同但语义相同。
   **L1 决定：先保持逐条**（聚类需要另一套语义判断，且会引入新的过拟合面），聚类放 L1.5。
2. **实体映射**：新闻写"华能国际"，库里也是"华能国际"→ 精确命中。
   **L1 决定：只做精确匹配**，映射不上就留空数组（`entities_json` 仍保存原名）。
   错映射比不映射危险——把利空记到另一只股票头上，比漏掉更难发现。
3. **个股级 vs 市场级**：**L1 决定：只做市场级** `direction`。
   个股级事件（公告）样本更稀，等市场级跑通再单独建表。
4. **本地模型质量**：7B 级别做事件抽取能否到 precision 0.70？**未验证**，
   必须用 `afc llm labels score` 实测；标注集未建立前不做任何承诺。
5. **D 账户资金**：从现有预算里切，还是新增？涉及真实资金分配，**需用户决定**。

---

## 附录 A：L1 定稿提示词草案（news_event v1）

> **附录 A 的提示词已按代码实现定稿**：权威版本在 `app/data/news_event.py`
> 的 `_SYSTEM` / `_USER_TEMPLATE`（`NEWS_EVENT_PROMPT`，当前 **version `v2`**，
> v1 因 direction 恒为 0 被替换，见 §7.6）。

| 约束 | 实现方式 |
|---|---|
| 只输出 JSON 对象 | 请求带 `response_format`；解析器容忍 ```json 围栏与前后废话，但**校验严格** |
| 逐条抽取 | 不跨日、不"结合上下文"——模型的上下文里含未来 |
| `evidence_span` 只准摘抄 | 解析后由 `evidence_ok` 做 NFKC + 去空白后的**子串校验**，对不上整条丢弃 |
| 枚举不接受 null | 草稿里的"不确定填 null"已改为：`direction=0`、`certainty=unknown`、`magnitude=1` |
| 不输出价格与建议 | 输出结构里没有价格字段，"目标价"无处可放 |

**代码侧校验**（`coerce_event_payload`，也是网关的 schema validator）：

- 数字字符串 `"1"` 可接受（表示形式差异）；布尔值 `True` **拒绝**
  ——Python 里 `True == 1`，不拦就会悄悄变成"方向=1"。
- 实体去重、单个截断 32 字、最多 10 个；空数组合法。
- 任一字段不在词表 → `EventValidationError` → 网关判为坏响应（降级 + **不写缓存**）。
- 引用校验在网关**之后**执行：格式合法但引用造假，同样不入库。

```python
def evidence_ok(span: str, source_text: str) -> bool:
    normalized = unicodedata.normalize("NFKC", span)   # 全角→半角
    normalized = re.sub(r"\s+", "", normalized)
    return len(normalized) >= 4 and normalized in re.sub(r"\s+", "", source_text).casefold()
```

---

## 附录 B：术语

| 术语 | 含义 |
|---|---|
| **证据层** | 把文本变成结构化事实的层；不产生交易信号 |
| **表述层** | 把结构化事实变成人话的层；不产生新事实 |
| **点时间（point-in-time）** | 只使用决策日及之前可得的信息 |
| **Rank IC** | 截面秩相关系数，衡量因子排序能力 |
| **deflated Sharpe** | 对"试了多次取最好"做惩罚的夏普比率 |
| **fallback** | 大模型不可用时回落到规则实现 |
| **replay** | 回放模式：只读缓存，绝不重新调用模型 |
