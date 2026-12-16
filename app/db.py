"""SQLite access layer: connections, migrations, backups, and integrity checks."""

import re
import shutil
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent


def _persistent_base_dir():
    """Directory to anchor persistent, writable state against (the
    database, its backups, uploaded bed photos) - APP_DIR's own parent
    normally, same as always. A packaged PyInstaller onefile .exe is the
    exception: APP_DIR would resolve *inside* the temp directory that
    bundled source re-extracts to on every single launch and deletes on
    exit, so anchoring persistent data there would silently lose it every
    restart. sys.frozen is PyInstaller's (and py2exe's) own marker for
    "this is a packaged build"; sys.executable is the real .exe's actual
    location on disk in that case, which does persist."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return APP_DIR.parent


DATA_DIR = _persistent_base_dir() / "data"
BACKUP_DIR = DATA_DIR / "backups"
MIGRATIONS_DIR = APP_DIR / "migrations"
DB_PATH = DATA_DIR / "solar_studio.db"

DB_NAME = "solar_studio"
MAX_BACKUPS = 100
BACKUP_INTERVAL_SECONDS = 4 * 60 * 60


def _ensure_dirs():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)


def get_connection():
    """Open a new connection with the pragmas this app relies on.

    PRAGMA foreign_keys and journal_mode are connection-scoped in SQLite
    (journal_mode persists in the file after the first WAL switch, but
    foreign_keys must be re-enabled on every connection), so both are set
    here rather than once at setup time.
    """
    _ensure_dirs()
    conn = sqlite3.connect(DB_PATH, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


@contextmanager
def transaction(conn):
    """Wrap one logical unit of work in a BEGIN IMMEDIATE / COMMIT or ROLLBACK."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


# --- Migrations -----------------------------------------------------------

def _migration_files():
    return sorted(MIGRATIONS_DIR.glob("*.sql"))


def _split_statements(sql):
    return [stmt.strip() for stmt in sql.split(";") if stmt.strip()]


# `PRAGMA foreign_keys = ON/OFF` is a documented no-op when issued inside a
# transaction, which matters for a migration that rebuilds a table (SQLite
# has no ALTER TABLE for changing a CHECK constraint): dropping a table that
# something else references via FK cascades those rows away unless
# foreign_keys is OFF *outside* any transaction first. A migration file can
# contain such a statement; everything around it still runs transactionally,
# just split into separate runs at each pragma boundary.
_FK_PRAGMA_RE = re.compile(r"^PRAGMA\s+foreign_keys\s*=\s*(ON|OFF)$", re.IGNORECASE)


def run_migrations():
    """Apply any migration files not yet recorded.

    Each file runs as one atomic transaction, unless it contains a
    `PRAGMA foreign_keys = ON/OFF` statement - those execute standalone
    (connections are autocommit by default), splitting the rest of the file
    into one transaction per run between pragma boundaries. The migration is
    only recorded as applied once every part has succeeded.
    """
    conn = get_connection()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """
        )
        applied = {
            row["version"]
            for row in conn.execute("SELECT version FROM schema_migrations")
        }
        for path in _migration_files():
            version = path.stem
            if version in applied:
                continue

            pending = []

            def flush_pending():
                if pending:
                    with transaction(conn):
                        for stmt in pending:
                            conn.execute(stmt)
                    pending.clear()

            for statement in _split_statements(path.read_text(encoding="utf-8")):
                if _FK_PRAGMA_RE.match(statement):
                    flush_pending()
                    conn.execute(statement)
                else:
                    pending.append(statement)
            flush_pending()

            with transaction(conn):
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, datetime.now().isoformat(timespec="seconds")),
                )
    finally:
        conn.close()


# --- Backups ----------------------------------------------------------------

def _extra_backup_paths():
    """Raw SQL rather than going through models.py (which itself imports
    this module) - this module stays self-contained with no dependency
    the other way around. Defensive against the settings table/column not
    existing yet (e.g. called mid-recovery, before migrations have run) -
    returns no extra destinations rather than raising, same spirit as
    integrity_check's own defensiveness below."""
    try:
        conn = sqlite3.connect(DB_PATH)
        try:
            row = conn.execute("SELECT extra_backup_paths FROM settings WHERE id = 1").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    if not row or not row[0]:
        return []
    return [p.strip() for p in row[0].split(";") if p.strip()]


def _copy_backup_to_extra_paths(backup_path):
    for raw_path in _extra_backup_paths():
        try:
            dest_dir = Path(raw_path)
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup_path, dest_dir / backup_path.name)
        except OSError as exc:
            # A missing drive letter, an unplugged USB stick, or no
            # permission on one destination must never stop the primary
            # backup (already safely written to BACKUP_DIR by the time
            # this runs) or any of the other configured destinations.
            print(f"[backup] could not copy backup to {raw_path!r}: {exc}")


def create_backup():
    """Snapshot the live database (safe under WAL), prune old backups in
    BACKUP_DIR, and copy the fresh backup into every extra path configured
    on the Studio page (not pruned there - an external backup drive is
    meant to accumulate, not rotate)."""
    _ensure_dirs()
    if not DB_PATH.exists():
        return None

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_path = BACKUP_DIR / f"{DB_NAME}_{timestamp}.db"

    src = get_connection()
    try:
        dst = sqlite3.connect(backup_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()

    _prune_backups()
    _copy_backup_to_extra_paths(backup_path)
    return backup_path


def _list_backups():
    return sorted(BACKUP_DIR.glob(f"{DB_NAME}_*.db"))


def _prune_backups(keep=MAX_BACKUPS):
    backups = _list_backups()
    excess = len(backups) - keep
    for path in backups[:max(excess, 0)]:
        path.unlink(missing_ok=True)


def start_backup_scheduler(interval_seconds=BACKUP_INTERVAL_SECONDS):
    """Take a fresh backup every `interval_seconds` for as long as the process runs.

    Runs in a daemon background thread so it never blocks request handling
    and never keeps the process alive on its own. init_db() already takes
    one backup at startup, so this only needs to wait before the first one.
    """
    def loop():
        while True:
            time.sleep(interval_seconds)
            create_backup()

    thread = threading.Thread(target=loop, name="backup-scheduler", daemon=True)
    thread.start()
    return thread


# --- Integrity checks & recovery --------------------------------------------

def integrity_check():
    """Return True if the database file is readable and passes PRAGMA integrity_check."""
    try:
        conn = sqlite3.connect(DB_PATH)
    except sqlite3.Error:
        return False
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        return len(rows) == 1 and rows[0][0] == "ok"
    except sqlite3.DatabaseError:
        return False
    finally:
        conn.close()


def _remove_wal_sidecars():
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{DB_PATH}{suffix}")
        if sidecar.exists():
            sidecar.unlink()


def restore_from_backup(backup_path):
    _remove_wal_sidecars()
    shutil.copy2(backup_path, DB_PATH)


def recover_from_corruption():
    """Try each backup, newest first, until one passes integrity_check.

    Returns the backup Path that was restored, or None if the database had
    to be quarantined and will be recreated fresh by the migrations.
    """
    for backup_path in reversed(_list_backups()):
        restore_from_backup(backup_path)
        if integrity_check():
            return backup_path

    # No usable backup exists: move the corrupted file aside instead of
    # deleting it, and let run_migrations() build a brand-new database.
    if DB_PATH.exists():
        quarantine = DB_PATH.with_name(
            f"{DB_PATH.stem}.corrupt_{datetime.now().strftime('%Y%m%d_%H%M%S')}{DB_PATH.suffix}"
        )
        DB_PATH.rename(quarantine)
    _remove_wal_sidecars()
    return None


# --- Startup ------------------------------------------------------------

def init_db():
    """Run once at application startup: verify integrity, recover if needed,
    apply pending migrations, then take a fresh backup."""
    _ensure_dirs()

    if DB_PATH.exists() and not integrity_check():
        recover_from_corruption()

    run_migrations()
    create_backup()
