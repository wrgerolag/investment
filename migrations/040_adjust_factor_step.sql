-- ===========================================================================
-- 040_adjust_factor_step.sql  后复权阶梯因子（方案 A，2026-11-24）
--
-- 为什么需要（docs/design/data-package-import.md §7.2）
--   037 数据包里的「后复权因子」是逐日序列（后复权价/不复权价），实测逐日波动
--   （000002 三年窗口 723/723 天都在变，且有 173 天单日跌幅 >0.5%），按
--   qfq = raw × f / f(last) 现算会把因子噪声注入所有指标：20 日动量差 14.8%、
--   60 日波动差 14.3%、MACD 差 16.1%（中位数）。因此切读被冻结，改用方案 A：
--
--     baostock.query_adjust_factor 的「除权除息日阶梯因子」：
--       hfq(t) = raw(t) × backAdjustFactor(t)
--       qfq(t) = raw(t) × f(t) / f(last)
--     与库内既有 qfq 的价格相对差中位数 9.3e-8（50 只样本），是一个可验证、
--     可增量维护的独立因子源。
--
-- 本迁移只加表，不动既有数据：
--   1. adj_factor_step：阶梯行（每个除权除息日一行，不是逐日）；
--   2. adj_factor_build：重建台账（断点续跑、异常定位）。
--   adj_factor（037 的逐日因子表）暂时保留，等双读验证通过后再决定归档。
--
-- 注意：baostock 的因子并不总是「只增不减」（000002 在 1991-04-02、1991-04-16、
-- 2020-11-19、2025-01-09 出现下降），这些是源数据事实，不做 cumulative-max 修复——
-- 库内既有 qfq 本来就含同样的跳变，修复会改变全部历史数值。
--
-- 回滚见 migrations/rollback/040_down.sql。
-- ===========================================================================

CREATE TABLE IF NOT EXISTS adj_factor_step (
    code        VARCHAR(32)    NOT NULL,
    asset_type  VARCHAR(16)    NOT NULL,
    trade_date  DATE           NOT NULL,
    hfq_factor  NUMERIC(24,12) NOT NULL,
    src         VARCHAR(24)    NOT NULL DEFAULT 'baostock',
    updated_at  TIMESTAMP      NOT NULL DEFAULT now(),
    CONSTRAINT pk_adj_factor_step PRIMARY KEY (code, asset_type, trade_date),
    CONSTRAINT ck_adj_factor_step_pos  CHECK (hfq_factor > 0),
    CONSTRAINT ck_adj_factor_step_type CHECK (asset_type IN ('stock', 'etf'))
);

COMMENT ON TABLE  adj_factor_step            IS '后复权阶梯因子（baostock query_adjust_factor，只在除权除息日一行）';
COMMENT ON COLUMN adj_factor_step.trade_date IS '除权除息日（dividOperateDate）：该日起使用新的累计因子';
COMMENT ON COLUMN adj_factor_step.hfq_factor IS '累计后复权因子 backAdjustFactor；hfq = raw × f，qfq(t) = raw(t) × f(t) / f(last)';

CREATE INDEX IF NOT EXISTS idx_adj_factor_step_code ON adj_factor_step (code, asset_type, trade_date);

CREATE TABLE IF NOT EXISTS adj_factor_build (
    code        VARCHAR(32) NOT NULL,
    asset_type  VARCHAR(16) NOT NULL,
    status      VARCHAR(16) NOT NULL DEFAULT 'pending',
    n_steps     INTEGER     NOT NULL DEFAULT 0,
    first_date  DATE,
    last_date   DATE,
    note        TEXT,
    attempts    INTEGER     NOT NULL DEFAULT 0,
    updated_at  TIMESTAMP   NOT NULL DEFAULT now(),
    CONSTRAINT pk_adj_factor_build PRIMARY KEY (code, asset_type),
    CONSTRAINT ck_adj_factor_build_status
        CHECK (status IN ('pending', 'done', 'no_events', 'unsupported', 'error'))
);

COMMENT ON TABLE  adj_factor_build        IS '阶梯因子重建台账：一个 (code, asset_type) 一行，支持断点续跑与异常定位';
COMMENT ON COLUMN adj_factor_build.status IS 'done=已写入阶梯；no_events=源返回 0 行（视为无公司行动，因子 1.0）；unsupported=源不支持（如北交所）；error=接口失败待重试';

CREATE INDEX IF NOT EXISTS idx_adj_factor_build_status ON adj_factor_build (status);
