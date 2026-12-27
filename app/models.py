"""Domain queries for beds, studio settings, and tanning sessions."""

import math
import time
from datetime import datetime, timedelta

import controller_link
import db
import sales

# Addresses 0-14 are real physical bus addresses (see controller_link /
# protocol.md; 15 is reserved - the firmware logs it differently
# internally). 16-21 are app-only "demo" addresses: never sent over the
# wire, just a marker meaning "simulate this bed, no real hardware". Six is
# plenty - nobody needs more than a handful of demo beds in practice.
MIN_CONTROLLER_ADDRESS = controller_link.MIN_ADDRESS
MAX_REAL_CONTROLLER_ADDRESS = controller_link.MAX_ADDRESS
MIN_DEMO_CONTROLLER_ADDRESS = 16
MAX_CONTROLLER_ADDRESS = 21

MIN_SESSION_MINUTES = 1
MAX_SESSION_MINUTES = 30  # the session form's half clock dial ends here
DEFAULT_SESSION_MINUTES = 5
TEST_SESSION_MINUTES = 1
TEST_PREP_MINUTES = 1

MIN_PREP_MINUTES = 0
MAX_PREP_MINUTES = 20

MIN_COOL_MINUTES = 0
MAX_COOL_MINUTES = 5

MIN_BEDS = 2
MAX_BEDS = 8
DEFAULT_BEDS = 4

# UV lamp wear counter: when lamps are replaced, the operator types in how
# many hours the new ones are rated for (saved along with the rest of the
# bed's settings, see update_bed_settings) - this dropdown offers presets
# for that, though it also takes any typed value.
LAMP_HOURS_MIN = 500
LAMP_HOURS_MAX = 1000
LAMP_HOURS_STEP = 100
DEFAULT_LAMP_HOURS = 800

STAGE_ORDER = ("prep", "active", "cooling")


# --- internal helpers --------------------------------------------------

def _stage_remaining_seconds(session_row):
    """Seconds left of the current stage of a running session (0 once it's
    over) - for the countdown on the pages, which mustn't start from a
    rounded minute (see _stage_and_remaining)."""
    elapsed = (datetime.now() - datetime.fromisoformat(session_row["started_at"])).total_seconds()
    for duration in (session_row["prep_min"], session_row["total_min"], session_row["cool_min"]):
        if elapsed < duration * 60:
            return max(0, math.floor(duration * 60 - elapsed))
        elapsed -= duration * 60
    return 0


def remaining_label(seconds):
    """The time left as the pages show it: whole minutes, as on the
    controller's own display - 3 min 35 s is "3 мин"."""
    return f"{seconds // 60} мин" if seconds >= 60 else "под 1 мин"


def _stage_and_remaining(session_row):
    """Return (stage, remaining_min) for a running session, or (None, 0)
    once prep + active + cooling have all elapsed."""
    started_at = datetime.fromisoformat(session_row["started_at"])
    elapsed_min = (datetime.now() - started_at).total_seconds() / 60

    for stage, duration in (
        ("prep", session_row["prep_min"]),
        ("active", session_row["total_min"]),
        ("cooling", session_row["cool_min"]),
    ):
        if elapsed_min < duration:
            return stage, max(0, round(duration - elapsed_min))
        elapsed_min -= duration

    return None, 0


def _reap_finished_sessions(conn, bed_id=None):
    """Mark running sessions whose stages have fully elapsed as completed."""
    query = "SELECT * FROM sessions WHERE status = 'running'"
    params = ()
    if bed_id is not None:
        query += " AND bed_id = ?"
        params = (bed_id,)
    rows = conn.execute(query, params).fetchall()
    finished_ids = [row["id"] for row in rows if _stage_and_remaining(row)[0] is None]
    if finished_ids:
        with db.transaction(conn):
            now = datetime.now().isoformat(timespec="seconds")
            conn.executemany(
                "UPDATE sessions SET status = 'completed', ended_at = ? WHERE id = ?",
                [(now, fid) for fid in finished_ids],
            )


def _current_session(conn, bed_id):
    return conn.execute(
        "SELECT * FROM sessions WHERE bed_id = ? AND status = 'running' "
        "ORDER BY started_at DESC LIMIT 1",
        (bed_id,),
    ).fetchone()


# The controllers have their own physical buttons - a session can be set,
# started, or stopped directly on the unit with no PC involved at all. For a
# real (non-demo) bed, the DB's own session timer can silently go stale the
# moment someone does that, so before trusting it for display we check it
# against what the hardware actually reports right now and correct it if
# they've drifted apart.
_LIVE_STAGE_MAP = {"free": None, "waiting": "prep", "working": "active", "cooling": "cooling"}
RECONCILE_DRIFT_TOLERANCE_MIN = 2
# Backstop for a just-created/just-changed session: controller_link's
# COMMIT_SETTLE_SECONDS already waits for a Set-Time commit to actually land
# before set_time() returns, which is the real fix for a disagreeing read
# arriving before the commit has taken effect - this is a generous extra
# margin against any other transient misread (e.g. a dropped RF packet)
# nuking a session moments after it legitimately started.
RECONCILE_GRACE_PERIOD_SECONDS = 2.0


def _started_at_for(stage, remaining_min, prep_min, total_min, cool_min, now):
    """Inverse of _stage_and_remaining: the started_at that would make a
    session's elapsed-time computation land exactly on (stage, remaining)."""
    if stage == "prep":
        elapsed = max(0, prep_min - remaining_min)
    elif stage == "active":
        elapsed = prep_min + max(0, total_min - remaining_min)
    else:  # cooling
        elapsed = prep_min + total_min + max(0, cool_min - remaining_min)
    return now - timedelta(minutes=elapsed)


def _is_test_leftover(conn, bed_id, now):
    """Whether a bed found running is just a test run that the controller's
    clock has at a slightly different point than ours."""
    last = conn.execute("SELECT * FROM sessions WHERE bed_id = ? ORDER BY id DESC LIMIT 1", (bed_id,)).fetchone()
    if last is None or not last["is_test"]:
        return False
    length = last["prep_min"] + last["total_min"] + last["cool_min"]
    return now - datetime.fromisoformat(last["started_at"]) < timedelta(minutes=length + 1)


def _reconcile_with_hardware(conn, bed_row, live):
    """Bring a real bed's DB session state back in sync with what the
    controller just reported, if they've drifted apart. A no-op when the
    hardware couldn't be reached this round (`live` is None) - we just fall
    back to whatever the DB last knew rather than erroring the whole page."""
    if live is None:
        return
    live_stage = _LIVE_STAGE_MAP.get(live["status"])
    session = _current_session(conn, bed_row["id"])
    db_stage, db_remaining = (None, 0)
    if session is not None:
        db_stage, db_remaining = _stage_and_remaining(session)
        session_age = (datetime.now() - datetime.fromisoformat(session["started_at"])).total_seconds()
        if session_age < RECONCILE_GRACE_PERIOD_SECONDS:
            return

    if db_stage == live_stage and abs(db_remaining - live["remaining_min"]) <= RECONCILE_DRIFT_TOLERANCE_MIN:
        return  # close enough - don't rewrite on every poll over tiny clock drift

    with db.transaction(conn):
        now = datetime.now()
        if session is not None:
            conn.execute(
                "UPDATE sessions SET status = 'stopped', ended_at = ? WHERE id = ?",
                (now.isoformat(timespec="seconds"), session["id"]),
            )
        if live_stage is not None:
            remaining = live["remaining_min"]
            # The controller may have been started locally using its own
            # stored prep/cool presets, which can differ from this bed's
            # configured values here - clamp so the reported remaining time
            # always fits inside the phase we're about to record, or the
            # elapsed-time math below would place it past the end of that
            # phase entirely.
            prep_min = max(bed_row["prep_min"], remaining) if live_stage == "prep" else bed_row["prep_min"]
            cool_min = max(bed_row["cool_min"], remaining) if live_stage == "cooling" else bed_row["cool_min"]
            # The active-phase duration is only ever learned by observing it
            # directly - while still in prep we don't know it yet, so assume
            # the app's own default until a later poll catches it in "active"
            # and can read the real figure off the remaining-time itself.
            total_min = remaining if live_stage == "active" else DEFAULT_SESSION_MINUTES
            started_at = _started_at_for(live_stage, remaining, prep_min, total_min, cool_min, now)
            conn.execute(
                "INSERT INTO sessions (bed_id, started_at, total_min, prep_min, cool_min, status, is_test) "
                "VALUES (?, ?, ?, ?, ?, 'running', ?)",
                (bed_row["id"], started_at.isoformat(timespec="seconds"), total_min, prep_min, cool_min,
                 int(_is_test_leftover(conn, bed_row["id"], now))),
            )


# The client can poll for status as often as it likes (see index.html's
# fast in-place refresh) without that translating into hammering the shared
# half-duplex serial bus: actual hardware queries are rate-limited here,
# independent of request frequency, so a burst of requests (multiple tabs,
# a bed-detail view open alongside the main screen, ...) just reuses
# whatever the most recent real check found.
#
# The gap is adaptive rather than a flat guess: it's derived from how long
# the last real poll actually took (query_many shares one connection across
# every real bed, so that's ~200ms settle once per batch, not per bed, plus
# ~200ms round trip per bed - measured against real hardware, see
# controller_link.py). A one- or two-bed studio ends up polling roughly
# twice a second; a fuller one backs off automatically rather than letting
# polls pile up on the shared bus.
_last_hw_poll_monotonic = 0.0
_last_hw_poll_duration = 0.0
HW_POLL_MIN_GAP_SECONDS = 0.5  # floor, so even one fast-responding bed doesn't get hit back-to-back
HW_POLL_SAFETY_FACTOR = 1.5  # headroom above the last measured poll duration

# Per-address last-known reachability, for the main screen's connectivity
# indicator - separate from session reconciliation above (which only cares
# about *session* drift, and already silently no-ops when a bed doesn't
# reply). An address with no entry here has never been polled this run
# (serial port not configured yet, or the app just started).
_link_status = {}  # {controller_address: True (replied) / False (didn't)}


def _record_link_status(addresses, live_results):
    for address in addresses:
        _link_status[address] = live_results.get(address) is not None


def _reconcile_real_beds(conn, bed_rows):
    """Query live status for every real bed in one shared connection and
    reconcile each against the DB. Best-effort: if the port is unconfigured
    or unreachable, or hardware was already checked too recently, every
    real bed just falls back to its last-known DB state for this round."""
    global _last_hw_poll_monotonic, _last_hw_poll_duration
    real_beds = [b for b in bed_rows if not is_demo_address(b["controller_address"])]
    if not real_beds:
        return
    addresses = [b["controller_address"] for b in real_beds]
    now = time.monotonic()
    required_gap = max(HW_POLL_MIN_GAP_SECONDS, _last_hw_poll_duration * HW_POLL_SAFETY_FACTOR)
    if now - _last_hw_poll_monotonic < required_gap:
        return
    port = get_serial_port()
    if not port:
        # Nothing to poll with at all - every real bed is unreachable by
        # definition, not just "unknown" (which would otherwise read as
        # the dim/neutral first-run state even though this is a real,
        # ongoing problem - port was never set up, or got cleared).
        for address in addresses:
            _link_status[address] = False
        return
    _last_hw_poll_monotonic = now
    try:
        live_results = controller_link.query_many(port, addresses)
    except controller_link.ControllerLinkError:
        # The port itself failed to open (e.g. the USB-serial adapter was
        # unplugged) - every real bed is unreachable, not just "whatever
        # it last was", or a bed that was online right up until the port
        # died would keep showing a stale "online" forever.
        for address in addresses:
            _link_status[address] = False
        return
    finally:
        _last_hw_poll_duration = time.monotonic() - now
    _record_link_status(addresses, live_results)
    for bed in real_beds:
        _reconcile_with_hardware(conn, bed, live_results.get(bed["controller_address"]))


def _link_status_for(controller_address):
    """None for a demo bed (no hardware concept applies at all) or one
    missing its address; "unknown" before the first poll this run has had
    a chance to reach it; otherwise "online"/"offline" from the most
    recent poll - see _record_link_status."""
    if is_demo_address(controller_address):
        return None
    online = _link_status.get(controller_address)
    if online is None:
        return "unknown"
    return "online" if online else "offline"


def _picture_src(bed_id, picture_path):
    path = (picture_path or "").strip()
    if not path:
        return ""
    if path.startswith(("http://", "https://", "/static/")):
        return path
    # A local filesystem path: browsers block file:// subresource loads from
    # an http(s) page, so route it through our own server instead, which can
    # read the file directly (see the /bed/<id>/photo view in app.py).
    return f"/bed/{bed_id}/photo"


def _session_main_known(conn, session_id):
    """Whether a session's main (tanning) time is actually known. Only
    sessions started from this app are - they always get a session_payment
    row in the protocol, even at 0 €. One the reconciler picked up after it
    was started on the controller itself only has a guessed main time (the
    controller's Status reply doesn't carry it during prep)."""
    return conn.execute(
        "SELECT 1 FROM sales_log WHERE session_id = ? AND kind = 'session_payment' LIMIT 1",
        (session_id,),
    ).fetchone() is not None


def _serialize(conn, bed_row, session_row):
    bed = dict(bed_row)
    bed["picture_src"] = _picture_src(bed_row["id"], bed_row["picture_path"])
    bed["is_demo"] = is_demo_address(bed_row["controller_address"])
    bed["link_status"] = _link_status_for(bed_row["controller_address"])
    # (_lamp_hours: truncated toward zero, not floored - "90 min left" reads as "1 ч." and
    # "90 min over" as "-1 ч.", same whole-number trimming either side of
    # zero, rather than floor's -2 for the negative case.)
    bed["lamp_remaining_hours"] = _lamp_hours(bed_row["lamp_remaining_min"])
    bed["lamp_overdue"] = bed_row["lamp_remaining_min"] < 0
    if session_row is not None:
        stage, remaining_min = _stage_and_remaining(session_row)
        bed["status"] = "running"
        bed["stage"] = stage
        bed["remaining_min"] = remaining_min
        bed["remaining_sec"] = _stage_remaining_seconds(session_row)
        bed["prep_min_session"] = session_row["prep_min"]
        bed["active_min_session"] = session_row["total_min"]
        bed["cool_min_session"] = session_row["cool_min"]
        bed["cash_amount_session"] = session_row["cash_amount"]
        bed["card_amount_session"] = session_row["card_amount"]
        bed["is_test"] = bool(session_row["is_test"])
        bed["main_known"] = _session_main_known(conn, session_row["id"])
    else:
        bed["status"] = "idle"
    return bed


# --- beds ----------------------------------------------------------------

def list_beds():
    conn = db.get_connection()
    try:
        _reap_finished_sessions(conn)
        beds = conn.execute("SELECT * FROM beds ORDER BY sort_order").fetchall()
        _reconcile_real_beds(conn, beds)
        return [_serialize(conn, bed, _current_session(conn, bed["id"])) for bed in beds]
    finally:
        conn.close()


def get_bed(bed_id):
    conn = db.get_connection()
    try:
        _reap_finished_sessions(conn, bed_id)
        bed = conn.execute("SELECT * FROM beds WHERE id = ?", (bed_id,)).fetchone()
        if bed is None:
            return None
        _reconcile_real_beds(conn, [bed])
        return _serialize(conn, bed, _current_session(conn, bed_id))
    finally:
        conn.close()


def _strip_wrapping_quotes(text):
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1].strip()
    return text


def _clamp_controller_address(value):
    value = int(value)
    if value < MIN_CONTROLLER_ADDRESS:
        return MIN_CONTROLLER_ADDRESS
    if value > MAX_CONTROLLER_ADDRESS:
        return MAX_CONTROLLER_ADDRESS
    if MAX_REAL_CONTROLLER_ADDRESS < value < MIN_DEMO_CONTROLLER_ADDRESS:
        # Address 15 is reserved and not a valid choice either side of the
        # gap - fall back to the nearest real address rather than erroring.
        return MAX_REAL_CONTROLLER_ADDRESS
    return value


def is_demo_address(controller_address):
    """True if this address means 'simulate, no real hardware' - i.e. it's
    unset, or in the 16-32 demo range. False only for a real 0-14 address."""
    return controller_address is None or controller_address >= MIN_DEMO_CONTROLLER_ADDRESS


def update_bed_settings(bed_id, number, model, prep_min, cool_min, picture_path,
                         controller_address="", price_per_min=0, lamp_hours=None):
    prep_min = max(MIN_PREP_MINUTES, min(MAX_PREP_MINUTES, int(prep_min)))
    cool_min = max(MIN_COOL_MINUTES, min(MAX_COOL_MINUTES, int(cool_min)))
    price_per_min = max(0.0, float(price_per_min or 0))
    # Pasting a path from a terminal or file manager often brings along
    # wrapping quotes (e.g. '/path/with spaces/file.jpg') - strip those
    # rather than storing a path that will never match a real file.
    picture_path = _strip_wrapping_quotes((picture_path or "").strip())
    number = (number or "").strip()
    model = (model or "").strip()

    controller_address = str(controller_address).strip()
    controller_address = None if controller_address == "" else _clamp_controller_address(controller_address)

    conn = db.get_connection()
    try:
        with db.transaction(conn):
            bed = conn.execute(
                "SELECT number, model, lamp_remaining_min, lamp_reset_at, lamp_reset_hours FROM beds WHERE id = ?",
                (bed_id,),
            ).fetchone()
            if bed is None:
                raise ValueError(f"Unknown bed id {bed_id}")
            # The lamp field shows the counter's current hours, and the form
            # sends it back with every save. Only a changed number means the
            # lamps were changed: then the counter restarts from it and the
            # date is recorded. Any other save leaves the counter alone,
            # minutes included (see _consume_lamp_minutes for the other side
            # of it, the per-session decrement).
            lamp_remaining_min = bed["lamp_remaining_min"]
            lamp_reset_at, lamp_reset_hours = bed["lamp_reset_at"], bed["lamp_reset_hours"]
            if lamp_hours is not None and int(lamp_hours) != _lamp_hours(lamp_remaining_min):
                lamp_reset_hours = max(0, int(lamp_hours))
                lamp_remaining_min = lamp_reset_hours * 60
                lamp_reset_at = datetime.now().isoformat(timespec="seconds")
            conn.execute(
                "UPDATE beds SET number = ?, model = ?, prep_min = ?, cool_min = ?, "
                "picture_path = ?, controller_address = ?, price_per_min = ?, "
                "lamp_remaining_min = ?, lamp_reset_at = ?, lamp_reset_hours = ? WHERE id = ?",
                (
                    number or bed["number"],
                    model or bed["model"],
                    prep_min,
                    cool_min,
                    picture_path,
                    controller_address,
                    price_per_min,
                    lamp_remaining_min,
                    lamp_reset_at,
                    lamp_reset_hours,
                    bed_id,
                ),
            )
    finally:
        conn.close()


def _lamp_hours(remaining_min):
    """The lamp counter as shown: whole hours, truncated toward zero."""
    return math.trunc(remaining_min / 60)


def _consume_lamp_minutes(conn, bed_id, minutes):
    """Count tanning minutes against the lamp counter - called from inside
    the same transaction a session is started or extended in, so the two
    never drift apart. Free to run the counter below zero; that's the
    overdue-for-replacement signal bed_detail's warning popup looks for."""
    if minutes:
        conn.execute(
            "UPDATE beds SET lamp_remaining_min = lamp_remaining_min - ? WHERE id = ?",
            (minutes, bed_id),
        )


def list_controller_addresses_in_use(exclude_bed_id=None):
    """Return {address: bed_id} for every bed that already has a controller
    address assigned, optionally leaving one bed's own assignment out."""
    conn = db.get_connection()
    try:
        query = "SELECT id, controller_address FROM beds WHERE controller_address IS NOT NULL"
        params = ()
        if exclude_bed_id is not None:
            query += " AND id != ?"
            params = (exclude_bed_id,)
        rows = conn.execute(query, params).fetchall()
        return {row["controller_address"]: row["id"] for row in rows}
    finally:
        conn.close()


# --- studio settings ---------------------------------------------------

def get_bed_count():
    conn = db.get_connection()
    try:
        row = conn.execute("SELECT bed_count FROM settings WHERE id = 1").fetchone()
        return row["bed_count"] if row is not None else DEFAULT_BEDS
    finally:
        conn.close()


def set_bed_count(new_count):
    new_count = max(MIN_BEDS, min(MAX_BEDS, int(new_count)))
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute("UPDATE settings SET bed_count = ? WHERE id = 1", (new_count,))
            existing_ids = {row["id"] for row in conn.execute("SELECT id FROM beds")}

            for bed_id in existing_ids:
                if bed_id > new_count:
                    conn.execute("DELETE FROM beds WHERE id = ?", (bed_id,))

            for bed_id in range(1, new_count + 1):
                if bed_id not in existing_ids:
                    conn.execute(
                        "INSERT INTO beds (id, number, model, kind, sort_order, "
                        "prep_min, cool_min, picture_path) "
                        "VALUES (?, ?, ?, 'lie', ?, 0, 0, '')",
                        (bed_id, f"No {bed_id}", "Неконфигуриран", bed_id),
                    )
    finally:
        conn.close()
    return new_count


def get_serial_port():
    conn = db.get_connection()
    try:
        row = conn.execute("SELECT serial_port FROM settings WHERE id = 1").fetchone()
        return row["serial_port"] if row is not None else ""
    finally:
        conn.close()


def set_serial_port(port):
    port = (port or "").strip()
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute("UPDATE settings SET serial_port = ? WHERE id = 1", (port,))
    finally:
        conn.close()
    return port


def get_chip_reader_name():
    conn = db.get_connection()
    try:
        row = conn.execute("SELECT chip_reader_name FROM settings WHERE id = 1").fetchone()
        return row["chip_reader_name"] if row is not None else ""
    finally:
        conn.close()


def set_chip_reader_name(name):
    name = (name or "").strip()
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute("UPDATE settings SET chip_reader_name = ? WHERE id = 1", (name,))
    finally:
        conn.close()
    return name


def get_chip_studio_identity():
    conn = db.get_connection()
    try:
        row = conn.execute(
            "SELECT chip_studio_name, chip_studio_number FROM settings WHERE id = 1"
        ).fetchone()
        if row is None:
            return {"name": "Solar Studio", "number": 0}
        return {"name": row["chip_studio_name"], "number": row["chip_studio_number"]}
    finally:
        conn.close()


def set_chip_studio_identity(name, number):
    name = (name or "").strip() or "Solar Studio"
    number = max(0, min(255, int(number or 0)))
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute(
                "UPDATE settings SET chip_studio_name = ?, chip_studio_number = ? WHERE id = 1",
                (name, number),
            )
    finally:
        conn.close()
    return {"name": name, "number": number}


def get_chip_known_studio_numbers_text():
    """The raw, as-typed setting (for display/editing) - use
    get_chip_known_studio_numbers() for the resolved set used by the
    actual pre-filter check."""
    conn = db.get_connection()
    try:
        row = conn.execute(
            "SELECT chip_known_studio_numbers FROM settings WHERE id = 1"
        ).fetchone()
        return row["chip_known_studio_numbers"] if row is not None else ""
    finally:
        conn.close()


def get_chip_known_studio_numbers():
    """This studio's own number (get_chip_studio_identity) is always
    implicitly included - the extra numbers here are other branches in
    the same chain (same shared PSC) whose cards should also be
    accepted. Not a security boundary by itself (the PSC is what
    actually proves chain membership) - just a cheap, read-only
    pre-filter so a write is never attempted against an unrelated card
    on the strength of studio_number alone (see sales._require_known_studio)."""
    conn = db.get_connection()
    try:
        row = conn.execute(
            "SELECT chip_studio_number, chip_known_studio_numbers FROM settings WHERE id = 1"
        ).fetchone()
        if row is None:
            return {0}
        numbers = {row["chip_studio_number"]}
        for part in (row["chip_known_studio_numbers"] or "").split(","):
            part = part.strip()
            if part.isdigit():
                numbers.add(int(part))
        return numbers
    finally:
        conn.close()


def set_chip_known_studio_numbers(text):
    text = (text or "").strip()
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute(
                "UPDATE settings SET chip_known_studio_numbers = ? WHERE id = 1", (text,)
            )
    finally:
        conn.close()
    return text


def get_chip_psc():
    """This chain's actual shared secret PSC (plain 6-hex-digit text,
    e.g. 'A1B2C3') - written onto every newly issued card
    (sales.issue_chip_card) so cards end up protected by a real secret
    instead of staying at the universal default FFFFFF every blank
    SLE4442 starts with."""
    conn = db.get_connection()
    try:
        row = conn.execute("SELECT chip_studio_psc FROM settings WHERE id = 1").fetchone()
        return row["chip_studio_psc"] if row is not None else "FFFFFF"
    finally:
        conn.close()


def set_chip_psc(text):
    """Non-hex characters are stripped and the result uppercased; a
    value that isn't exactly 6 hex digits after that is rejected rather
    than saved; a short/malformed PSC would make every future card
    write fail, not just this one."""
    cleaned = "".join(ch for ch in (text or "").strip().upper() if ch in "0123456789ABCDEF")
    if len(cleaned) != 6:
        raise ValueError("Защитният код (PSC) трябва да е точно 6 шестнадесетични цифри (0-9, A-F).")
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute("UPDATE settings SET chip_studio_psc = ? WHERE id = 1", (cleaned,))
    finally:
        conn.close()
    return cleaned


# (value, label) in the order offered on the Studio page.
CARD_MODES = [
    ("barcode", "Баркод карти"),
    ("both", "Баркод и чип карти"),
    ("chip", "Чип карти"),
]


def get_card_mode():
    """Which kinds of cards the studio works with: "barcode", "both" or
    "chip". Pages hide whatever belongs to the other kind."""
    conn = db.get_connection()
    try:
        row = conn.execute("SELECT card_mode FROM settings WHERE id = 1").fetchone()
        return row["card_mode"] if row is not None else "both"
    finally:
        conn.close()


def set_card_mode(mode):
    if mode not in dict(CARD_MODES):
        raise ValueError(f"Unknown card mode {mode!r}")
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute("UPDATE settings SET card_mode = ? WHERE id = 1", (mode,))
    finally:
        conn.close()


# (value, label) in the order offered on the Studio page.
WINDOW_MODES = [
    ("default", "Стандартен размер, центриран"),
    ("maximized", "Максимизиран"),
]


def get_window_mode():
    """How the app's own window should open: "default" (fixed size,
    centered) or "maximized". Read once at startup by run.py - changing it
    here only takes effect the next time the app is started."""
    conn = db.get_connection()
    try:
        row = conn.execute("SELECT window_mode FROM settings WHERE id = 1").fetchone()
        return row["window_mode"] if row is not None else "default"
    finally:
        conn.close()


def set_window_mode(mode):
    if mode not in dict(WINDOW_MODES):
        raise ValueError(f"Unknown window mode {mode!r}")
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute("UPDATE settings SET window_mode = ? WHERE id = 1", (mode,))
    finally:
        conn.close()


def get_default_card_deposit():
    """Pre-fills the deposit field when issuing or replacing a card, of
    either kind (cards.html, card_detail.html) - what a studio actually charges
    for a new card is a fixed house policy, not something staff should
    have to remember and re-type by hand every time."""
    conn = db.get_connection()
    try:
        row = conn.execute("SELECT default_card_deposit FROM settings WHERE id = 1").fetchone()
        return row["default_card_deposit"] if row is not None else 0.0
    finally:
        conn.close()


def set_default_card_deposit(amount):
    amount = max(0.0, round(float(amount or 0), 2))
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute("UPDATE settings SET default_card_deposit = ? WHERE id = 1", (amount,))
    finally:
        conn.close()
    return amount


def get_extra_backup_paths_text():
    """The raw, as-typed setting (for display/editing) - see
    db._extra_backup_paths for the parsed list actually used when a
    backup is taken."""
    conn = db.get_connection()
    try:
        row = conn.execute("SELECT extra_backup_paths FROM settings WHERE id = 1").fetchone()
        return row["extra_backup_paths"] if row is not None else ""
    finally:
        conn.close()


def set_extra_backup_paths(text):
    text = (text or "").strip()
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute("UPDATE settings SET extra_backup_paths = ? WHERE id = 1", (text,))
    finally:
        conn.close()
    return text


# --- sessions ------------------------------------------------------------

def _require_serial_port():
    port = get_serial_port()
    if not port:
        raise controller_link.ControllerLinkError(
            "Не е зададен сериен порт - задайте го в страница Студио."
        )
    return port


def start_session(bed_id, total_min=DEFAULT_SESSION_MINUTES):
    """Start a session with no payment attached (e.g. a free/demo run)."""
    return start_session_with_payment(bed_id, total_min=total_min)


def start_test_session(bed_id):
    """Run the bed for one minute, after a minute of preparation and followed
    by its usual cooling, to check that it works. Free, not in the protocol (no sales_log row) and
    left out of the statistics (sessions.is_test). Raises sales.PaymentError
    if the bed is already in use."""
    conn = db.get_connection()
    try:
        _reap_finished_sessions(conn, bed_id)
        bed = conn.execute("SELECT controller_address, cool_min FROM beds WHERE id = ?", (bed_id,)).fetchone()
        if bed is None:
            raise ValueError(f"Unknown bed id {bed_id}")
        if _current_session(conn, bed_id) is not None:
            raise sales.PaymentError("Солариумът вече работи - тестов пуск е възможен само когато е свободен.")
        if not is_demo_address(bed["controller_address"]):
            controller_link.set_time(
                _require_serial_port(), bed["controller_address"],
                TEST_PREP_MINUTES, TEST_SESSION_MINUTES, bed["cool_min"],
            )
        with db.transaction(conn):
            _consume_lamp_minutes(conn, bed_id, TEST_SESSION_MINUTES)
            conn.execute(
                "INSERT INTO sessions (bed_id, started_at, total_min, prep_min, cool_min, status, is_test) "
                "VALUES (?, ?, ?, ?, ?, 'running', 1)",
                (bed_id, datetime.now().isoformat(timespec="seconds"),
                 TEST_SESSION_MINUTES, TEST_PREP_MINUTES, bed["cool_min"]),
            )
    finally:
        conn.close()


def _charge_chip_or_undo(bed, undo_times, charge_args, studio_args, expected):
    """Charge the chip card for a session the bed has just confirmed. If that
    fails (typically: the card was pulled out meanwhile), put the bed back
    with undo_times() -> (prep, main, cool) and raise, so nobody tans unpaid.

    Returns (result, unpaid_error). unpaid_error is None normally; if the bed
    couldn't be put back either, it's the PaymentError to raise *after*
    recording the session - result then has zero amounts, so the protocol
    shows it as unpaid instead of not showing it at all."""
    try:
        return sales.charge_chip_card_for_session(*charge_args, **studio_args, expected=expected), None
    except Exception as exc:
        reason = str(exc).rstrip(". ")
        try:
            if not is_demo_address(bed["controller_address"]):
                controller_link.set_time(_require_serial_port(), bed["controller_address"], *undo_times())
        except controller_link.ControllerLinkError:
            due = expected["all_cash_amount"]
            unpaid = {**expected, "chip_amount": 0.0, "cash_amount": 0.0, "due": due}
            return unpaid, sales.PaymentError(
                f"ВНИМАНИЕ: солариумът работи с НЕПЛАТЕНИ минути! Вземете {due:.2f} € в брой или го спрете. "
                f"Чип картата не е таксувана ({reason}), а солариумът не отговори на командата за отмяна."
            )
        raise sales.PaymentError(
            f"Плащането с чип карта не мина и нищо не е пуснато или добавено ({reason}). "
            "Проверете баланса на картата и опитайте отново."
        ) from exc


def start_session_with_payment(bed_id, total_min=DEFAULT_SESSION_MINUTES,
                                card_id=None, requested_card_amount=0,
                                chip_amount=0, chip_reader_name=None):
    """Start a session, charging it to card balance, cash, or a mix - a
    virtual card (requested_card_amount, deducted from its FIFO lots) or
    a physical chip card (chip_amount) are mutually exclusive; the
    caller should only ever supply one. For a bed on a real controller
    address (0-14) this only commits once the controller has confirmed
    the Set-Time handshake (protocol.md §5) - if that fails, nothing is
    written and the exception propagates so the caller can surface it,
    rather than showing a session as running when the physical bed
    never got the command.

    Order of operations matters here: a chip card is checked first, so a
    missing or invalid one never starts the bed. The hardware handshake
    then runs *before* the card is actually charged, so a dropped HC-12
    link or similar never ends up deducting real money for a session the
    bed never started; if the charge then fails, the bed is stopped again
    (see _charge_chip_or_undo). A virtual card's lot deduction, by contrast, runs
    inside the same database transaction as the session row (see
    sales.consume_card_lots_for_minutes), so it rolls back automatically
    on any failure, hardware included - a chip card's balance lives on
    the physical card itself and can't be rolled back that way, which is
    exactly why it has to go last.
    """
    total_min = max(MIN_SESSION_MINUTES, min(MAX_SESSION_MINUTES, int(total_min)))
    use_chip = bool(chip_amount) and float(chip_amount) > 0

    conn = db.get_connection()
    try:
        _reap_finished_sessions(conn, bed_id)
        bed = conn.execute(
            "SELECT id, prep_min, cool_min, controller_address, price_per_min FROM beds WHERE id = ?",
            (bed_id,),
        ).fetchone()
        if bed is None:
            raise ValueError(f"Unknown bed id {bed_id}")
        if _current_session(conn, bed_id) is not None:
            return  # a session is already running, nothing to do

        if use_chip:
            charge_args = (bed_id, total_min, chip_amount, chip_reader_name)
            studio_args = {
                "this_studio_number": get_chip_studio_identity()["number"],
                "allowed_studio_numbers": get_chip_known_studio_numbers(),
            }
            expected = sales.check_chip_card_for_session(*charge_args, **studio_args)

        if not is_demo_address(bed["controller_address"]):
            port = _require_serial_port()
            controller_link.set_time(
                port, bed["controller_address"], bed["prep_min"], total_min, bed["cool_min"]
            )

        chip_result = unpaid_error = None
        if use_chip:
            chip_result, unpaid_error = _charge_chip_or_undo(
                bed, lambda: (0, 0, 0), charge_args, studio_args, expected
            )

        with db.transaction(conn):
            if use_chip:
                card_amount, cash_amount = chip_result["chip_amount"], chip_result["cash_amount"]
            else:
                card_amount, cash_amount = sales.consume_card_lots_for_minutes(
                    conn, bed_id, total_min, card_id, requested_card_amount
                )
            _consume_lamp_minutes(conn, bed_id, total_min)

            cur = conn.execute(
                "INSERT INTO sessions (bed_id, started_at, total_min, prep_min, cool_min, status, "
                "cash_amount, card_amount, card_id) VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?)",
                (
                    bed_id,
                    datetime.now().isoformat(timespec="seconds"),
                    total_min,
                    bed["prep_min"],
                    bed["cool_min"],
                    cash_amount,
                    card_amount,
                    card_id if (not use_chip and card_amount > 0) else None,
                ),
            )
            description = f"Солариум №{bed_id}, {total_min} мин"
            if use_chip:
                description += f", чип карта №{chip_result['client_number']}{chip_result['studio_note']}"
            if unpaid_error is not None:
                description += f" - НЕПЛАТЕНО, дължимо {chip_result['due']:.2f} €"
            sales.record_sale(
                conn, "session_payment", description,
                cash_amount=cash_amount, card_amount=card_amount,
                bed_id=bed_id, card_id=card_id if (not use_chip and card_amount > 0) else None,
                session_id=cur.lastrowid,
                chip_client_number=chip_result["client_number"] if use_chip else None,
                chip_studio_number=chip_result["studio_number"] if use_chip else None,
            )
        if unpaid_error is not None:
            raise unpaid_error
    finally:
        conn.close()


def _refund_unused_minutes(conn, bed, session, username=None):
    """Give back what the unused tanning minutes of a session stopped early
    were paid with (see sales.plan_session_refund): cash is recorded as paid
    out, barcode card money goes back onto the card, and chip card money
    waits in chip_refunds until the card is in the reader. Also gives the
    minutes back to the lamp counter. Returns the unused minutes (0: no
    refund). Runs inside stop_session's transaction."""
    stage, _ = _stage_and_remaining(session)
    if session["is_test"] or stage not in ("prep", "active"):
        return 0
    elapsed_min = (datetime.now() - datetime.fromisoformat(session["started_at"])).total_seconds() / 60
    if stage == "prep":
        unused = session["total_min"]
    else:  # a started minute counts as used
        unused = max(0, math.floor(session["prep_min"] + session["total_min"] - elapsed_min))
    if unused <= 0:
        return 0
    already = conn.execute(
        "SELECT 1 FROM sales_log WHERE session_id = ? AND kind = 'session_payment' "
        "AND (cash_amount < 0 OR card_amount < 0) "
        "UNION SELECT 1 FROM chip_refunds WHERE session_id = ?",
        (session["id"], session["id"]),
    ).fetchone()
    if already:  # a session is paid back once, whatever happens to it after
        return 0
    _consume_lamp_minutes(conn, bed["id"], -unused)
    plan = sales.plan_session_refund(conn, session, unused, bed["price_per_min"])
    what = f"Връщане за солариум №{bed['id']}: неизползвани {unused} мин"
    if plan["cash"]:
        sales.record_sale(conn, "session_payment", f"{what}, в брой", cash_amount=-plan["cash"],
                          bed_id=bed["id"], session_id=session["id"], created_by=username)
    for card_id, amount in plan["card"].items():
        sales.restore_card_money(conn, card_id, amount)
        sales.record_sale(conn, "session_payment", what + sales._paid_with_card_note(conn, card_id),
                          card_amount=-amount, bed_id=bed["id"], card_id=card_id,
                          session_id=session["id"], created_by=username)
    for (client_number, studio_number), amount in plan["chip"].items():
        known = sales.find_chip_card_by_client_number(client_number)
        conn.execute(
            "INSERT INTO chip_refunds (session_id, bed_id, client_number, studio_number, client_name, "
            "amount, unused_min, created_at, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (session["id"], bed["id"], client_number, studio_number, known["name"] if known else "",
             amount, unused, datetime.now().isoformat(timespec="seconds"), username),
        )
    returned = plan["cash"] + sum(plan["card"].values()) + sum(plan["chip"].values())
    cash_back = min(session["cash_amount"], plan["cash"])
    conn.execute(
        "UPDATE sessions SET cash_amount = ROUND(MAX(0, cash_amount - ?), 2), "
        "card_amount = ROUND(MAX(0, card_amount - ?), 2) WHERE id = ?",
        (cash_back, round(returned - cash_back, 2), session["id"]),
    )
    return unused


def stop_session(bed_id, username=None):
    """Stop a session - mirrors what the controller's own physical Stop
    button does (ProcessButtons() in the firmware):

    - during the active phase, this moves straight into the full configured
      cooling phase rather than cutting off abruptly - the bed is hot and
      needs to cool down, same as if the session had finished on its own.
      Pressing Stop *again* while it's cooling is the second chance that
      actually ends the session.
    - during prep, or once already cooling (or when there's no cooling
      time configured at all), this ends the session immediately - there's
      nothing to cool down from during prep, and cooling is either already
      underway or doesn't apply.

    For a real controller, the DB is only updated once the corresponding
    Set-Time handshake is confirmed, so the UI never claims a state the
    physical bed hasn't actually reached.

    Tanning minutes left unused are paid back (_refund_unused_minutes).
    Returns the session's id if something was, else None.
    """
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            bed = conn.execute(
                "SELECT id, controller_address, price_per_min FROM beds WHERE id = ?", (bed_id,)
            ).fetchone()
            if bed is None:
                raise ValueError(f"Unknown bed id {bed_id}")

            session = _current_session(conn, bed_id)
            if session is None:
                return None
            stage = _stage_and_remaining(session)[0]
            enter_cooling = stage == "active" and session["cool_min"] > 0

            if not is_demo_address(bed["controller_address"]):
                port = _require_serial_port()
                cool_arg = session["cool_min"] if enter_cooling else 0
                controller_link.set_time(port, bed["controller_address"], 0, 0, cool_arg)

            refunded = _refund_unused_minutes(conn, bed, session, username)

            if enter_cooling:
                new_started_at = _started_at_for(
                    "cooling",
                    session["cool_min"],
                    session["prep_min"],
                    session["total_min"],
                    session["cool_min"],
                    datetime.now(),
                )
                conn.execute(
                    "UPDATE sessions SET started_at = ? WHERE id = ?",
                    (new_started_at.isoformat(timespec="seconds"), session["id"]),
                )
            else:
                conn.execute(
                    "UPDATE sessions SET status = 'stopped', ended_at = ? "
                    "WHERE bed_id = ? AND status = 'running'",
                    (datetime.now().isoformat(timespec="seconds"), bed_id),
                )
        return session["id"] if refunded else None
    finally:
        conn.close()


def skip_prep(bed_id):
    """Skip the remaining preparation time and move straight into the active
    phase - this is what the controller's own physical Start button does
    locally while pre_time is still counting down (ProcessButtons() in the
    firmware just zeroes pre_time and re-evaluates status).

    For a real controller, that same effect is reproduced remotely by
    re-running the Set-Time handshake with pre=0 and the original
    main/cool values (the dedicated wire "Start" command only works in a
    firmware test-only edge case - see protocol.md §4.2 - so it can't be
    used for this in general). For a demo bed it's a pure DB update: the
    session's started_at is shifted back by its prep_min, which makes the
    elapsed-time stage calculation land exactly at the start of the active
    phase with the full main_min remaining.

    A no-op if the bed isn't currently in its preparation phase.
    """
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            bed = conn.execute(
                "SELECT controller_address FROM beds WHERE id = ?", (bed_id,)
            ).fetchone()
            if bed is None:
                raise ValueError(f"Unknown bed id {bed_id}")

            session = _current_session(conn, bed_id)
            if session is None:
                return
            stage, _ = _stage_and_remaining(session)
            if stage != "prep":
                return

            if not is_demo_address(bed["controller_address"]):
                port = _require_serial_port()
                controller_link.set_time(
                    port,
                    bed["controller_address"],
                    0,
                    session["total_min"],
                    session["cool_min"],
                )

            # Rewind started_at so elapsed time already equals prep_min
            # exactly - i.e. "preparation just finished", landing at the
            # very start of the active phase with the full main_min left.
            new_started_at = datetime.now() - timedelta(minutes=session["prep_min"])
            conn.execute(
                "UPDATE sessions SET started_at = ? WHERE id = ?",
                (new_started_at.isoformat(timespec="seconds"), session["id"]),
            )
    finally:
        conn.close()


def extend_session_with_payment(bed_id, new_total_min, card_id=None, requested_card_amount=0,
                                chip_amount=0, chip_reader_name=None):
    """Add tanning minutes to a session that's preparing or already tanning,
    paid the same way as a new session (barcode card, chip card, cash, or a
    mix) - new_total_min is the new main time, so only the added minutes are
    charged. Not possible once cooling, nor when the current main time isn't
    actually known (see _session_main_known).

    For a real controller the new time goes out as a fresh Set-Time
    handshake. While preparing, the prep time is set to what's left of it
    (rounded up, so the countdown never jumps straight into tanning while
    the customer may not be on the bed yet); while tanning, the minutes are
    added to what the controller has left (controller_link.add_main_time). Same ordering as start_session_with_payment:
    nothing is charged unless the controller confirmed.

    Raises sales.PaymentError for anything the operator needs to fix.
    """
    use_chip = bool(chip_amount) and float(chip_amount) > 0

    conn = db.get_connection()
    try:
        _reap_finished_sessions(conn, bed_id)
        bed = conn.execute(
            "SELECT id, controller_address, price_per_min FROM beds WHERE id = ?", (bed_id,)
        ).fetchone()
        if bed is None:
            raise ValueError(f"Unknown bed id {bed_id}")
        session = _current_session(conn, bed_id)
        stage = _stage_and_remaining(session)[0] if session is not None else None
        if stage not in ("prep", "active"):
            raise sales.PaymentError("Минути могат да се добавят само по време на подготовка или сесия.")
        if not _session_main_known(conn, session["id"]):
            raise sales.PaymentError(
                "Сесията е пусната от контролера - времето ѝ не е известно и не може да се удължи оттук."
            )
        new_total_min = min(MAX_SESSION_MINUTES, int(new_total_min))
        added_min = new_total_min - session["total_min"]
        if added_min < 1:
            raise sales.PaymentError("Новото време трябва да е по-дълго от текущото.")

        # Fail on a bad barcode card (returned, unknown) before touching the bed.
        if not use_chip and card_id and requested_card_amount:
            sales.quote_session_payment(bed_id, added_min, card_id, requested_card_amount)
        if use_chip:
            charge_args = (bed_id, added_min, chip_amount, chip_reader_name)
            studio_args = {
                "this_studio_number": get_chip_studio_identity()["number"],
                "allowed_studio_numbers": get_chip_known_studio_numbers(),
            }
            expected = sales.check_chip_card_for_session(*charge_args, **studio_args)

        now = datetime.now()
        elapsed_min = (now - datetime.fromisoformat(session["started_at"])).total_seconds() / 60
        is_demo = is_demo_address(bed["controller_address"])
        if stage == "prep":
            stage_left_min = max(1, math.ceil(session["prep_min"] - elapsed_min))
            undo_times = (stage_left_min, session["total_min"], session["cool_min"])
            if not is_demo:
                controller_link.set_time(
                    _require_serial_port(), bed["controller_address"],
                    stage_left_min, new_total_min, session["cool_min"],
                )
        else:
            main_left_min = max(1, math.ceil(session["prep_min"] + session["total_min"] - elapsed_min))
            stage_left_min = main_left_min + added_min
            if not is_demo:
                main_left_min, stage_left_min = controller_link.add_main_time(
                    _require_serial_port(), bed["controller_address"], added_min, session["cool_min"]
                )
                now = datetime.now()
            undo_times = (0, main_left_min, session["cool_min"])

        chip_result = unpaid_error = None
        if use_chip:
            chip_result, unpaid_error = _charge_chip_or_undo(
                bed, lambda: undo_times, charge_args, studio_args, expected,
            )

        with db.transaction(conn):
            if use_chip:
                card_amount, cash_amount = chip_result["chip_amount"], chip_result["cash_amount"]
            else:
                card_amount, cash_amount = sales.consume_card_lots_for_minutes(
                    conn, bed_id, added_min, card_id, requested_card_amount
                )
            _consume_lamp_minutes(conn, bed_id, added_min)
            paid_by_card_id = card_id if (not use_chip and card_amount > 0) else None
            # Shift started_at so the stored phase ends exactly when the
            # controller's (rounded-up) countdown now does.
            new_started_at = _started_at_for(
                stage, stage_left_min, session["prep_min"], new_total_min, session["cool_min"], now
            )
            conn.execute(
                "UPDATE sessions SET total_min = ?, started_at = ?, cash_amount = cash_amount + ?, "
                "card_amount = card_amount + ?, card_id = COALESCE(card_id, ?) WHERE id = ?",
                (new_total_min, new_started_at.isoformat(timespec="seconds"),
                 cash_amount, card_amount, paid_by_card_id, session["id"]),
            )
            description = (
                f"Добавени {added_min} мин към солариум №{bed_id} "
                f"({session['total_min']} → {new_total_min} мин)"
            )
            if use_chip:
                description += f", чип карта №{chip_result['client_number']}{chip_result['studio_note']}"
            if unpaid_error is not None:
                description += f" - НЕПЛАТЕНО, дължимо {chip_result['due']:.2f} €"
            sales.record_sale(
                conn, "session_payment", description,
                cash_amount=cash_amount, card_amount=card_amount,
                bed_id=bed_id, card_id=paid_by_card_id, session_id=session["id"],
                chip_client_number=chip_result["client_number"] if use_chip else None,
                chip_studio_number=chip_result["studio_number"] if use_chip else None,
            )
        if unpaid_error is not None:
            raise unpaid_error
        return added_min
    finally:
        conn.close()
