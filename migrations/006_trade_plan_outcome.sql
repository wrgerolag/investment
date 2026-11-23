-- ===========================================================================
-- 006_trade_plan_outcome.sql  推荐兑现追踪
-- ---------------------------------------------------------------------------
-- 为什么需要：
--   交易计划与"选股建议"有本质区别——**它是条件单**：
--   只有价格真的走到触发价，这笔交易才发生。
--   触发价没到就是"没成交"，不是"赚了/亏了"。
--
--   不追踪的话，用户无法回答任何关键问题：
--     * 我按这个价格挂单，成交了吗？
--     * 挂了 10 条，有几条真能买到？
--     * 止损被打掉几次？止盈呢？
--     * 止损被打掉后价格是继续跌（止损有效）还是涨回去了（**ATR 倍数偏紧**）？
--
--   最后一条是"ATR 倍数选得对不对"的**唯一证据**。2×ATR 太紧会被反复扫损，
--   太松则单笔亏太多——只有回放真实行情才知道该往哪调。
--
-- 判定规则（保守优先）：
--   一天内既触及止损又触及止盈时，日线**无法判断先后**，
--   按最坏情况记为止损。高估胜率比低估更危险。
--
-- 约定同前：UTF-8、IF NOT EXISTS 幂等、可重复执行。
-- ===========================================================================

ALTER TABLE trade_plan
    ADD COLUMN IF NOT EXISTS filled       BOOLEAN,
    ADD COLUMN IF NOT EXISTS fill_date    DATE,
    ADD COLUMN IF NOT EXISTS fill_price   NUMERIC(20,6),
    ADD COLUMN IF NOT EXISTS outcome      VARCHAR(16),
    ADD COLUMN IF NOT EXISTS outcome_json TEXT,
    ADD COLUMN IF NOT EXISTS realized_pct NUMERIC(8,4),
    ADD COLUMN IF NOT EXISTS checked_at   DATE;

COMMENT ON COLUMN trade_plan.filled IS
    '触发价是否真的达到过；False = 没成交（**没成交不是亏损**）';
COMMENT ON COLUMN trade_plan.outcome IS
    'pending 观察中 / not_filled 未成交 / stopped 已止损 / taken_profit 已止盈 / expired 到期结算';
COMMENT ON COLUMN trade_plan.realized_pct IS
    '已平仓收益率；**未成交时为 NULL**（不是 0——没仓位就没有收益）';
COMMENT ON COLUMN trade_plan.checked_at IS
    '最近一次追踪到的交易日，用于判断追踪是否过期';

-- 追踪查询按 (kind, outcome) 汇总，也按 plan_date 回看
CREATE INDEX IF NOT EXISTS idx_trade_plan_outcome
    ON trade_plan (kind, outcome)
    WHERE outcome IS NOT NULL;
