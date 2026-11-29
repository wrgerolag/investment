DROP TABLE investment_ticket;
DROP TABLE investment_target;
DROP TABLE investment_campaign;
DROP INDEX ux_real_account_asset_scope;
ALTER TABLE real_account DROP COLUMN asset_scope;
