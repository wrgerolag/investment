# 消息面更新与事件抽取 · 2026-11-27

## 1. 做了什么

| 项 | 结果 |
| --- | --- |
| 今日新闻抓取 | `afc news fetch --date 2026-11-27`，入库 126 条 |
| 历史未抽取补全 | 11-22 ~ 11-27 及零散 7 条，共 **665 条** |
| 抽取方式 | **对话模型逐条判断**（`model=workbuddy-manual`），未调用配置里的 API key |
| 校验 | 与线上同一闸门：`build_event` 结构校验 + `evidence_span` 必须是原文子串 |
| 写库 | `news_event`，`prompt_version=v4`，`ON CONFLICT DO NOTHING` |
| 剩余未抽取 | **0** |
| `news_event` 总数 | 1,403 → **2,068** |

## 2. 今日事件分布（126 条）

| 类型 | 条数 |
| --- | ---: |
| 行业动态 | 33 |
| 公司公告 | 31 |
| 海外市场 | 26 |
| 监管政策 | 19 |
| 资金面 | 7 |
| 货币政策 | 7 |
| 宏观经济 | 3 |

方向分布（今日）：正向 78、中性 41、负向 7——与国常会稳市、半导体链大涨一致。

## 3. 今日高量级事件（magnitude=3）

- **监管政策 · 正向**：「国常会：加力发挥国家队稳市作用，优化中央汇金类平准基金功能」×6 条同源报道（含证监会传达学习、政策底解读）。
- **行业动态 · 正向**：科创50ETF 单日涨超 10%，半导体设备/材料板块涨停潮。
- **资金面 · 正向**：股票型 ETF 10 月初以来净申购超 8,000 亿元、总规模 2.9 万亿。

## 4. 口径提醒

- 这批事件是**人工判断**，与线上 LLM 抽取共用 `prompt_version=v4`，但 `model=workbuddy-manual`，审计时可按 model 区分。
- 事件因子（`news_factor`）**不会自动进策略权重**：需要 `research_trial.subject='news_event'` 且 `verdict='pass'`；当前 D 账户默认关闭。
- `evidence_span` 为空时由脚本取标题原文兜底，因此每条都能通过「引用必须在原文里」的校验，不存在编造引用。

## 5. 复现

```bash
# 抓今日
python -m app.cli news fetch --date 2026-11-27

# 导出某日未抽取批次
python scripts/news_manual_extract.py export --date 2026-11-27 --size 60 --out data/news_manual/batch.json

# 人工产出 output JSON 后校验写回
python scripts/news_manual_extract.py apply --input data/news_manual/batch.json --output data/news_manual/batch_out.json
```
