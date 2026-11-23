-- ===========================================================================
-- 036_asset_identity.sql  标的身份：asset 注册表 + daily_bars 唯一键升级
--
-- 为什么需要（REFACTOR-DESIGN D1）
--   1. 六位数字代码跨类型重码是真的：000016 = 上证 50 指数 / 深物业A / 华夏成长基金；
--      000905 = 中证 500 指数 / 厦门港务。当前 daily_bars 唯一键不含 asset_type，
--      两个重码资产**无法同时存在**，只能靠代码里排除。
--   2. instruments 与 universe 各存一份"名片"，互相对不上（universe 里 28,471 行
--      基金中 2,785 行其实是 ETF；instruments 里只有 79 行基金）。
--      "这是什么资产"没有单一出处，于是每个调用方自己猜。
--
-- 本迁移只做三件事，全部是"只加不删"：
--   步骤 1 建 asset 注册表并从 instruments / universe / daily_bars 回填
--   步骤 2 daily_bars 唯一键升级为 (asset_type, code, trade_date, adjust)
--   步骤 3 保留旧索引 idx_daily_bars_code_date 供过渡期只按 code 的查询使用
--
-- 不改任何既有数据行的价格；回滚见 036_down.sql。
-- ===========================================================================

-- 建索引时不写盘等太久；事务级设置，迁移结束即失效
SET LOCAL maintenance_work_mem = '512MB';

-- 步骤 1：注册表 -----------------------------------------------------------
CREATE TABLE IF NOT EXISTS asset (
    asset_type     VARCHAR(16) NOT NULL,
    code           VARCHAR(32) NOT NULL,
    name           VARCHAR(128),
    list_date      DATE,
    delist_date    DATE,
    listing_status VARCHAR(16),
    tradable       BOOLEAN,
    source         VARCHAR(32),
    created_at     TIMESTAMP DEFAULT now(),
    updated_at     TIMESTAMP DEFAULT now(),
    CONSTRAINT pk_asset PRIMARY KEY (asset_type, code),
    CONSTRAINT ck_asset_type CHECK (asset_type IN ('stock', 'etf', 'index', 'fund'))
);

CREATE INDEX IF NOT EXISTS idx_asset_code ON asset (code);

COMMENT ON TABLE  asset IS '标的身份注册表：一个 (asset_type, code) 就是一条身份，重码靠类型区分';
COMMENT ON COLUMN asset.source IS '来源：instruments / universe / daily_bars / manual';
COMMENT ON COLUMN asset.listing_status IS '上市状态（来自 instruments.lifecycle_status），delisted 用于存活偏差剔除';

-- 1a. instruments 是生命周期的权威来源（list_date / delist_date / tradable 都在这里）
INSERT INTO asset (asset_type, code, name, list_date, delist_date, listing_status, tradable, source)
SELECT asset_type, code, name, list_date, delist_date, lifecycle_status, tradable, 'instruments'
FROM instruments
WHERE code IS NOT NULL AND asset_type IS NOT NULL
ON CONFLICT (asset_type, code) DO UPDATE SET
    name           = COALESCE(EXCLUDED.name, asset.name),
    list_date      = COALESCE(EXCLUDED.list_date, asset.list_date),
    delist_date    = COALESCE(EXCLUDED.delist_date, asset.delist_date),
    listing_status = COALESCE(EXCLUDED.listing_status, asset.listing_status),
    tradable       = COALESCE(EXCLUDED.tradable, asset.tradable),
    updated_at     = now();

-- 1b. universe 补 instruments 没有的身份（同一 (code, asset_type) 可能有多行，取最早上市的那条）
INSERT INTO asset (asset_type, code, name, list_date, source)
SELECT DISTINCT ON (asset_type, code)
       asset_type, code, name, listing_date, 'universe'
FROM universe
WHERE code IS NOT NULL AND asset_type IS NOT NULL
ORDER BY asset_type, code, (listing_date IS NULL), listing_date, id
ON CONFLICT (asset_type, code) DO NOTHING;

-- 1c. 有行情但两张表都没有的代码（历史上手工同步留下的残影），按行情的 asset_type 登记
INSERT INTO asset (asset_type, code, source)
SELECT DISTINCT b.asset_type, b.code, 'daily_bars'
FROM daily_bars b
LEFT JOIN asset a ON a.code = b.code AND a.asset_type = b.asset_type
WHERE a.code IS NULL
ON CONFLICT (asset_type, code) DO NOTHING;

-- 步骤 2：唯一键升级 -------------------------------------------------------
-- 旧约束不含 asset_type，重码资产无法共存；新索引同时充当 (asset_type, code, trade_date)
-- 的读取索引，因此不需要再单独建复合索引。
ALTER TABLE daily_bars DROP CONSTRAINT IF EXISTS uq_daily_bars_code_date_adjust;

CREATE UNIQUE INDEX IF NOT EXISTS ux_daily_bars_asset_code_date_adjust
    ON daily_bars (asset_type, code, trade_date, adjust);

COMMENT ON INDEX ux_daily_bars_asset_code_date_adjust IS
    '唯一键含 asset_type：同一 code 的股票与指数可以各自存在（000905）';
