-- 北交所标的排除标记（2026-11-19）
-- 语义：正常上市、只是本系统不参与选股与交易；不改 status / lifecycle_status。
ALTER TABLE instruments
    ADD COLUMN IF NOT EXISTS tradable BOOLEAN NOT NULL DEFAULT TRUE,
    ADD COLUMN IF NOT EXISTS exclude_reason TEXT,
    ADD COLUMN IF NOT EXISTS exclude_source VARCHAR(32),
    ADD COLUMN IF NOT EXISTS excluded_at TIMESTAMP;

ALTER TABLE universe
    ADD COLUMN IF NOT EXISTS tradable BOOLEAN NOT NULL DEFAULT TRUE,
    ADD COLUMN IF NOT EXISTS exclude_reason TEXT;

CREATE INDEX IF NOT EXISTS idx_instruments_tradable ON instruments (tradable);
CREATE INDEX IF NOT EXISTS idx_universe_tradable ON universe (tradable);
