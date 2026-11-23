-- ===========================================================================
-- 024_plan_outcome_closed_actual.sql  兑现结局新增 closed_actual（仅元数据）
-- ---------------------------------------------------------------------------
-- 为什么需要：
--   真实成交轨（outcome_source='actual'）只有用户录入的买卖流水，
--   **无法验证**这笔卖出是止损、止盈还是手动了结。
--   原实现只要「卖出份额 >= 买入份额」就无条件标 taken_profit，
--   于是**亏钱平仓也显示「已止盈」**。
--
--   现改为：已平仓一律记 closed_actual，中文标签
--   「已平仓（真实成交，未判定了结机制）」，CLI 符号用空心圆 ○
--   （✓ 留给行情回放判定的止盈）。胜率/盈亏因子/平均收益按 return_pct
--   的符号算，与结局标签无关，因此不受影响。
--
--   本迁移**只改列注释**，不动任何数据：closed_actual 长度 13，
--   现有 VARCHAR(16) 容得下，无需改类型。
--   口径见 docs/TRADING_STANDARDS.md §10、docs/deferred-landing-design-2026-11-18.md §5.4。
--
-- 约定同前：UTF-8、幂等、可重复执行。注释无回滚需求（不改数据）。
-- ===========================================================================

COMMENT ON COLUMN trade_plan.outcome IS
    'pending/not_filled/stopped/taken_profit/trailing_exit/time_stop/expired/'
    'expired_plan（超TTL作废）/closed_actual（真实成交已平仓，不推断止盈止损机制）';