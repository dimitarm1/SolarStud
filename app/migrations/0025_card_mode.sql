-- Which kinds of cards the studio works with (the "way of working" setting on
-- the Studio page). Only decides what the pages show - no card is touched.
ALTER TABLE settings ADD COLUMN card_mode TEXT NOT NULL DEFAULT 'both'
    CHECK (card_mode IN ('barcode', 'both', 'chip'));
