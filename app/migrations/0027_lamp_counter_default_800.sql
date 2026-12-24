-- Earlier versions of 0026 defaulted the counter to 500h (and briefly also
-- had a separate lamp_reset_hours column, dropped again before shipping) -
-- this bumps any bed still sitting at that original default up to the real
-- 800h default, without touching a bed whose count has already moved.
UPDATE beds SET lamp_remaining_min = 48000 WHERE lamp_remaining_min = 30000;
