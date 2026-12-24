-- Who rang up a sale/recharge, alongside voided_by (migration 0028) for who
-- cancelled it - lets a same-day correction be traced back to both ends.
ALTER TABLE sales_log ADD COLUMN created_by TEXT;
