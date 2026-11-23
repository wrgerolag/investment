-- ===========================================================================
-- 037_package_import.sql  离线数据包导入：新列 + 四张表
--
-- 为什么需要（docs/design/data-package-import.md §5）
--   数据包（全A日K / ETF 日线 / 后复权因子）比现有抓取链多三类事实：
--     1. pre_close：pct_chg 自洽校验与次日涨跌停判断要用；
--     2. 后复权累计因子（adj_factor）：canonical 只存不复权价 + 固定锚点因子，
--        前复权由读取层现算——这样历史行不会因新分红被改写；
--     3. 估值 / ETF 扩展字段：读它的人（选股、温度）与读 OHLCV 的人不同，
--        拆成两张表，避免把 1,900 万行 daily_bars 宽化。
--
-- 本迁移只加列/加表，不动既有数据。依赖 036 已把唯一键升级为
-- (asset_type, code, trade_date, adjust)，否则 000905 这类指数/股票重码会撞键。
--
-- src 与既有 source 的分工：
--   source = 历史采集通道（baostock / xueqiu / akshare / tencent_qfq …）；
--   src    = 037 之后的写入通道（pkg:stock-daily / pkg:etf-factor …）。
--   两者并存，新代码以 src 为准；不重命名 source，避免动既有一千六百万行。
--
-- 回滚见 migrations/rollback/037_down.sql。
-- ===========================================================================

-- 步骤 1：daily_bars 补两列 ------------------------------------------------
ALTER TABLE daily_bars ADD COLUMN IF NOT EXISTS pre_close NUMERIC(20,6);
ALTER TABLE daily_bars ADD COLUMN IF NOT EXISTS src       VARCHAR(24);

COMMENT ON COLUMN daily_bars.pre_close IS '昨收价（不复权口径，用于 pct_chg 校验与涨跌停判断）';
COMMENT ON COLUMN daily_bars.src       IS '写入通道：pkg:stock-daily / pkg:etf-daily / sync / …（区分于历史采集通道 source）';

-- 步骤 2：后复权累计因子 ---------------------------------------------------
CREATE TABLE IF NOT EXISTS adj_factor (
    code       VARCHAR(32)   NOT NULL,
    asset_type VARCHAR(16)   NOT NULL,
    trade_date DATE          NOT NULL,
    hfq_factor NUMERIC(24,12) NOT NULL,
    src        VARCHAR(24)   DEFAULT 'pkg',
    updated_at TIMESTAMP     DEFAULT now(),
    CONSTRAINT pk_adj_factor PRIMARY KEY (code, asset_type, trade_date),
    CONSTRAINT ck_adj_factor_pos CHECK (hfq_factor > 0)
);

COMMENT ON TABLE  adj_factor             IS '后复权累计因子（锚点 = 上市首日 1.0，只增不减；前复权由读取层现算）';
COMMENT ON COLUMN adj_factor.hfq_factor   IS '累计因子：raw × factor = 后复权价；qfq(t) = raw(t) × f(t) / f(last)';

-- 步骤 3：估值字段 ---------------------------------------------------------
CREATE TABLE IF NOT EXISTS daily_valuation (
    code          VARCHAR(32) NOT NULL,
    asset_type    VARCHAR(16) NOT NULL,
    trade_date    DATE        NOT NULL,
    turnover      NUMERIC(12,6),
    turnover_free NUMERIC(12,6),
    volume_ratio  NUMERIC(12,6),
    pe            NUMERIC(20,6),
    pe_ttm        NUMERIC(20,6),
    pb            NUMERIC(20,6),
    ps            NUMERIC(20,6),
    ps_ttm        NUMERIC(20,6),
    dv_yield      NUMERIC(12,6),
    dv_ttm        NUMERIC(12,6),
    total_share   NUMERIC(24,4),
    float_share   NUMERIC(24,4),
    free_share    NUMERIC(24,4),
    total_mv      NUMERIC(24,4),
    circ_mv       NUMERIC(24,4),
    src           VARCHAR(24) DEFAULT 'pkg',
    updated_at    TIMESTAMP   DEFAULT now(),
    CONSTRAINT pk_daily_valuation PRIMARY KEY (code, asset_type, trade_date)
);

COMMENT ON TABLE daily_valuation IS '全A日K 附带的估值/股本/市值字段（单位已换算成股与元）';

-- 步骤 4：ETF 扩展字段 -----------------------------------------------------
CREATE TABLE IF NOT EXISTS etf_daily_ext (
    code          VARCHAR(32) NOT NULL,
    trade_date    DATE        NOT NULL,
    limit_up      NUMERIC(20,6),
    limit_down    NUMERIC(20,6),
    nav           NUMERIC(20,6),
    acc_nav       NUMERIC(20,6),
    discount_rate NUMERIC(12,6),
    total_assets  NUMERIC(24,4),
    total_shares  NUMERIC(24,4),
    updated_at    TIMESTAMP   DEFAULT now(),
    CONSTRAINT pk_etf_daily_ext PRIMARY KEY (code, trade_date)
);

COMMENT ON TABLE etf_daily_ext IS 'ETF 日线独有字段：涨跌停价、净值、折溢价、规模（数据包 ETF 日线 18 列里的后 8 列）';

-- 步骤 5：导入台账 ---------------------------------------------------------
CREATE TABLE IF NOT EXISTS import_run (
    id           BIGSERIAL PRIMARY KEY,
    kind         VARCHAR(24) NOT NULL,
    source_path  TEXT        NOT NULL,
    started_at   TIMESTAMP   DEFAULT now(),
    finished_at  TIMESTAMP,
    rows_read    BIGINT      DEFAULT 0,
    rows_written BIGINT      DEFAULT 0,
    status       VARCHAR(16) DEFAULT 'running',
    detail       JSONB,
    CONSTRAINT uq_import_run_kind_path UNIQUE (kind, source_path)
);

CREATE INDEX IF NOT EXISTS idx_import_run_kind_status ON import_run (kind, status);

COMMENT ON TABLE import_run IS '数据包导入台账：每个源文件一行，用于幂等跳过、行数对账与失败定位';
