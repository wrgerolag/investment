CREATE TABLE closing_execution_ticket (
    id varchar(64) PRIMARY KEY,
    account_alias varchar(32) NOT NULL REFERENCES real_account(account_alias),
    decision_day date NOT NULL,
    valid_on date NOT NULL CHECK (valid_on > decision_day),
    code varchar(6) NOT NULL,
    asset_type varchar(5) NOT NULL CHECK (asset_type IN ('etf','stock')),
    side varchar(4) NOT NULL CHECK (side IN ('buy','sell')),
    shares integer NOT NULL CHECK (shares > 0),
    payload jsonb NOT NULL
);
CREATE INDEX ix_closing_ticket_account_day ON closing_execution_ticket(account_alias,valid_on);

CREATE TABLE closing_quote_snapshot (
    account_alias varchar(32) NOT NULL REFERENCES real_account(account_alias),
    code varchar(6) NOT NULL,
    quoted_at timestamptz NOT NULL,
    payload jsonb NOT NULL,
    PRIMARY KEY (account_alias,code,quoted_at)
);
