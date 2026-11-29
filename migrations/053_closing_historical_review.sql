CREATE TABLE closing_historical_review (
    account_alias varchar(32) NOT NULL REFERENCES real_account(account_alias),
    trade_date date NOT NULL,
    evidence_fingerprint varchar(64) NOT NULL,
    report_revision varchar(64) NOT NULL,
    execution_revision varchar(64) NOT NULL,
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 500),
    reviewed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (account_alias,trade_date,evidence_fingerprint)
);
