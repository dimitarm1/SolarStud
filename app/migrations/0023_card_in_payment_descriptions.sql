-- Name the barcode card in the description of payments already made with one,
-- the way sales.record_sale now does for new entries. Rows carrying a chip
-- client number are skipped - those are chip payments, or imported history
-- that can't tell a chip card from a barcode card.
UPDATE sales_log
SET description = description || (
    SELECT ', баркод карта №' || c.id || CASE
        WHEN c.name != '' AND COALESCE(c.card_number, '') != '' THEN ' (' || c.name || ', ' || c.card_number || ')'
        WHEN c.name != '' THEN ' (' || c.name || ')'
        WHEN COALESCE(c.card_number, '') != '' THEN ' (' || c.card_number || ')'
        ELSE ''
    END
    FROM cards c WHERE c.id = sales_log.card_id
)
WHERE kind IN ('session_payment', 'product_sale', 'service_sale')
    AND card_amount > 0
    AND chip_client_number IS NULL
    AND card_id IN (SELECT id FROM cards);
