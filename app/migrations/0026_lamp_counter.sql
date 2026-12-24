-- UV tube lamp wear counter, per bed. Kept in minutes even though only
-- whole hours are ever shown (for decrement precision), and free to go
-- negative once the lamps are overdue for replacement. Defaults as if a
-- fresh 800h set of lamps was just fitted.
ALTER TABLE beds ADD COLUMN lamp_remaining_min INTEGER NOT NULL DEFAULT 48000;
