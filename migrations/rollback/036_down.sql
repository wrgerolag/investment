-- 036_down.sql  回滚身份迁移（只在没有跨类型重码数据时才成立）
DROP INDEX IF EXISTS ux_daily_bars_asset_code_date_adjust;

ALTER TABLE daily_bars
    ADD CONSTRAINT uq_daily_bars_code_date_adjust UNIQUE (code, trade_date, adjust);

DROP TABLE IF EXISTS asset;
