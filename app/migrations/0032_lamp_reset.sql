-- When each bed's UV lamps were last changed (models.update_bed_settings),
-- and how many hours the new ones were set to. Empty until the first change
-- recorded by this app.
ALTER TABLE beds ADD COLUMN lamp_reset_at TEXT;
ALTER TABLE beds ADD COLUMN lamp_reset_hours INTEGER;
