-- 041_down.sql  回滚全市场回测表（与 041_bt_tables.sql 对应）
DROP TABLE IF EXISTS bt_day;
DROP TABLE IF EXISTS bt_trade;
DROP TABLE IF EXISTS bt_holding;
DROP TABLE IF EXISTS bt_equity;
DROP TABLE IF EXISTS bt_run;
