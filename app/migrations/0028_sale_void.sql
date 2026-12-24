-- Same-day correction of an unwanted sale/recharge: a voided entry stays in
-- the log (for audit) but is excluded from totals. lot_id links a
-- card_recharge entry to the exact card_lots row it created, so voiding it
-- can tell "untouched" from "already spent from" and zero the right lot.
ALTER TABLE sales_log ADD COLUMN voided_at TEXT;
ALTER TABLE sales_log ADD COLUMN voided_by TEXT;
ALTER TABLE sales_log ADD COLUMN lot_id INTEGER REFERENCES card_lots(id) ON DELETE SET NULL;
