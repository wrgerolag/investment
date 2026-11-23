-- 028：标的全生命周期状态（退市 / 清盘 / 未上市 / 未知）与退市名录。
--
-- 背景（2026-11-19 回测审计 H3）：
--   instruments.status 只有 active，退市/清盘标的直接不在库里，
--   任何「全市场」回测都只含存活者 → 幸存者偏差。
--
-- 这里**不复用 status**：status 还承担「是否参与同步」「是否 ST」的职责，
-- 混入退市语义会影响同步与闸门。新增 lifecycle_status 专管生命周期。
--
-- 默认 'unknown' 而不是 'active'：拿不到证据就不能默认存活。
-- 证据来源写入 lifecycle_source：exchange_delist_list / bar_recency /
-- last_bar_inference / unlisted / no_recent_bar。

ALTER TABLE instruments
    ADD COLUMN IF NOT EXISTS lifecycle_status VARCHAR(16) NOT NULL DEFAULT 'unknown',
    ADD COLUMN IF NOT EXISTS list_date DATE,
    ADD COLUMN IF NOT EXISTS delist_date DATE,
    ADD COLUMN IF NOT EXISTS lifecycle_source VARCHAR(32),
    ADD COLUMN IF NOT EXISTS lifecycle_checked_at TIMESTAMP;

CREATE INDEX IF NOT EXISTS idx_instruments_lifecycle_status
    ON instruments (lifecycle_status);

-- 交易所退市名录：即使标的不在 instruments 里也留档，
-- 这样「确认退市多少只」是可查询的事实，而不是推断。
CREATE TABLE IF NOT EXISTS instrument_delistings (
    code VARCHAR(32) PRIMARY KEY,
    name VARCHAR(128),
    exchange VARCHAR(8),
    list_date DATE,
    delist_date DATE,
    source VARCHAR(32) NOT NULL,
    fetched_at TIMESTAMP NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_instrument_delistings_date
    ON instrument_delistings (delist_date);
