-- L-6：模拟仓买入批次账本。
-- 赎回费按每批实际持有期计算；旧持仓没有 lots_json 时仍回退到 open_date。
ALTER TABLE sim_position ADD COLUMN IF NOT EXISTS lots_json TEXT;
COMMENT ON COLUMN sim_position.lots_json IS '买入批次 JSON：[[日期, 份数], ...]；FIFO 按批次计赎回费';
