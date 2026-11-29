CREATE TABLE operation_attempt (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    operation varchar(32) NOT NULL,
    account_alias varchar(32),
    first_day date,
    last_day date,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    status varchar(12) NOT NULL DEFAULT 'started',
    reason varchar(600),
    CHECK (first_day IS NULL OR last_day IS NULL OR first_day <= last_day)
);
CREATE INDEX idx_operation_attempt_recent ON operation_attempt (started_at DESC, id DESC);
