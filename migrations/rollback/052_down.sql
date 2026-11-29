-- Reversing this schema requires resolving any recorded opening positions first.
DROP INDEX ux_real_event_opening_position;
ALTER TABLE real_event DROP CONSTRAINT ck_real_event_opening_position;
ALTER TABLE real_event DROP CONSTRAINT ck_real_event_kind;
ALTER TABLE real_event ADD CONSTRAINT ck_real_event_kind CHECK (
    kind IN ('deposit','withdraw','buy','sell','dividend','interest','fee','adjust')
);
ALTER TABLE real_event DROP COLUMN opening_date;
