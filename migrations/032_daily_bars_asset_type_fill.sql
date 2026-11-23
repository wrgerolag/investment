-- ===========================================================================
-- 032_daily_bars_asset_type_backfill.sql
--
-- 回填 asset_type，并在同一个事务里逐行断言“每一行的类型都等于映射”。
-- 任何一条断言不成立都会让整个事务回滚（加列由 031 独立提交，保持原样）。
--
-- 映射规则（2026-11-20 实测，7,168 个 code 全部可解析）：
--   1) instruments ∪ universe 去掉 fund 后恰好一种类型 -> 该类型；
--   2) 000905 是唯一同表双类型：none=index、qfq=stock，走例外表；
--   3) 解析不到 / 多类型且无例外 -> 断言失败，中止，绝不默认 stock。
--
-- 只更新与映射不一致的行（实测 1,507,736 行：ETF 1,498,115 + 指数 9,621），
-- 其余 stock 行保留 031 的默认值，避免重写 1,700 万行。
-- ===========================================================================

DROP TABLE IF EXISTS _asset_type_map;

CREATE TEMP TABLE _asset_type_map AS
WITH reg AS (
    SELECT code, asset_type FROM instruments
    UNION
    SELECT code, asset_type FROM universe
), core AS (
    SELECT code,
           array_agg(DISTINCT asset_type ORDER BY asset_type)
               FILTER (WHERE asset_type <> 'fund') AS types
    FROM reg
    GROUP BY code
)
SELECT code, types[1]::varchar AS asset_type, NULL::varchar AS adjust
FROM core
WHERE array_length(types, 1) = 1
UNION ALL
SELECT *
FROM (VALUES
    ('000905', 'index', 'none'),
    ('000905', 'stock', 'qfq')
) AS e(code, asset_type, adjust);

-- 断言 1：daily_bars 里的每个 code 都必须出现在映射中。
-- 覆盖“未登记”和“多类型但没有例外”两种情况；失败信息里带出具体 code。
SELECT ('daily_bars code without asset_type mapping: '
        || string_agg(DISTINCT d.code, ','))::uuid
FROM (SELECT DISTINCT code FROM daily_bars) d
LEFT JOIN _asset_type_map m ON m.code = d.code
WHERE m.code IS NULL;

-- 断言 2：000905 的每个 adjust 都必须有例外映射（防止将来出现第三种口径）。
SELECT ('000905 adjust without exception mapping: '
        || string_agg(DISTINCT b.adjust, ','))::uuid
FROM daily_bars b
WHERE b.code = '000905'
  AND NOT EXISTS (
      SELECT 1 FROM _asset_type_map m
      WHERE m.code = '000905' AND m.adjust = b.adjust
  );

CREATE TEMP TABLE _pre_count AS
SELECT count(*) AS n FROM daily_bars;

UPDATE daily_bars b
SET asset_type = m.asset_type
FROM _asset_type_map m
WHERE b.code = m.code
  AND (m.adjust IS NULL OR m.adjust = b.adjust)
  AND b.asset_type IS DISTINCT FROM m.asset_type;

-- 断言 3：回填后不存在“映射里没有”或“与映射不一致”的行。
SELECT ('row asset_type mismatch after backfill: '
        || string_agg(DISTINCT b.code, ','))::uuid
FROM daily_bars b
LEFT JOIN _asset_type_map m
       ON m.code = b.code
      AND (m.adjust IS NULL OR m.adjust = b.adjust)
WHERE m.code IS NULL
   OR b.asset_type IS DISTINCT FROM m.asset_type;

-- 断言 4：行数不变。
SELECT ('daily_bars row count changed: '
        || (SELECT count(*) FROM daily_bars)::text)::uuid
WHERE (SELECT count(*) FROM daily_bars) <> (SELECT n FROM _pre_count);

-- 断言 5：不允许 NULL。
-- 注意：**不能**写 `SELECT '...'::uuid WHERE EXISTS (...)`。
-- 目标列里的 `'常量'::uuid` 是 immutable 常量，PostgreSQL 在**生成计划时**
-- 就会折叠并尝试转换，与 WHERE 是否成立无关，于是断言恒失败。
-- 这里用子查询计数把表达式变成非常量，只有真的存在 NULL 行时才会求值。
SELECT ('daily_bars asset_type is NULL: '
        || (SELECT count(*) FROM daily_bars WHERE asset_type IS NULL)::text)::uuid
WHERE EXISTS (SELECT 1 FROM daily_bars WHERE asset_type IS NULL);

DROP TABLE IF EXISTS _asset_type_map;
DROP TABLE IF EXISTS _pre_count;
