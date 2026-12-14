-- Extra folders to also copy every backup into (db.create_backup), beyond
-- this app's own data/backups - e.g. a second internal drive or a mounted
-- USB stick. Semicolon-separated full paths, edited on the Studio page.
ALTER TABLE settings ADD COLUMN extra_backup_paths TEXT NOT NULL DEFAULT '';
