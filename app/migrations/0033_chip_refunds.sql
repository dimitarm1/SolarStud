-- Money owed back to a chip card for a session stopped early
-- (models.stop_session). The card must be in the reader to get it back, so
-- it waits here until sales.attempt_chip_refund manages it ('done'), or
-- gives up after CHIP_REFUND_ATTEMPTS and it's paid out in cash ('cash').
CREATE TABLE chip_refunds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER REFERENCES sessions(id) ON DELETE SET NULL,
    bed_id INTEGER REFERENCES beds(id) ON DELETE SET NULL,
    client_number INTEGER NOT NULL,
    studio_number INTEGER,
    client_name TEXT NOT NULL DEFAULT '',
    amount REAL NOT NULL CHECK (amount > 0),
    unused_min INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'cash')),
    created_at TEXT NOT NULL,
    done_at TEXT,
    created_by TEXT
);
CREATE INDEX idx_chip_refunds_status ON chip_refunds(status);
