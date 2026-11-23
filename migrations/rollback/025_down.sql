-- ===========================================================================
-- 025_down.sql  回滚迁移 025（NULL → 还原成原来的 numeric NaN）
--
-- 按归档表的 nan_columns 逐列还原：只把**原本确实是 NaN** 的列写回 NaN，
-- 其余列保持现值。还原 NaN 是恢复迁移前的状态（含其缺陷），
-- 不是推荐做法——留这份脚本只为「逐行可还原」的验收要求。
--
-- 列名匹配用逗号包裹（`,volume,`），避免子串误匹配。
-- 还原后删归档表，脚本可重复执行（第二次 UPDATE 命中 0 行）。
-- 注意：本脚本不动 schema_version；若要让 `afc migrate` 重新应用 025，
--       需另行 DELETE FROM schema_version WHERE version = '025'。
-- ===========================================================================

UPDATE daily_bars b
SET volume  = CASE WHEN ',' || a.nan_columns || ',' LIKE '%,volume,%'  THEN 'NaN'::numeric ELSE b.volume  END,
    amount  = CASE WHEN ',' || a.nan_columns || ',' LIKE '%,amount,%'  THEN 'NaN'::numeric ELSE b.amount  END,
    open    = CASE WHEN ',' || a.nan_columns || ',' LIKE '%,open,%'    THEN 'NaN'::numeric ELSE b.open    END,
    high    = CASE WHEN ',' || a.nan_columns || ',' LIKE '%,high,%'    THEN 'NaN'::numeric ELSE b.high    END,
    low     = CASE WHEN ',' || a.nan_columns || ',' LIKE '%,low,%'     THEN 'NaN'::numeric ELSE b.low     END,
    close   = CASE WHEN ',' || a.nan_columns || ',' LIKE '%,close,%'   THEN 'NaN'::numeric ELSE b.close   END,
    pct_chg = CASE WHEN ',' || a.nan_columns || ',' LIKE '%,pct_chg,%' THEN 'NaN'::numeric ELSE b.pct_chg END,
    updated_at = now()
FROM daily_bars_nan_archive a
WHERE b.code = a.code AND b.trade_date = a.trade_date AND b.adjust = a.adjust;

DROP TABLE IF EXISTS daily_bars_nan_archive;