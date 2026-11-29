CREATE TABLE broker_execution_snapshot (
    account_alias varchar(32) NOT NULL REFERENCES real_account (account_alias),
    observed_at timestamptz NOT NULL,
    payload jsonb NOT NULL,
    PRIMARY KEY (account_alias, observed_at)
);

CREATE TABLE etf_forward_window (
    account_alias varchar(32) NOT NULL REFERENCES real_account (account_alias),
    start_date date NOT NULL,
    strategy_version text NOT NULL,
    started_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (account_alias, start_date)
);

CREATE TABLE etf_forward_note (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_alias varchar(32) NOT NULL,
    window_start date NOT NULL,
    trade_date date NOT NULL,
    state varchar(10) NOT NULL CHECK (state IN ('open', 'resolved')),
    note text NOT NULL CHECK (length(trim(note)) > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (account_alias, window_start) REFERENCES etf_forward_window (account_alias,start_date)
);
CREATE INDEX idx_etf_forward_note_day ON etf_forward_note (account_alias,window_start,trade_date,id);
