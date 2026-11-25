-- ===========================================================================
-- 041_bt_tables.sql  全市场回测表（2026-11-25）
--
-- 设计见 docs/design/full-market-backtest.md §11。五张表：
--   bt_run      一次回测一行（参数、宇宙条件、状态、摘要）；
--   bt_equity   逐日净值（含基准归一化值与回撤）；
--   bt_holding  逐日持仓（含建仓日与建仓价，用于 T+1 与持有期统计）；
--   bt_trade    成交流水（含未成交记录：涨停放弃、跌停顺延、碎单）；
--   bt_day      逐日决策台账（regime、目标仓位、待执行目标 JSON）。
--
-- 幂等/续跑约定：
--   * equity/holding/day 按 (run_id, trade_date) / (run_id, trade_date, code) 覆盖写；
--   * trade 按 (run_id, seq) 覆盖写，seq 在 run 内单调递增；
--   * 因此「同一 run 重跑同一区间」结果完全一致（验收红线：bt_equity 全表 hash 相同）。
--
-- 回滚见 migrations/rollback/041_down.sql。
-- ===========================================================================

CREATE TABLE IF NOT EXISTS bt_run (
    run_id          VARCHAR(32)  NOT NULL,
    name            VARCHAR(96)  NOT NULL DEFAULT '',
    policy          VARCHAR(32)  NOT NULL,
    params          TEXT,
    universe_spec   TEXT,
    cash_start      NUMERIC(20,6) NOT NULL,
    start_date      DATE         NOT NULL,
    end_date        DATE         NOT NULL,
    benchmark       VARCHAR(16),
    code_version    VARCHAR(16)  NOT NULL,
    status          VARCHAR(16)  NOT NULL DEFAULT 'running',
    summary         TEXT,
    notes           TEXT,
    created_at      TIMESTAMP    NOT NULL DEFAULT now(),
    finished_at     TIMESTAMP,
    CONSTRAINT pk_bt_run PRIMARY KEY (run_id),
    CONSTRAINT ck_bt_run_status CHECK (status IN ('running', 'done', 'failed'))
);

CREATE INDEX IF NOT EXISTS idx_bt_run_policy ON bt_run (policy, created_at);

CREATE TABLE IF NOT EXISTS bt_equity (
    run_id          VARCHAR(32)  NOT NULL,
    trade_date      DATE         NOT NULL,
    equity          NUMERIC(20,6) NOT NULL,
    cash            NUMERIC(20,6) NOT NULL,
    market_value    NUMERIC(20,6) NOT NULL,
    positions       INTEGER      NOT NULL DEFAULT 0,
    benchmark       NUMERIC(18,6),
    drawdown        NUMERIC(12,8),
    CONSTRAINT pk_bt_equity PRIMARY KEY (run_id, trade_date)
);

CREATE TABLE IF NOT EXISTS bt_holding (
    run_id          VARCHAR(32)  NOT NULL,
    trade_date      DATE         NOT NULL,
    code            VARCHAR(16)  NOT NULL,
    asset_type      VARCHAR(8)   NOT NULL,
    shares          NUMERIC(20,4) NOT NULL,
    price           NUMERIC(20,6) NOT NULL,
    weight          NUMERIC(12,8) NOT NULL,
    entry_date      DATE,
    entry_price     NUMERIC(20,6),
    score           NUMERIC(18,6),
    CONSTRAINT pk_bt_holding PRIMARY KEY (run_id, trade_date, code, asset_type)
);

CREATE TABLE IF NOT EXISTS bt_trade (
    run_id          VARCHAR(32)  NOT NULL,
    seq             INTEGER      NOT NULL,
    trade_date      DATE         NOT NULL,
    code            VARCHAR(16)  NOT NULL,
    asset_type      VARCHAR(8)   NOT NULL,
    side            VARCHAR(8)   NOT NULL,
    price           NUMERIC(20,6) NOT NULL,
    shares          NUMERIC(20,4) NOT NULL,
    amount          NUMERIC(20,6) NOT NULL,
    commission      NUMERIC(20,6) NOT NULL DEFAULT 0,
    stamp_tax       NUMERIC(20,6) NOT NULL DEFAULT 0,
    transfer_fee    NUMERIC(20,6) NOT NULL DEFAULT 0,
    slippage_cost   NUMERIC(20,6) NOT NULL DEFAULT 0,
    total_fee       NUMERIC(20,6) NOT NULL DEFAULT 0,
    reason          VARCHAR(32)  NOT NULL DEFAULT '',
    status          VARCHAR(16)  NOT NULL DEFAULT 'filled',
    score           NUMERIC(18,6),
    target_weight   NUMERIC(12,8),
    CONSTRAINT pk_bt_trade PRIMARY KEY (run_id, seq),
    CONSTRAINT ck_bt_trade_side CHECK (side IN ('buy', 'sell'))
);

CREATE INDEX IF NOT EXISTS idx_bt_trade_date ON bt_trade (run_id, trade_date);

CREATE TABLE IF NOT EXISTS bt_day (
    run_id          VARCHAR(32)  NOT NULL,
    trade_date      DATE         NOT NULL,
    regime          VARCHAR(48)  NOT NULL DEFAULT '',
    gross_target    NUMERIC(12,8) NOT NULL DEFAULT 0,
    n_targets       INTEGER      NOT NULL DEFAULT 0,
    n_fills         INTEGER      NOT NULL DEFAULT 0,
    turnover        NUMERIC(12,8) NOT NULL DEFAULT 0,
    notes           TEXT,
    CONSTRAINT pk_bt_day PRIMARY KEY (run_id, trade_date)
);

COMMENT ON TABLE bt_run     IS '全市场回测：一次运行（参数/宇宙/状态/摘要）';
COMMENT ON TABLE bt_equity  IS '全市场回测：逐日净值与回撤';
COMMENT ON TABLE bt_holding IS '全市场回测：逐日持仓';
COMMENT ON TABLE bt_trade   IS '全市场回测：成交流水（含未成交记录）';
COMMENT ON TABLE bt_day     IS '全市场回测：逐日决策台账（regime/目标仓位/待执行目标）';
