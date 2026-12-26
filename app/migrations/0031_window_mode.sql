-- How the app's own window opens on start: "default" (fixed size, centered -
-- pywebview's own behavior when no position is given) or "maximized".
ALTER TABLE settings ADD COLUMN window_mode TEXT NOT NULL DEFAULT 'default'
    CHECK (window_mode IN ('default', 'maximized'));
