-- card_recharge entries from before lot_id existed (migration 0028) have no
-- way to find "their" card_lots row, so voiding one always reports the
-- refill as not found even on the day it happened. Link each such entry to
-- the lot it actually created, wherever that's unambiguous: paired by
-- position within each (card, option, amount, day) group, since that's
-- exactly the order _add_card_lot always inserted them in (lot row, then
-- its sales_log row, back to back in the same transaction).
WITH ranked_sales AS (
    SELECT id,
           ROW_NUMBER() OVER (
               PARTITION BY card_id, recharge_option_id, virtual_amount, substr(created_at, 1, 10)
               ORDER BY id
           ) AS rn,
           card_id, recharge_option_id, virtual_amount, substr(created_at, 1, 10) AS day
    FROM sales_log
    WHERE kind = 'card_recharge' AND lot_id IS NULL AND card_id IS NOT NULL
),
ranked_lots AS (
    SELECT id,
           ROW_NUMBER() OVER (
               PARTITION BY card_id, recharge_option_id, virtual_amount, substr(created_at, 1, 10)
               ORDER BY id
           ) AS rn,
           card_id, recharge_option_id, virtual_amount, substr(created_at, 1, 10) AS day
    FROM card_lots
)
UPDATE sales_log
SET lot_id = (
    SELECT ranked_lots.id FROM ranked_lots
    JOIN ranked_sales ON ranked_sales.id = sales_log.id
    WHERE ranked_lots.card_id = ranked_sales.card_id
      AND ranked_lots.recharge_option_id IS ranked_sales.recharge_option_id
      AND ranked_lots.virtual_amount = ranked_sales.virtual_amount
      AND ranked_lots.day = ranked_sales.day
      AND ranked_lots.rn = ranked_sales.rn
)
WHERE id IN (SELECT id FROM ranked_sales);
