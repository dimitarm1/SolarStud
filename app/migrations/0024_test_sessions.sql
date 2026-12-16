-- Marks a short test run of a bed (models.start_test_session): it gets no
-- protocol entry, and the statistics leave it out.
ALTER TABLE sessions ADD COLUMN is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0, 1));
