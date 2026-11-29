CREATE TABLE investment_cash_allocation (
    event_id varchar(64) NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    source jsonb NOT NULL,
    previous jsonb NOT NULL,
    allocation jsonb NOT NULL,
    reason text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (event_id, revision)
);

CREATE INDEX ix_real_event_campaign_ticket ON real_event (account_alias, plan_id)
    WHERE kind = 'buy' AND plan_id LIKE 'build-%';
