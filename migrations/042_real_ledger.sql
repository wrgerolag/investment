-- ===========================================================================
-- 042_real_ledger.sql  真实账本（2026-11-28）
--
-- 设计见 docs/design/real-ledger.md。五张表：
--   real_account            账户主档（别名、启用日、期初现金）
--   real_event              统一事件流（成交 + 现金事件，event_id 账户内唯一）
--   real_snapshot           每日权益（现金/市值/总权益/估值状态）
--   real_position_snapshot  每日持仓（含券商对账数量与可卖数量）
--   real_day_lock           日终对账结果（是否通过、差额、锁定时间）
--
-- 为什么事件流只有一张表：交割单本来就是一条时间序列，成交与出入金共用
-- `kind` 区分，按 `event_date` 排序回放即可。拆成两张表反而要在回放时做归并，
-- 且「同一天先入金还是先买入」的次序会丢。
--
-- 幂等：`real_event` 按 (account_alias, event_id) 唯一，重复导入不翻倍；
--       快照按 (account_alias, trade_date) 覆盖写。
--
-- 口径要点：
--   * 估值用**不复权收盘价**（持仓市值就是股数 × 成交价口径的价格）；
--   * 缺价的日期不写 total_equity，status 记 'incomplete'（fail-closed，
--     绝不回退成本价——那会造出「账面永远不亏」）；
--   * `amount` 对现金事件是**正数**，方向由 kind 决定；成交的现金流由
--     shares × price 与 fee 推出，不重复记 amount。
--
-- 回滚见 migrations/rollback/042_down.sql。
-- ===========================================================================

CREATE TABLE IF NOT EXISTS real_account (
    account_alias   VARCHAR(32)   NOT NULL,
    broker          VARCHAR(32),
    start_date      DATE          NOT NULL,
    initial_cash    NUMERIC(18,2) NOT NULL DEFAULT 0,
    acct_fingerprint VARCHAR(16),
    note            TEXT,
    created_at      TIMESTAMP     NOT NULL DEFAULT now(),
    CONSTRAINT pk_real_account PRIMARY KEY (account_alias),
    CONSTRAINT ck_real_account_cash CHECK (initial_cash >= 0)
);

COMMENT ON COLUMN real_account.acct_fingerprint IS '资金账号 sha256 前 12 位，仅用于同账户校验，不落原始账号';

CREATE TABLE IF NOT EXISTS real_event (
    id              BIGSERIAL     NOT NULL,
    account_alias   VARCHAR(32)   NOT NULL,
    event_id        VARCHAR(64)   NOT NULL,
    event_date      DATE          NOT NULL,
    kind            VARCHAR(16)   NOT NULL,
    code            VARCHAR(16),
    asset_type      VARCHAR(16),
    shares          NUMERIC(18,4),
    price           NUMERIC(18,6),
    fee             NUMERIC(18,2) NOT NULL DEFAULT 0,
    amount          NUMERIC(18,2),
    plan_id         VARCHAR(64),
    note            TEXT,
    raw             JSONB,
    created_at      TIMESTAMP     NOT NULL DEFAULT now(),
    CONSTRAINT pk_real_event PRIMARY KEY (id),
    CONSTRAINT ux_real_event_account_event UNIQUE (account_alias, event_id),
    CONSTRAINT fk_real_event_account FOREIGN KEY (account_alias)
        REFERENCES real_account (account_alias) ON DELETE CASCADE,
    CONSTRAINT ck_real_event_kind CHECK (
        kind IN ('deposit', 'withdraw', 'buy', 'sell', 'dividend', 'interest', 'fee', 'adjust')
    ),
    -- 成交必须有代码/数量/价格；现金事件必须有金额。
    CONSTRAINT ck_real_event_trade CHECK (
        kind NOT IN ('buy', 'sell')
        OR (code IS NOT NULL AND asset_type IS NOT NULL AND shares IS NOT NULL AND price IS NOT NULL)
    ),
    CONSTRAINT ck_real_event_cash CHECK (
        kind IN ('buy', 'sell', 'adjust') OR amount IS NOT NULL
    ),
    CONSTRAINT ck_real_event_shares_positive CHECK (
        kind NOT IN ('buy', 'sell') OR shares > 0
    ),
    CONSTRAINT ck_real_event_fee_nonneg CHECK (fee >= 0)
);

CREATE INDEX IF NOT EXISTS idx_real_event_account_date
    ON real_event (account_alias, event_date, id);

CREATE TABLE IF NOT EXISTS real_snapshot (
    account_alias   VARCHAR(32)   NOT NULL,
    trade_date      DATE          NOT NULL,
    cash            NUMERIC(18,2),
    market_value    NUMERIC(18,2),
    total_equity    NUMERIC(18,2),
    position_count  INTEGER,
    status          VARCHAR(16)   NOT NULL DEFAULT 'complete',
    source          VARCHAR(16)   NOT NULL DEFAULT 'computed',
    note            TEXT,
    created_at      TIMESTAMP     NOT NULL DEFAULT now(),
    CONSTRAINT pk_real_snapshot PRIMARY KEY (account_alias, trade_date),
    CONSTRAINT fk_real_snapshot_account FOREIGN KEY (account_alias)
        REFERENCES real_account (account_alias) ON DELETE CASCADE,
    CONSTRAINT ck_real_snapshot_status CHECK (status IN ('complete', 'incomplete')),
    CONSTRAINT ck_real_snapshot_source CHECK (source IN ('computed', 'statement')),
    -- complete 必须有权益；incomplete 允许为空（缺价时故意不写）
    CONSTRAINT ck_real_snapshot_equity CHECK (
        status <> 'complete' OR total_equity IS NOT NULL
    )
);

CREATE TABLE IF NOT EXISTS real_position_snapshot (
    account_alias   VARCHAR(32)   NOT NULL,
    trade_date      DATE          NOT NULL,
    code            VARCHAR(16)   NOT NULL,
    asset_type      VARCHAR(16)   NOT NULL,
    shares          NUMERIC(18,4) NOT NULL,
    broker_shares   NUMERIC(18,4),
    sellable_shares NUMERIC(18,4),
    close           NUMERIC(18,6),
    market_value    NUMERIC(18,2),
    cost_price      NUMERIC(18,6),
    CONSTRAINT pk_real_position_snapshot PRIMARY KEY (account_alias, trade_date, code, asset_type),
    CONSTRAINT fk_real_position_snapshot_account FOREIGN KEY (account_alias)
        REFERENCES real_account (account_alias) ON DELETE CASCADE,
    CONSTRAINT ck_real_position_snapshot_shares CHECK (shares >= 0)
);

CREATE TABLE IF NOT EXISTS real_day_lock (
    account_alias   VARCHAR(32)   NOT NULL,
    trade_date      DATE          NOT NULL,
    broker_cash     NUMERIC(18,2) NOT NULL,
    broker_available_cash NUMERIC(18,2),
    cash_diff       NUMERIC(18,2),
    shares_diff     INTEGER,
    status          VARCHAR(16)   NOT NULL,
    note            TEXT,
    locked_at       TIMESTAMP     NOT NULL DEFAULT now(),
    CONSTRAINT pk_real_day_lock PRIMARY KEY (account_alias, trade_date),
    CONSTRAINT fk_real_day_lock_account FOREIGN KEY (account_alias)
        REFERENCES real_account (account_alias) ON DELETE CASCADE,
    CONSTRAINT ck_real_day_lock_status CHECK (status IN ('reconciled', 'mismatch'))
);

CREATE INDEX IF NOT EXISTS idx_real_day_lock_status
    ON real_day_lock (account_alias, status, trade_date);
