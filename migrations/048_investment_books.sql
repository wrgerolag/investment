ALTER TABLE real_account ADD COLUMN asset_scope varchar(5)
    CHECK (asset_scope IN ('etf','stock'));
CREATE UNIQUE INDEX ux_real_account_asset_scope ON real_account (asset_scope) WHERE asset_scope IS NOT NULL;

CREATE TABLE investment_campaign (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_alias varchar(32) NOT NULL REFERENCES real_account(account_alias),
    requested_day date NOT NULL,
    budget numeric(18,2) NOT NULL CHECK (budget>0),
    parameters jsonb NOT NULL,
    state varchar(12) NOT NULL DEFAULT 'open' CHECK (state IN ('open','completed','cancelled')),
    created_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    close_reason text
);
CREATE UNIQUE INDEX ux_investment_campaign_open ON investment_campaign(account_alias) WHERE state='open';

CREATE TABLE investment_target (
    campaign_id bigint NOT NULL REFERENCES investment_campaign(id),
    code varchar(6) NOT NULL,
    shares integer NOT NULL CHECK (shares>0),
    horizon varchar(8),
    PRIMARY KEY(campaign_id,code)
);

CREATE TABLE investment_ticket (
    id varchar(64) PRIMARY KEY,
    campaign_id bigint NOT NULL REFERENCES investment_campaign(id),
    valid_on date NOT NULL,
    code varchar(6) NOT NULL,
    shares integer NOT NULL CHECK (shares>0),
    payload jsonb NOT NULL,
    FOREIGN KEY(campaign_id,code) REFERENCES investment_target(campaign_id,code),
    UNIQUE(campaign_id,valid_on,code)
);
