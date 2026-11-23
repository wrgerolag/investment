# 验收清单：数据源按资产类型排序 + 基金/ETF 快照补齐

- [x] 配置默认顺序：股票/ETF/指数最后一档是 efinance，fund 仅 akshare
- [x] 注册表 `available(asset_type=...)` 按资产排序，未知资产回落全局
- [x] akshare 股票新浪优先、ETF none 新浪优先、指数新浪/腾讯优先
- [x] ETF qfq 失败时不调用新浪、不冒充
- [x] 空响应仍记为失败（no_data=False）
- [x] 雪球指数统一 `adjust="none"`
- [x] baostock 黑名单只被熔断临时跳过，冷却后回到候选列表
- [x] 基金本地净值回填函数与 universe_fund 步骤接线
- [x] 全量测试：1946 passed / 8 skipped
- [x] 基线快照写入 `logs/source-priority-status.json`
- [x] 网络探测完成（每类资产的实际命中源）
- [x] ETF 收益快照补到 2026-11-20
- [x] 基金收益快照补到 2026-11-20
- [x] 覆盖率复查（fund / etf 分开）
- [x] 换源口径差异复查（ETF qfq vs 新浪 none、股票雪球 qfq vs 东财 qfq）
- [x] 新鲜度闸门不再报「基金池未就绪」
- [x] 最终报告
