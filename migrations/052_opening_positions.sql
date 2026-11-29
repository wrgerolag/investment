ALTER TABLE real_event ADD COLUMN opening_date date;
ALTER TABLE real_event DROP CONSTRAINT ck_real_event_kind;
ALTER TABLE real_event ADD CONSTRAINT ck_real_event_kind CHECK (
    kind IN ('deposit','withdraw','buy','sell','dividend','interest','fee','adjust','opening_position')
);
ALTER TABLE real_event ADD CONSTRAINT ck_real_event_opening_position CHECK (
    (kind <> 'opening_position' AND opening_date IS NULL)
    OR (kind = 'opening_position' AND code IS NOT NULL AND asset_type IN ('etf','stock')
        AND shares IS NOT NULL AND shares > 0 AND amount IS NOT NULL AND amount > 0
        AND opening_date IS NOT NULL AND opening_date <= event_date)
);
CREATE UNIQUE INDEX ux_real_event_opening_position ON real_event(account_alias,code,asset_type)
    WHERE kind='opening_position';
