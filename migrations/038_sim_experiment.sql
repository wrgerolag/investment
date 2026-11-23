-- 038_sim_experiment.sql
-- 模拟仓实验臂：实验 / 臂 / 统一评估三张表，外加 sim_account.kind。
-- 设计见 docs/design/sim-experiment-lab.md §2；不加外键（与全仓约定一致）。

CREATE TABLE IF NOT EXISTS sim_experiment (
    id            VARCHAR(48)  PRIMARY KEY,
    name          VARCHAR(128) NOT NULL,
    hypothesis    TEXT         NOT NULL,
    kpi           VARCHAR(64)  NOT NULL,
    decision_rule TEXT         NOT NULL,
    pool          VARCHAR(32)  NOT NULL,
    window_start  DATE         NOT NULL,
    window_end    DATE         NOT NULL,
    initial_cash  NUMERIC(20,6) NOT NULL,
    status        VARCHAR(16)  NOT NULL DEFAULT 'draft',
    sample_out    BOOLEAN      NOT NULL DEFAULT FALSE,
    created_at    TIMESTAMP    DEFAULT now(),
    notes         TEXT,
    CONSTRAINT ck_exp_window CHECK (window_end > window_start)
);

CREATE INDEX IF NOT EXISTS idx_sim_experiment_status
    ON sim_experiment (status, created_at);

CREATE TABLE IF NOT EXISTS sim_experiment_arm (
    experiment_id VARCHAR(48) NOT NULL,
    account_id    VARCHAR(64) NOT NULL,
    strategy      VARCHAR(64) NOT NULL,
    params_json   TEXT,
    param_hash    VARCHAR(32) NOT NULL,
    overrides     JSONB,
    status        VARCHAR(16) NOT NULL DEFAULT 'pending',
    fail_reason   TEXT,
    PRIMARY KEY (experiment_id, account_id),
    CONSTRAINT uq_arm_hash UNIQUE (experiment_id, param_hash),
    CONSTRAINT ck_arm_status CHECK (status IN ('pending','running','done','failed','skipped'))
);

CREATE INDEX IF NOT EXISTS idx_sim_experiment_arm_account
    ON sim_experiment_arm (account_id);

CREATE TABLE IF NOT EXISTS sim_arm_metrics (
    account_id       VARCHAR(64) PRIMARY KEY,
    experiment_id    VARCHAR(48) NOT NULL,
    window_start     DATE,
    window_end       DATE,
    total_return     NUMERIC(12,6),
    annual_return    NUMERIC(12,6),
    benchmark_return NUMERIC(12,6),
    excess_return    NUMERIC(12,6),
    sharpe           NUMERIC(12,6),
    dsr              NUMERIC(12,6),
    max_drawdown     NUMERIC(12,6),
    volatility       NUMERIC(12,6),
    ir               NUMERIC(12,6),
    win_rate         NUMERIC(12,6),
    turnover         NUMERIC(12,6),
    fee_ratio        NUMERIC(12,6),
    trades           INTEGER,
    gap_days         INTEGER,
    computed_at      TIMESTAMP DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_sim_arm_metrics_experiment
    ON sim_arm_metrics (experiment_id);

ALTER TABLE sim_account ADD COLUMN IF NOT EXISTS kind VARCHAR(16) NOT NULL DEFAULT 'production';

ALTER TABLE sim_account DROP CONSTRAINT IF EXISTS ck_sim_account_kind;
ALTER TABLE sim_account ADD CONSTRAINT ck_sim_account_kind
    CHECK (kind IN ('production','experiment'));
