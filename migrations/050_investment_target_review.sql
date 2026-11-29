ALTER TABLE investment_target
    ADD COLUMN retired_at timestamptz,
    ADD COLUMN retire_reason text,
    ADD COLUMN replaces_code varchar(6),
    ADD CONSTRAINT ck_investment_target_retirement CHECK (
        (retired_at IS NULL AND retire_reason IS NULL)
        OR (retired_at IS NOT NULL AND length(trim(retire_reason)) > 0 AND retire_reason IS NOT NULL)
    ),
    ADD CONSTRAINT fk_investment_target_predecessor FOREIGN KEY (campaign_id,replaces_code)
        REFERENCES investment_target(campaign_id,code),
    ADD CONSTRAINT ux_investment_target_replacement UNIQUE (campaign_id,replaces_code);
