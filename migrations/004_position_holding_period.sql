-- ===========================================================================
-- 004_position_holding_period.sql  持仓最短持有期（锁定期）
-- ---------------------------------------------------------------------------
-- 为什么需要：
--   **场外基金的封闭期是硬约束，不是可选项。**
--   持有期基金 / 定开基金在封闭期内根本不能赎回——用户持仓里的 018846
--   （华泰柏瑞）就有 **6 个月锁定期**。
--
--   不建模会导出两类错误建议：
--     1. 让用户在锁定期内"卖出"——**实际做不到**，方案不可执行；
--     2. 因为资金被锁住而无法给其他机会加仓，程序却不知道为什么，
--        于是反复建议加仓一个已经满仓且卖不掉的品种。
--
--   同时它也是**赎回费的判断依据**（持有期不足费率更高），
--   与 trading.fund_redemption_free_days 配合使用。
--
-- 约定同前：UTF-8、IF NOT EXISTS 幂等、可重复执行。
-- ===========================================================================

-- portfolio：真实持仓的最短持有期
ALTER TABLE portfolio
    ADD COLUMN IF NOT EXISTS min_holding_days INTEGER NOT NULL DEFAULT 0;

COMMENT ON COLUMN portfolio.min_holding_days IS
    '最短持有期（天），0=随时可赎回；场外持有期/定开基金的封闭期';

-- sim_position：模拟仓也带持有期，才能验证"锁定期内不许卖"的策略行为
-- （模拟仓目前只做股票/ETF/普通开放式基金，字段保留以避免两条路径结构分叉）
ALTER TABLE sim_position
    ADD COLUMN IF NOT EXISTS min_holding_days INTEGER NOT NULL DEFAULT 0;

COMMENT ON COLUMN sim_position.min_holding_days IS
    '最短持有期（天），0=随时可赎回';

-- 便于按"是否有锁定"筛选
CREATE INDEX IF NOT EXISTS ix_portfolio_holding_lock
    ON portfolio (min_holding_days)
    WHERE min_holding_days > 0;
