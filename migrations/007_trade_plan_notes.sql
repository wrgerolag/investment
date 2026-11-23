-- ===========================================================================
-- 007_trade_plan_notes.sql  补齐条件单执行所需的三段说明
-- ---------------------------------------------------------------------------
-- 为什么需要：
--   `OrderPlan` 里有三段**本来就该给用户看**的说明，但落库时被丢掉了，
--   于是 CLI 文本里有、网页上看不到：
--
--     stop_basis   止损是怎么定的（"2×ATR" 还是"触发了最小止损距离下限"）
--     trailing_note 剩余仓位怎么跟（从最高点回撤多少离场）
--     entry_style  入场方式（回调限价 / 突破 / 现价）
--
--   这三段不是装饰：
--     * 不知道止损依据，用户无法判断"这个止损为什么离我这么近"
--     * 不知道跟踪止盈规则，用户会把 1/3 仓位止盈后**剩下的仓位忘记管**
--     * 不知道入场方式，用户可能把"等回踩"当成"马上买"
--
-- 约定同前：UTF-8、IF NOT EXISTS 幂等、可重复执行。
-- ===========================================================================

ALTER TABLE trade_plan
    ADD COLUMN IF NOT EXISTS stop_basis    TEXT,
    ADD COLUMN IF NOT EXISTS trailing_note TEXT,
    ADD COLUMN IF NOT EXISTS entry_style   VARCHAR(16);

COMMENT ON COLUMN trade_plan.stop_basis IS
    '止损依据：如「2×ATR（0.1540）」或「1.5×ATR 只有 0.10%，低于最小止损距离，已放宽」';
COMMENT ON COLUMN trade_plan.trailing_note IS
    '剩余仓位的跟踪止盈规则；不给这段用户会忘记管剩下的仓位';
COMMENT ON COLUMN trade_plan.entry_style IS
    '入场方式：pullback 回调限价 / breakout 突破 / market 现价';
