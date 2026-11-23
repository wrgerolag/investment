-- ===========================================================================
-- 008_instruments_pk.sql  修正 instruments 的主键：code -> (code, asset_type)
-- ---------------------------------------------------------------------------
-- 为什么必须改
-- ------------
-- A 股代码与基金代码都是 6 位数字，**代码空间天然冲突**：
--     `000001` 既是「平安银行」（股票）也是「华夏成长混合」（基金）
--     `159915` 是 ETF，`019999` 可能是场外基金……
--
-- 早先用 `PRIMARY KEY (code)`，造成三个后果，都很隐蔽：
--
--   1. **静默数据丢失**
--      同一代码的基金行覆盖股票行（或反之）。用户自选池里明明同时有
--      股票和基金，表里却只留下一行——而**没有任何报错**。
--
--   2. **名称串台**
--      实测 `000001` 的股票名被写成「华夏成长混合」，
--      用户看到"名字与代码对不上"。
--
--   3. **同步整批失败**
--      `upsert(conflict=["code"])` 遇到同批内两次 `000001`（stock+fund），
--      PostgreSQL 直接报：
--          ON CONFLICT DO UPDATE command cannot affect row a second time
--      扩池到 300 只后必然触发（自选池里同时有 000001 股票与基金）。
--
-- 改法：主键改为 (code, asset_type)。
--   * 既忠于业务语义（同一代码可以跨类型存在）
--   * 又让 upsert 的冲突键与主键一致，批内冲突不再是错误而是正常更新
--
-- ⚠️ 本仓库的迁移执行器按分号切分 SQL，**不支持 `DO $$ ... $$` 函数块**
--    （见 `app/db.py:_split_sql_statements`）。所以这里只用平铺的 DDL。
--
--    幂等性：`DROP CONSTRAINT IF EXISTS` 不会报错；主键被删掉后
--    `ADD CONSTRAINT` 也不会撞车。两者合起来对重复执行是安全的。
--
--    **必须 DROP CONSTRAINT 而不是 DROP INDEX**：主键约束依赖着同名索引，
--    直接删索引会报 `DependentObjectsStillExist`（实测踩到）。
--
-- 约定同前：UTF-8、幂等、可重复执行。
-- ===========================================================================

ALTER TABLE instruments DROP CONSTRAINT IF EXISTS instruments_pkey;

ALTER TABLE instruments
    ADD CONSTRAINT instruments_pkey PRIMARY KEY (code, asset_type);

ALTER TABLE instruments ALTER COLUMN asset_type SET NOT NULL;

COMMENT ON TABLE instruments IS
    '标的基础信息表。主键 (code, asset_type)——A 股与基金代码空间冲突，'
    '同一 6 位数字可以同时是股票与基金，必须按类型区分。';
