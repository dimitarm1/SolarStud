"""Domain queries for bed/recharge pricing, loyalty cards, cosmetics stock,
and the daily sales log."""

import re
from datetime import datetime

import chipcard
import db


class PaymentError(Exception):
    """Raised for sales/POS domain failures (invalid or depleted card,
    insufficient stock, ...) - mirrors controller_link.ControllerLinkError."""


# --- internal helpers ----------------------------------------------------

def _bed_rate_for_option(conn, recharge_option_id, bed_id, fallback):
    if recharge_option_id is None:
        return fallback
    row = conn.execute(
        "SELECT price_per_min FROM recharge_option_bed_prices "
        "WHERE recharge_option_id = ? AND bed_id = ?",
        (recharge_option_id, bed_id),
    ).fetchone()
    return row["price_per_min"] if row is not None else fallback


def _card_lots_fifo(conn, card_id):
    return conn.execute(
        "SELECT * FROM card_lots WHERE card_id = ? AND remaining_amount > 0 ORDER BY id",
        (card_id,),
    ).fetchall()


def _card_balance(conn, card_id):
    row = conn.execute(
        "SELECT COALESCE(SUM(remaining_amount), 0) AS balance FROM card_lots WHERE card_id = ?",
        (card_id,),
    ).fetchone()
    return row["balance"]


def _require_active_card(conn, card_id):
    card = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
    if card is None:
        raise PaymentError("Картата не съществува.")
    if card["status"] != "active":
        raise PaymentError("Картата е върната и не може да се използва за плащане.")
    return card


# Entry kinds where a barcode card can be the means of payment.
_CARD_PAYMENT_KINDS = {"session_payment", "product_sale", "service_sale"}


def _paid_with_card_note(conn, card_id):
    """Names the barcode card that paid, for the end of a description. Kept
    in the text because the entry's card_id is cleared if the card is later
    deleted. Same format as migration 0023 gave to older entries."""
    card = conn.execute("SELECT name, card_number FROM cards WHERE id = ?", (card_id,)).fetchone()
    if card is None:
        return ""
    details = ", ".join(part for part in (card["name"], card["card_number"]) if part)
    return f", баркод карта №{card_id}" + (f" ({details})" if details else "")


def record_sale(conn, kind, description, cash_amount=0, card_amount=0, virtual_amount=None,
                  qty=None, bed_id=None, card_id=None, product_id=None, service_id=None,
                  session_id=None, recharge_option_id=None, chip_client_number=None,
                  chip_studio_number=None, lot_id=None, created_by=None):
    if kind in _CARD_PAYMENT_KINDS and card_id is not None and round(card_amount, 2) > 0:
        description += _paid_with_card_note(conn, card_id)
    conn.execute(
        "INSERT INTO sales_log (created_at, kind, description, cash_amount, card_amount, "
        "virtual_amount, qty, bed_id, card_id, product_id, service_id, session_id, "
        "recharge_option_id, chip_client_number, chip_studio_number, lot_id, created_by) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            datetime.now().isoformat(timespec="seconds"), kind, description,
            round(cash_amount, 2), round(card_amount, 2), virtual_amount, qty,
            bed_id, card_id, product_id, service_id, session_id, recharge_option_id,
            chip_client_number, chip_studio_number, lot_id, created_by,
        ),
    )


# --- session payment: money -> minutes FIFO allocation --------------------

def _allocate_card_payment(lots, total_min, requested_amount, flat_price_per_min, option_rates):
    """lots: oldest-first rows with "id", "remaining_amount", "recharge_option_id".
    option_rates: {recharge_option_id: price_per_min} already resolved for the
    bed this session is on.

    Walks lots oldest-first, converting as much of `requested_amount` as each
    lot can supply into minutes of this session covered, at that lot's own
    rate (falling back to flat_price_per_min when the lot's option has no
    override for this bed) - capped so the total never buys more than
    total_min. Pure/no DB access, so it's trivially testable in isolation;
    both the real deduction and the read-only quote call it.

    Returns (allocations=[(lot_id, amount_to_subtract), ...], card_amount,
    cash_amount) where cash_amount covers whatever minutes weren't bought.
    """
    allocations = []
    card_amount = 0.0
    minutes_left = total_min
    budget_left = max(0.0, requested_amount)

    for lot in lots:
        if budget_left <= 0 or minutes_left <= 0:
            break
        rate = option_rates.get(lot["recharge_option_id"], flat_price_per_min)
        if rate <= 0:
            # A free bed/option combination - the lot covers the rest of the
            # session for no money rather than dividing by zero.
            take = 0.0
            minutes_from_lot = minutes_left
        else:
            max_money_for_remaining = minutes_left * rate
            take = round(min(lot["remaining_amount"], budget_left, max_money_for_remaining), 2)
            minutes_from_lot = take / rate

        if take > 0:
            allocations.append((lot["id"], take))
        card_amount += take
        budget_left -= take
        minutes_left -= minutes_from_lot

    cash_amount = round(max(0.0, minutes_left) * flat_price_per_min, 2)
    return allocations, round(card_amount, 2), cash_amount


def _resolve_session_payment(conn, bed_id, total_min, card_id, requested_card_amount):
    bed = conn.execute("SELECT price_per_min FROM beds WHERE id = ?", (bed_id,)).fetchone()
    if bed is None:
        raise ValueError(f"Unknown bed id {bed_id}")
    flat_price = bed["price_per_min"]

    requested_card_amount = max(0.0, float(requested_card_amount or 0))
    if not card_id or requested_card_amount <= 0:
        return [], 0.0, round(total_min * flat_price, 2)

    _require_active_card(conn, card_id)
    lots = _card_lots_fifo(conn, card_id)
    option_ids = {lot["recharge_option_id"] for lot in lots if lot["recharge_option_id"] is not None}
    option_rates = {oid: _bed_rate_for_option(conn, oid, bed_id, flat_price) for oid in option_ids}
    return _allocate_card_payment(lots, total_min, requested_card_amount, flat_price, option_rates)


def quote_session_payment(bed_id, total_min, card_id=None, requested_card_amount=0):
    """Read-only preview of what a session would cost - used for a live
    cash-due readout as staff adjusts the duration/card-amount fields, and
    to show what a selected card would have left (in money, and converted
    to minutes at this bed) once this session's card portion is deducted.
    With requested_card_amount at its default of 0, "after" is simply the
    card's current state. "card_amount_max" is the most the card could be
    charged for this session at its lots' own rates, whatever amount was
    requested - the upper bound for the form's card-amount slider."""
    conn = db.get_connection()
    try:
        allocations, card_amount, cash_amount = _resolve_session_payment(
            conn, bed_id, total_min, card_id, requested_card_amount
        )
        result = {"card_amount": card_amount, "cash_amount": cash_amount}
        if card_id:
            bed = conn.execute("SELECT price_per_min FROM beds WHERE id = ?", (bed_id,)).fetchone()
            flat_price = bed["price_per_min"] if bed is not None else 0
            alloc_map = dict(allocations)
            remaining_balance = 0.0
            remaining_minutes = 0.0
            for lot in _card_lots_fifo(conn, card_id):
                remaining = lot["remaining_amount"] - alloc_map.get(lot["id"], 0.0)
                remaining_balance += remaining
                # A lot with no rate for this bed (flat price unconfigured,
                # falls back to 0) can't be expressed in minutes - simplest
                # to just omit its contribution than claim "infinite".
                rate = _bed_rate_for_option(conn, lot["recharge_option_id"], bed_id, flat_price)
                if rate > 0:
                    remaining_minutes += remaining / rate
            result["card_amount_max"] = _resolve_session_payment(
                conn, bed_id, total_min, card_id, _card_balance(conn, card_id)
            )[1]
            result["card_balance_after"] = round(remaining_balance, 2)
            result["card_minutes_after"] = round(remaining_minutes, 1)
        return result
    finally:
        conn.close()


def consume_card_lots_for_minutes(conn, bed_id, total_min, card_id, requested_card_amount):
    """Resolve AND apply a session's payment. Must be called from inside a
    transaction the caller already opened (see models.start_session_with_payment)
    so the lot deduction and the session INSERT commit or roll back together.
    Returns (card_amount, cash_amount) actually charged."""
    allocations, card_amount, cash_amount = _resolve_session_payment(
        conn, bed_id, total_min, card_id, requested_card_amount
    )
    for lot_id, amount in allocations:
        conn.execute(
            "UPDATE card_lots SET remaining_amount = ROUND(remaining_amount - ?, 2) WHERE id = ?",
            (amount, lot_id),
        )
    return card_amount, cash_amount


def _deduct_card_money_fifo(conn, card_id, amount):
    """Plain 1:1 money deduction across a card's lots, FIFO - used for
    cosmetics sales, which have no bed and therefore no per-bed rate to
    convert through (unlike session payments above)."""
    _require_active_card(conn, card_id)
    budget = max(0.0, float(amount))
    deducted = 0.0
    for lot in _card_lots_fifo(conn, card_id):
        if budget <= 0:
            break
        take = round(min(lot["remaining_amount"], budget), 2)
        if take <= 0:
            continue
        conn.execute(
            "UPDATE card_lots SET remaining_amount = ROUND(remaining_amount - ?, 2) WHERE id = ?",
            (take, lot["id"]),
        )
        budget -= take
        deducted += take
    return round(deducted, 2)


# --- recharge options ------------------------------------------------------

def list_recharge_options(include_inactive=False):
    conn = db.get_connection()
    try:
        query = "SELECT * FROM recharge_options"
        if not include_inactive:
            query += " WHERE active = 1"
        query += " ORDER BY sort_order, id"
        return conn.execute(query).fetchall()
    finally:
        conn.close()


def get_recharge_option(option_id):
    conn = db.get_connection()
    try:
        return conn.execute("SELECT * FROM recharge_options WHERE id = ?", (option_id,)).fetchone()
    finally:
        conn.close()


def create_recharge_option(name, virtual_amount, cash_price):
    name = (name or "").strip()
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            max_sort = conn.execute(
                "SELECT COALESCE(MAX(sort_order), 0) AS m FROM recharge_options"
            ).fetchone()["m"]
            conn.execute(
                "INSERT INTO recharge_options (name, virtual_amount, cash_price, sort_order, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    name, max(0.01, float(virtual_amount)), max(0.0, float(cash_price)),
                    max_sort + 1, datetime.now().isoformat(timespec="seconds"),
                ),
            )
    finally:
        conn.close()


def update_recharge_option(option_id, name, virtual_amount, cash_price):
    name = (name or "").strip()
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute(
                "UPDATE recharge_options SET name = ?, virtual_amount = ?, cash_price = ? WHERE id = ?",
                (name, max(0.01, float(virtual_amount)), max(0.0, float(cash_price)), option_id),
            )
    finally:
        conn.close()


def set_recharge_option_active(option_id, active):
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute(
                "UPDATE recharge_options SET active = ? WHERE id = ?",
                (1 if active else 0, option_id),
            )
    finally:
        conn.close()


def list_recharge_option_bed_prices(option_id):
    conn = db.get_connection()
    try:
        rows = conn.execute(
            "SELECT bed_id, price_per_min FROM recharge_option_bed_prices WHERE recharge_option_id = ?",
            (option_id,),
        ).fetchall()
        return {row["bed_id"]: row["price_per_min"] for row in rows}
    finally:
        conn.close()


def set_recharge_option_bed_prices(option_id, bed_prices):
    """bed_prices: {bed_id: price_per_min_or_None}. A None value clears the
    override for that bed, falling back to the bed's own flat price."""
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            for bed_id, price in bed_prices.items():
                if price is None:
                    conn.execute(
                        "DELETE FROM recharge_option_bed_prices "
                        "WHERE recharge_option_id = ? AND bed_id = ?",
                        (option_id, bed_id),
                    )
                else:
                    conn.execute(
                        "INSERT INTO recharge_option_bed_prices (recharge_option_id, bed_id, price_per_min) "
                        "VALUES (?, ?, ?) "
                        "ON CONFLICT (recharge_option_id, bed_id) "
                        "DO UPDATE SET price_per_min = excluded.price_per_min",
                        (option_id, bed_id, max(0.0, float(price))),
                    )
    finally:
        conn.close()


# --- cards & lots ------------------------------------------------------

def list_cards(status=None, search=None, limit=None):
    """search matches a substring of the card's own id (the account number
    shown everywhere as "№..." - for a card from legacy_import.py, this is
    literally the old program's client number, not a fresh one - see
    legacy_import._import_clients), the card number, phone, or name - with
    a studio's card list easily running into the hundreds or thousands,
    this is how staff find one instead of scrolling (or, for the session
    payment picker, typing-to-search instead of facing one giant dropdown).
    limit caps the result count (newest first) regardless of whether a
    search was given, so even a broad query can't return an unbounded list."""
    conn = db.get_connection()
    try:
        sql = (
            "SELECT c.*, COALESCE(SUM(l.remaining_amount), 0) AS balance "
            "FROM cards c LEFT JOIN card_lots l ON l.card_id = c.id"
        )
        conditions = []
        params = []
        if status is not None:
            conditions.append("c.status = ?")
            params.append(status)
        search = (search or "").strip()
        if search:
            conditions.append(
                "(c.card_number LIKE ? OR c.phone LIKE ? OR c.name LIKE ? "
                "OR CAST(c.id AS TEXT) LIKE ?)"
            )
            like = f"%{search}%"
            params.extend([like, like, like, like])
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " GROUP BY c.id ORDER BY c.id DESC"
        if limit:
            sql += " LIMIT ?"
            params.append(int(limit))
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def get_card(card_id):
    conn = db.get_connection()
    try:
        card = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if card is None:
            return None
        card = dict(card)
        lots = conn.execute(
            "SELECT l.*, ro.name AS recharge_option_name "
            "FROM card_lots l LEFT JOIN recharge_options ro ON ro.id = l.recharge_option_id "
            "WHERE l.card_id = ? ORDER BY l.id",
            (card_id,),
        ).fetchall()
        card["lots"] = lots
        card["balance"] = sum(lot["remaining_amount"] for lot in lots)
        return card
    finally:
        conn.close()


def _minutes_by_bed(conn, lots):
    """What some lots of card money are worth in minutes on every bed: each
    is converted at its own price for that bed (or the bed's flat price), the
    way session payments charge it.

    Returns {"beds": [{"number", "minutes"}], "lots": [{"name", "created_at",
    "remaining_amount", "beds": [{"price", "minutes"}]}]}, beds in display
    order. minutes is None where no price is set, as money can't be turned
    into minutes there; a bed's total then covers only the priced lots."""
    beds = conn.execute("SELECT id, number, price_per_min FROM beds ORDER BY sort_order").fetchall()
    names = {row["id"]: row["name"] for row in conn.execute("SELECT id, name FROM recharge_options")}
    result = []
    for lot in lots:
        cells = []
        for bed in beds:
            price = _bed_rate_for_option(conn, lot["recharge_option_id"], bed["id"], bed["price_per_min"])
            cells.append({"price": price, "minutes": lot["remaining_amount"] / price if price > 0 else None})
        result.append({
            "name": names.get(lot["recharge_option_id"]), "created_at": lot["created_at"],
            "remaining_amount": lot["remaining_amount"], "beds": cells,
        })
    totals = []
    for i, bed in enumerate(beds):
        known = [lot["beds"][i]["minutes"] for lot in result if lot["beds"][i]["minutes"] is not None]
        totals.append({"number": bed["number"], "minutes": sum(known) if known else None})
    return {"beds": totals, "lots": result}


def card_minutes_by_bed(card_id):
    """_minutes_by_bed for a barcode card's recharges that still have money."""
    conn = db.get_connection()
    try:
        return _minutes_by_bed(conn, _card_lots_fifo(conn, card_id))
    finally:
        conn.close()


def chip_minutes_by_bed(client_number, studio_number, balance):
    """_minutes_by_bed for a chip card, see _chip_lots."""
    conn = db.get_connection()
    try:
        return _minutes_by_bed(conn, _chip_lots(conn, client_number, studio_number, balance))
    finally:
        conn.close()


def find_card_by_number(card_number):
    """The card a scanned barcode belongs to. That's its card_number - or, for
    a card with none, its own number (id): the old program's barcode cards
    carry their client number, which legacy_import made the card's id, and
    have no card_number of their own. A card that has one is never found by
    its id, so a replaced (lost) card doesn't keep working."""
    card_number = (card_number or "").strip()
    if not card_number:
        return None
    conn = db.get_connection()
    try:
        card = conn.execute("SELECT * FROM cards WHERE card_number = ?", (card_number,)).fetchone()
        if card is None and card_number.isdigit():
            card = conn.execute(
                "SELECT * FROM cards WHERE id = ? AND COALESCE(card_number, '') = ''",
                (int(card_number),),
            ).fetchone()
        return card
    finally:
        conn.close()


def _check_card_number_unique(conn, card_number, exclude_card_id=None):
    if not card_number:
        return
    query = "SELECT id FROM cards WHERE card_number = ?"
    params = [card_number]
    if exclude_card_id is not None:
        query += " AND id != ?"
        params.append(exclude_card_id)
    existing = conn.execute(query, params).fetchone()
    if existing is not None:
        raise PaymentError(f"Вече има карта с номер \"{card_number}\" (№{existing['id']}).")
    # A card with no barcode of its own is scanned by its number (see
    # find_card_by_number) - a new barcode mustn't point there as well.
    if card_number.isdigit():
        owner = conn.execute(
            "SELECT id FROM cards WHERE id = ? AND COALESCE(card_number, '') = '' AND id != ?",
            (int(card_number), exclude_card_id or -1),
        ).fetchone()
        if owner is not None:
            raise PaymentError(f"Баркодът \"{card_number}\" е номерът на карта №{owner['id']}, която се сканира с него.")


def _refill(conn, recharge_option_id, credit_amount=None):
    """The card type to refill with, and how much: (option, credit, cash,
    note). By default its full credit at its full price; a smaller credit
    costs the same share of the price (10 of 30 € credit for a third of
    25 €) and keeps the card type, so its per-bed prices still apply."""
    option = conn.execute(
        "SELECT * FROM recharge_options WHERE id = ? AND active = 1", (recharge_option_id,)
    ).fetchone()
    if option is None:
        raise PaymentError("Избраният тип карта не съществува или е неактивен.")
    full = option["virtual_amount"]
    credit = full if credit_amount is None else round(float(credit_amount), 2)
    if not 0 < credit <= full:
        raise PaymentError(f"Кредитът трябва да е между 0.01 и {full:.2f} € за този тип карта.")
    if credit == full:
        return option, full, option["cash_price"], ""
    cash = round(credit * option["cash_price"] / full, 2)
    return option, credit, cash, f" - частично, {credit:.2f} € от {full:.2f} €"


def _add_card_lot(conn, card_id, recharge_option_id, username=None, credit_amount=None):
    option, credit, cash, note = _refill(conn, recharge_option_id, credit_amount)
    now = datetime.now().isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO card_lots (card_id, recharge_option_id, virtual_amount, remaining_amount, "
        "cash_price, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (card_id, recharge_option_id, credit, credit, cash, now),
    )
    record_sale(
        conn, "card_recharge", f"Презареждане на карта №{card_id}: {option['name']}{note}",
        cash_amount=cash, virtual_amount=credit,
        card_id=card_id, recharge_option_id=recharge_option_id, lot_id=cur.lastrowid,
        created_by=username,
    )


def issue_card(card_number, deposit_amount, first_recharge_option_id=None, name="", phone=""):
    """A new signup always has a real physical barcode card in hand (same
    rule as chip cards - issue_chip_card can't run without one actually
    in the reader) - this is the normal front-desk flow, not the one-time
    legacy_import.py path, which deliberately creates historical card
    rows that may have no card_number at all when the old program's own
    export never recorded one (update_card_details still fills that in
    later, once such a client gets a real card)."""
    card_number = (card_number or "").strip() or None
    if not card_number:
        raise PaymentError("Сканирайте или въведете номера на физическата карта.")
    deposit_amount = max(0.0, float(deposit_amount or 0))
    name = (name or "").strip()
    phone = (phone or "").strip()
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            _check_card_number_unique(conn, card_number)
            now = datetime.now().isoformat(timespec="seconds")
            cur = conn.execute(
                "INSERT INTO cards (card_number, deposit_amount, status, created_at, name, phone) "
                "VALUES (?, ?, 'active', ?, ?, ?)",
                (card_number, deposit_amount, now, name, phone),
            )
            card_id = cur.lastrowid
            if deposit_amount > 0:
                record_sale(
                    conn, "card_deposit_charge", f"Депозит за карта №{card_id}",
                    cash_amount=deposit_amount, card_id=card_id,
                )
            if first_recharge_option_id:
                _add_card_lot(conn, card_id, first_recharge_option_id)
        return card_id
    finally:
        conn.close()


def update_card_details(card_id, card_number, name, phone, note="", email="", birthdate=""):
    """Edit a card's contact details. The barcode can only be filled in here
    while the card doesn't have one yet - a normal new signup already has
    one from issue_card itself, so in practice this only matters for a
    card from legacy_import.py, which can predate ever having a real
    barcode on file. Changing an existing barcode means a new physical
    card, which goes through replace_card so the new deposit is charged
    and logged."""
    card_number = (card_number or "").strip() or None
    name = (name or "").strip()
    phone = (phone or "").strip()
    note = (note or "").strip()
    email = (email or "").strip()
    birthdate = (birthdate or "").strip()
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            card = conn.execute("SELECT card_number FROM cards WHERE id = ?", (card_id,)).fetchone()
            if card is None:
                raise PaymentError("Картата не съществува.")
            if card["card_number"]:
                card_number = card["card_number"]
            _check_card_number_unique(conn, card_number, exclude_card_id=card_id)
            conn.execute(
                "UPDATE cards SET card_number = ?, name = ?, phone = ?, note = ?, email = ?, "
                "birthdate = ? WHERE id = ?",
                (card_number, name, phone, note, email, birthdate, card_id),
            )
    finally:
        conn.close()


def replace_card(card_id, new_card_number, deposit_amount):
    """Move a customer onto a new physical barcode card, keeping their
    balance and history - for when the old card is lost. The customer pays
    a new deposit in cash; the old card's deposit stays with the studio as
    compensation for the lost card, so the card still holds just one
    refundable deposit (the new one) for return/delete. Both the barcode
    change and the deposit go in the protocol."""
    new_card_number = (new_card_number or "").strip()
    deposit_amount = max(0.0, round(float(deposit_amount or 0), 2))
    if not new_card_number:
        raise PaymentError("Въведете или сканирайте баркода на новата карта.")
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            card = _require_active_card(conn, card_id)
            old_number = card["card_number"]
            if new_card_number == old_number:
                raise PaymentError("Новият баркод е същият като досегашния.")
            _check_card_number_unique(conn, new_card_number, exclude_card_id=card_id)
            conn.execute(
                "UPDATE cards SET card_number = ?, deposit_amount = ? WHERE id = ?",
                (new_card_number, deposit_amount, card_id),
            )
            who = f" ({card['name']})" if card["name"] else ""
            # Deposit first, so the replacement itself tops the newest-first protocol.
            if deposit_amount > 0:
                record_sale(
                    conn, "card_deposit_charge", f"Депозит за нова карта №{card_id}{who} (замяна)",
                    cash_amount=deposit_amount, card_id=card_id,
                )
            record_sale(
                conn, "card_replaced",
                f"Замяна на карта №{card_id}{who}: баркод {old_number or '—'} → {new_card_number}",
                card_id=card_id,
            )
    finally:
        conn.close()


def recharge_card(card_id, recharge_option_id, username=None, credit_amount=None):
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            _require_active_card(conn, card_id)
            _add_card_lot(conn, card_id, recharge_option_id, username=username, credit_amount=credit_amount)
    finally:
        conn.close()


def return_card(card_id, force_forfeit_balance=False):
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            card = _require_active_card(conn, card_id)
            balance = _card_balance(conn, card_id)
            if balance > 0 and not force_forfeit_balance:
                raise PaymentError(
                    f"Картата има оставащ баланс {balance:.2f} €. Изразходвайте го или "
                    "отбележете анулиране на баланса, за да продължите с връщането."
                )
            now = datetime.now().isoformat(timespec="seconds")
            conn.execute(
                "UPDATE cards SET status = 'returned', returned_at = ? WHERE id = ?",
                (now, card_id),
            )
            if card["deposit_amount"] > 0:
                record_sale(
                    conn, "card_deposit_refund", f"Връщане на депозит за карта №{card_id}",
                    cash_amount=-card["deposit_amount"], card_id=card_id,
                )
            if balance > 0:
                conn.execute(
                    "UPDATE card_lots SET remaining_amount = 0 "
                    "WHERE card_id = ? AND remaining_amount > 0",
                    (card_id,),
                )
                record_sale(
                    conn, "card_balance_forfeit", f"Анулиран баланс при връщане на карта №{card_id}",
                    card_amount=-balance, card_id=card_id,
                )
    finally:
        conn.close()


def delete_card(card_id):
    """Remove a card from the system entirely, recording it in the protocol.
    Any balance left on it simply goes with it - in practice it's a few
    cents, so (by the studio's choice) it gets no forfeit entry of its own;
    the operator already confirmed the amount in the delete dialog. An
    active card's deposit is refunded in cash and logged, same as
    return_card; a returned card's deposit was already refunded then. Its
    lots go with it (ON DELETE CASCADE); sales_log and sessions rows stay
    for the protocol and statistics, just no longer linked to a card
    (ON DELETE SET NULL) - hence the descriptions name the card.

    Returns the deposit amount refunded (0 if none)."""
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            card = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
            if card is None:
                raise PaymentError("Картата не съществува.")
            who = f" ({card['name']})" if card["name"] else ""
            refund = card["deposit_amount"] if card["status"] == "active" else 0.0
            if refund > 0:
                record_sale(
                    conn, "card_deposit_refund", f"Връщане на депозит за карта №{card_id}{who}",
                    cash_amount=-refund, card_id=card_id,
                )
            record_sale(conn, "card_deleted", f"Изтрита карта №{card_id}{who}", card_id=card_id)
            conn.execute("DELETE FROM cards WHERE id = ?", (card_id,))
        return refund
    finally:
        conn.close()


# --- chip cards (SLE4442 hardware) -----------------------------------
#
# A chain of studios can share one card stock: every studio uses the same
# PSC, but each has its own studio number stamped onto a card at issue
# time (models.get_chip_studio_identity/set_chip_studio_identity). When a
# card presented here carries a different studio number than this
# location's own, that's noted in the sales log - see _studio_note.

def _studio_note(card_studio_number, this_studio_number):
    if card_studio_number is None or card_studio_number == this_studio_number:
        return ""
    return f" (карта от студио №{card_studio_number})"


# A freshly erased SLE4442's memory reads back as all-1 bits, i.e. 0xFF -
# the chip's own "nothing written here yet" state, regardless of who
# manufactured the card.
_BLANK_STUDIO_NUMBER = 0xFF


def _require_known_studio(card, allowed_studio_numbers, allow_blank=False):
    """Refuse to attempt a write against a card whose studio number isn't
    one this location recognizes (models.get_chip_known_studio_numbers).
    This is *not* the real security check - the shared PSC is what
    actually proves a card belongs to the chain, and that's enforced by
    the VERIFY call itself (chipcard._Session.verify_psc) regardless of
    this. What this adds is a free, read-only pre-filter: studio_number
    costs nothing to check, while a wrong PSC can only be discovered by
    attempting a VERIFY, which spends one of the card's 3 tries if it's
    wrong - so an obviously unrelated card (a competitor's, or any other
    system built on the same chip) gets turned away before that attempt
    ever happens, rather than after burning one of its tries.
    allow_blank additionally accepts a virgin/erased card, for issuing a
    brand new one."""
    studio_number = card["studio_number"]
    if studio_number in allowed_studio_numbers:
        return
    if allow_blank and studio_number == _BLANK_STUDIO_NUMBER:
        return
    raise PaymentError(
        f"Тази карта е от непознато студио (№{studio_number}) - може да не е част от "
        "веригата, или изобщо да не е наша карта. Ако наистина е от друг клон, добавете "
        "номера му в настройките на студиото, преди да продължите."
    )


def list_chip_cards(search=None, limit=None):
    """search matches a substring of the client number, card number,
    phone, or name - same reasoning as list_cards. There is no balance
    column here: a chip card's money lives on the physical card, read
    fresh from the reader, never cached in this database."""
    conn = db.get_connection()
    try:
        sql = "SELECT * FROM chip_cards"
        conditions = []
        params = []
        search = (search or "").strip()
        if search:
            conditions.append(
                "(CAST(client_number AS TEXT) LIKE ? OR CAST(card_number AS TEXT) LIKE ? "
                "OR phone LIKE ? OR name LIKE ?)"
            )
            like = f"%{search}%"
            params.extend([like, like, like, like])
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY id DESC"
        if limit:
            sql += " LIMIT ?"
            params.append(int(limit))
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def find_chip_card_by_client_number(client_number):
    if client_number is None:
        return None
    conn = db.get_connection()
    try:
        return conn.execute(
            "SELECT * FROM chip_cards WHERE client_number = ?", (client_number,)
        ).fetchone()
    finally:
        conn.close()


def update_chip_card_details(client_number, name="", phone="", note="", email="", birthdate=""):
    """Edits the registry-only contact fields for an already-issued chip
    card - unlike update_card_details, there's no barcode/number to
    change here (a chip card's client_number never changes; a lost card
    is handled by clear_chip_card + issue_chip_card instead), and nothing
    is written to the physical chip - this is purely the local lookup
    record (name/phone/note/email/birthdate), same as what issue_chip_card
    already stores alongside the card itself."""
    name = (name or "").strip()
    phone = (phone or "").strip()
    note = (note or "").strip()
    email = (email or "").strip()
    birthdate = (birthdate or "").strip()
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            row = conn.execute(
                "SELECT id FROM chip_cards WHERE client_number = ?", (client_number,)
            ).fetchone()
            if row is None:
                raise PaymentError(f"Няма регистрирана чип карта с клиент №{client_number}.")
            conn.execute(
                "UPDATE chip_cards SET name = ?, phone = ?, note = ?, email = ?, birthdate = ? "
                "WHERE client_number = ?",
                (name, phone, note, email, birthdate, client_number),
            )
    finally:
        conn.close()


def _card_psc_bytes(card):
    """The PSC needed to unlock a write isn't a fixed default - the old
    program keeps a copy of whatever it actually set alongside the rest
    of a card's data (see chipcard.PSC_COPY_ADDR), precisely so later
    writes always send the right code instead of guessing. Using the
    wrong one doesn't just fail - each wrong attempt burns one of the
    chip's 3 tries before it locks permanently, so this is read from the
    card itself on every write rather than assumed."""
    return bytes.fromhex(card["psc"])


def issue_chip_card(name, phone, deposit_amount, recharge_option_id=None, reader_name=None,
                     studio_name="Solar Studio", studio_number=0, *, allowed_studio_numbers,
                     chain_psc=None):
    """Write client identity (and an optional first recharge) onto a
    card that isn't registered yet, stamped with this studio's own
    identity (studio_name/studio_number - see models.get_chip_studio_identity).
    If `chain_psc` differs from whatever security code is already on the
    card (typically the universal default FFFFFF, for a truly blank
    card), it's changed to `chain_psc` as part of the same write - this
    is how a card actually ends up protected by this chain's real secret
    instead of staying at the public default forever (see
    models.get_chip_psc/set_chip_psc).

    The database record is committed *before* the chip write: a card
    that exists in our records but failed to actually write is just a
    retry; real money landing on a card with no record anywhere that it
    was ever issued is much worse to untangle."""
    name = (name or "").strip()
    phone = (phone or "").strip()
    deposit_amount = max(0.0, float(deposit_amount or 0))

    card = chipcard.read_card(reader_name)
    if card["client_number"] is not None:
        raise PaymentError(
            f"Тази карта вече е издадена (клиент №{card['client_number']}). "
            "Използвайте презареждане вместо издаване."
        )
    _require_known_studio(card, allowed_studio_numbers, allow_blank=True)

    conn = db.get_connection()
    try:
        option = None
        if recharge_option_id:
            option = conn.execute(
                "SELECT * FROM recharge_options WHERE id = ? AND active = 1", (recharge_option_id,)
            ).fetchone()
            if option is None:
                raise PaymentError("Избраният тип карта не съществува или е неактивен.")
        balance = option["virtual_amount"] if option else 0.0

        with db.transaction(conn):
            row = conn.execute(
                "SELECT COALESCE(MAX(client_number), 0) + 1 AS n FROM chip_cards"
            ).fetchone()
            client_number = row["n"]

            now = datetime.now().isoformat(timespec="seconds")
            conn.execute(
                "INSERT INTO chip_cards (client_number, card_number, name, phone, "
                "deposit_amount, status, created_at) VALUES (?, ?, ?, ?, ?, 'active', ?)",
                (client_number, client_number, name, phone, deposit_amount, now),
            )
            if deposit_amount > 0:
                record_sale(
                    conn, "card_deposit_charge", f"Депозит за чип карта №{client_number}",
                    cash_amount=deposit_amount,
                    chip_client_number=client_number, chip_studio_number=studio_number,
                )
            if option:
                record_sale(
                    conn, "card_recharge",
                    f"Презареждане на чип карта №{client_number}: {option['name']}",
                    cash_amount=option["cash_price"], virtual_amount=option["virtual_amount"],
                    recharge_option_id=option["id"],
                    chip_client_number=client_number, chip_studio_number=studio_number,
                )
    finally:
        conn.close()

    current_psc = _card_psc_bytes(card)
    psc_to_set = chain_psc if (chain_psc is not None and chain_psc != current_psc) else None

    try:
        chipcard.write_card(
            reader_name, psc=current_psc, new_psc=psc_to_set,
            studio_name=studio_name, studio_number=studio_number,
            client_name=name, balance=balance,
            client_number=client_number, card_number=client_number,
        )
    except chipcard.ChipCardError as exc:
        raise PaymentError(
            f"Картата е регистрирана в системата (клиент №{client_number}), но записът на "
            f"чипа се провали: {exc}. Не вадете картата и опитайте презареждане, за да "
            "довършите записа."
        ) from exc

    return client_number


def recharge_chip_card(recharge_option_id, reader_name=None, this_studio_number=0, *,
                        allowed_studio_numbers, username=None, credit_amount=None):
    """Add a recharge option's virtual amount (or, see _refill, a part of it)
    to whatever's currently on
    the inserted card. The card's own balance is the source of truth -
    read fresh, added to, written back - so this is correct even if the
    card was last used (and its balance changed) by the old program, or
    by a different studio in the same chain (see _studio_note)."""
    card = chipcard.read_card(reader_name)
    if card["client_number"] is None:
        raise PaymentError('Картата не е издадена. Използвайте "Издай нова карта".')
    if card["balance"] is None:
        raise PaymentError("Балансът на картата не може да бъде прочетен (повредени данни).")
    _require_known_studio(card, allowed_studio_numbers)

    conn = db.get_connection()
    try:
        option, credit, cash, note = _refill(conn, recharge_option_id, credit_amount)
        new_balance = round(card["balance"] + credit, 2)

        chip_card = conn.execute(
            "SELECT * FROM chip_cards WHERE client_number = ?", (card["client_number"],)
        ).fetchone()
        label = f"№{card['client_number']}"
        if chip_card and chip_card["name"]:
            label += f" ({chip_card['name']})"
        label += _studio_note(card["studio_number"], this_studio_number)

        with db.transaction(conn):
            record_sale(
                conn, "card_recharge", f"Презареждане на чип карта {label}: {option['name']}{note}",
                cash_amount=cash, virtual_amount=credit,
                recharge_option_id=option["id"],
                chip_client_number=card["client_number"], chip_studio_number=card["studio_number"],
                created_by=username,
            )
    finally:
        conn.close()

    try:
        chipcard.write_card(reader_name, psc=_card_psc_bytes(card), balance=new_balance)
    except chipcard.ChipCardError as exc:
        raise PaymentError(
            f"Презареждането е записано в дневника, но записът на чипа се провали: {exc}. "
            "Не вадете картата и опитайте отново, за да довършите записа."
        ) from exc

    return new_balance


def clear_chip_card(reader_name=None, *, allowed_studio_numbers):
    """Wipe a card's client data and reset its security code back to the
    universal default (FFFFFF) - mirrors the old program's ClearCard(),
    for retiring a card (client leaving, card damaged and being
    reissued, a mistaken issue, ...) without destroying the physical
    card; a cleared card can be handed straight back through "Издай нова
    карта". Needs the card's own current PSC to unlock, read fresh like
    every other write here - if that PSC is wrong, there is nothing this
    app can do about it; SLE4442 has no master override.

    allow_blank=True on the studio check: clearing an already-blank card
    is harmless and occasionally useful (e.g. to also blank its studio
    number/name after a failed partial write).

    Wipes the card's ENTIRE 256-byte memory to 0xFF (chipcard.blank_card),
    not just the fields this app knows about - a true factory reset,
    regardless of what any program ever wrote there."""
    card = chipcard.read_card(reader_name)
    _require_known_studio(card, allowed_studio_numbers, allow_blank=True)
    client_number = card["client_number"]

    try:
        chipcard.blank_card(reader_name, psc=_card_psc_bytes(card), new_psc=chipcard.DEFAULT_PSC)
    except chipcard.ChipCardError as exc:
        raise PaymentError(f"Неуспешно нулиране на картата: {exc}") from exc

    if client_number is not None:
        conn = db.get_connection()
        try:
            with db.transaction(conn):
                conn.execute(
                    "UPDATE chip_cards SET status = 'returned', returned_at = ? "
                    "WHERE client_number = ? AND status = 'active'",
                    (datetime.now().isoformat(timespec="seconds"), client_number),
                )
                record_sale(
                    conn, "chip_card_cleared", f"Нулирана чип карта №{client_number}",
                    chip_client_number=client_number, chip_studio_number=card["studio_number"],
                )
        finally:
            conn.close()

    return client_number


def _chip_lots(conn, client_number, studio_number, balance):
    """Split a chip card's balance into lots like a barcode card's, so it can
    be charged at the prices of the recharges it came from. The card itself
    holds only the total, but as the oldest money is always spent first,
    what's left is the newest: the balance is matched to the recharges in this
    studio's protocol, latest first. Whatever they don't explain (recharged
    in another studio or in the old program) is treated as the oldest money,
    with no recharge option, i.e. at the bed's flat price.

    A recharge made in another studio isn't known here, so after one the
    split can only be approximate."""
    left = round(balance or 0.0, 2)
    lots = []
    recharges = conn.execute(
        "SELECT id, created_at, virtual_amount, recharge_option_id FROM sales_log "
        "WHERE kind = 'card_recharge' AND virtual_amount > 0 "
        "AND chip_client_number = ? AND chip_studio_number = ? "
        "AND id > (SELECT COALESCE(MAX(id), 0) FROM sales_log WHERE kind = 'chip_card_cleared' "
        "          AND chip_client_number = ? AND chip_studio_number = ?) "
        "ORDER BY id DESC",
        (client_number, studio_number, client_number, studio_number),
    )
    for row in recharges:
        if left <= 0:
            break
        amount = min(left, row["virtual_amount"])
        lots.append({
            "id": row["id"], "remaining_amount": amount,
            "recharge_option_id": row["recharge_option_id"], "created_at": row["created_at"],
        })
        left = round(left - amount, 2)
    if left > 0:
        lots.append({"id": None, "remaining_amount": left, "recharge_option_id": None, "created_at": None})
    lots.reverse()
    return lots


def _resolve_chip_payment(conn, bed_id, total_min, client_number, studio_number, balance, requested_amount):
    """Same allocation as a barcode card's (_allocate_card_payment): chip
    money at its own prices, the rest of the minutes in cash at the bed's
    flat price. Returns (chip_amount, cash_amount, flat_price)."""
    bed = conn.execute("SELECT price_per_min FROM beds WHERE id = ?", (bed_id,)).fetchone()
    if bed is None:
        raise ValueError(f"Unknown bed id {bed_id}")
    flat_price = bed["price_per_min"]
    requested_amount = max(0.0, float(requested_amount or 0))
    if requested_amount <= 0:
        return 0.0, round(total_min * flat_price, 2), flat_price
    lots = _chip_lots(conn, client_number, studio_number, balance)
    rates = {
        lot["recharge_option_id"]: _bed_rate_for_option(conn, lot["recharge_option_id"], bed_id, flat_price)
        for lot in lots
    }
    _allocations, chip_amount, cash_amount = _allocate_card_payment(
        lots, total_min, requested_amount, flat_price, rates
    )
    return chip_amount, cash_amount, flat_price


def quote_chip_session(bed_id, total_min, requested_chip_amount, client_number, studio_number, balance):
    """Read-only preview, same response shape as quote_session_payment but
    for a chip card, given what was read from it when it was inserted - the
    card isn't read again for every change of the form, only when charged."""
    conn = db.get_connection()
    try:
        card = (client_number, studio_number, balance)
        chip_amount, cash_amount, flat_price = _resolve_chip_payment(
            conn, bed_id, total_min, *card, requested_chip_amount
        )
        balance_after = round(balance - chip_amount, 2)
        minutes_after = 0.0
        for lot in _chip_lots(conn, client_number, studio_number, balance_after):
            rate = _bed_rate_for_option(conn, lot["recharge_option_id"], bed_id, flat_price)
            if rate > 0:
                minutes_after += lot["remaining_amount"] / rate
        return {
            "card_amount": chip_amount,
            "cash_amount": cash_amount,
            "card_amount_max": _resolve_chip_payment(conn, bed_id, total_min, *card, balance)[0],
            "card_balance_after": balance_after,
            "card_minutes_after": round(minutes_after, 1),
        }
    finally:
        conn.close()


def _plan_chip_charge(bed_id, total_min, requested_chip_amount, reader_name,
                      this_studio_number, allowed_studio_numbers):
    """Read the chip card and work out how much of `requested_chip_amount`
    it can cover (see _resolve_chip_payment).
    Returns (card, breakdown); nothing is written."""
    card = chipcard.read_card(reader_name)
    if card["client_number"] is None:
        raise PaymentError("Картата не е издадена.")
    if card["balance"] is None:
        raise PaymentError("Балансът на картата не може да бъде прочетен (повредени данни).")
    _require_known_studio(card, allowed_studio_numbers)

    conn = db.get_connection()
    try:
        chip_amount, cash_amount, flat_price = _resolve_chip_payment(
            conn, bed_id, total_min, card["client_number"], card["studio_number"],
            card["balance"], requested_chip_amount,
        )
    finally:
        conn.close()
    return card, {
        "chip_amount": chip_amount,
        "cash_amount": cash_amount,
        "all_cash_amount": round(total_min * flat_price, 2),  # due if the card can't be charged after all
        "client_number": card["client_number"],
        "client_name": card["client_name"],
        "new_balance": round(card["balance"] - chip_amount, 2),
        "studio_number": card["studio_number"],
        "studio_note": _studio_note(card["studio_number"], this_studio_number),
    }


def check_chip_card_for_session(bed_id, total_min, requested_chip_amount, reader_name=None,
                                 this_studio_number=0, *, allowed_studio_numbers):
    """What charge_chip_card_for_session would charge, without writing -
    run before the bed is started, so a missing, unissued or foreign card
    is refused while nothing has happened yet."""
    return _plan_chip_charge(
        bed_id, total_min, requested_chip_amount, reader_name,
        this_studio_number, allowed_studio_numbers,
    )[1]


def charge_chip_card_for_session(bed_id, total_min, requested_chip_amount, reader_name=None,
                                  this_studio_number=0, *, allowed_studio_numbers, expected):
    """Write the reduced balance back to the card and return the breakdown
    for the caller to log the session with. `expected` is what
    check_chip_card_for_session returned: if the card was swapped or its
    balance changed since, nothing is charged.

    The chip write happens here, before any database write - the
    opposite order from issuing/recharging (which add value): deducting
    money risks giving the session away for free if the chip write
    happened *after* a database step that then failed."""
    card, plan = _plan_chip_charge(
        bed_id, total_min, requested_chip_amount, reader_name,
        this_studio_number, allowed_studio_numbers,
    )
    if plan != expected:
        raise PaymentError("Чип картата в четеца беше сменена.")

    if plan["chip_amount"] > 0:
        try:
            chipcard.write_card(reader_name, psc=_card_psc_bytes(card), balance=plan["new_balance"])
        except chipcard.ChipCardError:
            # The new balance may have reached the card even though the write
            # was reported as failed - only the card itself can tell.
            try:
                after = chipcard.read_card(reader_name)
            except chipcard.ChipCardError:
                after = {}
            if (after.get("client_number"), after.get("balance")) != (plan["client_number"], plan["new_balance"]):
                raise

    return plan


# --- refunds for a session stopped early -----------------------------------

CHIP_REFUND_ATTEMPTS = 3
_ADDED_MINUTES_RE = re.compile(r"^Добавени (\d+) мин")


def _session_payments(conn, session):
    """The session's payments, newest first, each with the tanning minutes
    it bought: [{row, minutes}]. A start entry doesn't say how many minutes
    it was for, but each "add minutes" entry does, so the start's are what
    remains of the session's total."""
    rows = conn.execute(
        "SELECT * FROM sales_log WHERE session_id = ? AND kind = 'session_payment' "
        "AND voided_at IS NULL AND (cash_amount > 0 OR card_amount > 0) ORDER BY id DESC",
        (session["id"],),
    ).fetchall()
    added = []
    for row in rows:
        match = _ADDED_MINUTES_RE.match(row["description"])
        added.append(int(match.group(1)) if match else None)
    if added.count(None) > 1:  # can't tell them apart: treat as one payment
        return [{"rows": rows, "minutes": session["total_min"]}] if rows else []
    start_min = session["total_min"] - sum(a for a in added if a is not None)
    return [{"rows": [row], "minutes": a if a is not None else start_min} for row, a in zip(rows, added)]


def plan_session_refund(conn, session, unused_min, flat_price):
    """How much of a session's payments goes back for unused_min unused
    tanning minutes. The latest minutes are given back first, and within one
    payment its cash minutes first: a payment's card covers its first
    minutes and cash the rest (see _allocate_card_payment). Each part goes
    back at the value it was paid with. Returns {"cash", "card": {card_id:
    amount}, "chip": {(client_number, studio_number): amount}}."""
    plan = {"cash": 0.0, "card": {}, "chip": {}}
    left = unused_min
    for payment in _session_payments(conn, session):
        if left <= 0:
            break
        minutes = max(0, payment["minutes"])
        cash = sum(r["cash_amount"] for r in payment["rows"])
        card = sum(r["card_amount"] for r in payment["rows"])
        cash_min = min(minutes, round(cash / flat_price)) if flat_price > 0 and cash > 0 else 0
        card_min = minutes - cash_min
        take = min(left, cash_min)
        if take:
            plan["cash"] += cash * take / cash_min
            left -= take
        take = min(left, card_min)
        if take and card > 0:
            row = payment["rows"][0]
            amount = card * take / card_min
            if row["chip_client_number"] is not None:
                key = (row["chip_client_number"], row["chip_studio_number"])
                plan["chip"][key] = plan["chip"].get(key, 0.0) + amount
            elif row["card_id"] is not None:
                plan["card"][row["card_id"]] = plan["card"].get(row["card_id"], 0.0) + amount
            left -= take
    plan["cash"] = round(plan["cash"], 2)
    plan["card"] = {k: round(v, 2) for k, v in plan["card"].items() if round(v, 2) > 0}
    plan["chip"] = {k: round(v, 2) for k, v in plan["chip"].items() if round(v, 2) > 0}
    return plan


def restore_card_money(conn, card_id, amount):
    """Put money taken from a barcode card back where it came from: the
    lots most recently drawn on, newest first (FIFO drew them oldest first),
    so it keeps its card type and per-bed prices."""
    left = round(amount, 2)
    for lot in conn.execute(
        "SELECT * FROM card_lots WHERE card_id = ? AND remaining_amount < virtual_amount ORDER BY id DESC",
        (card_id,),
    ).fetchall():
        if left <= 0:
            break
        add = round(min(left, lot["virtual_amount"] - lot["remaining_amount"]), 2)
        conn.execute(
            "UPDATE card_lots SET remaining_amount = ROUND(remaining_amount + ?, 2) WHERE id = ?",
            (add, lot["id"]),
        )
        left = round(left - add, 2)
    if left > 0:  # nothing drawn on any more (e.g. emptied lots got merged) - a lot of its own
        conn.execute(
            "INSERT INTO card_lots (card_id, recharge_option_id, virtual_amount, remaining_amount, "
            "cash_price, created_at) VALUES (?, NULL, ?, ?, 0, ?)",
            (card_id, left, left, datetime.now().isoformat(timespec="seconds")),
        )


def _chip_refund_row(conn, refund_id):
    row = conn.execute("SELECT * FROM chip_refunds WHERE id = ?", (refund_id,)).fetchone()
    if row is None:
        raise PaymentError("Няма такова връщане по чип карта.")
    return row


def chip_refund_info(row):
    label = f"№{row['client_number']}" + (f" - {row['client_name']}" if row["client_name"] else "")
    return {
        "id": row["id"], "amount": row["amount"], "label": label, "status": row["status"],
        "attempts": row["attempts"], "max_attempts": CHIP_REFUND_ATTEMPTS,
    }


def attempt_chip_refund(refund_id, reader_name=None, username=None):
    """One try at writing a pending refund back onto its chip card. Returns
    chip_refund_info plus "error" (why this try failed). After the last
    failed try the money is paid out in cash instead (status "cash")."""
    conn = db.get_connection()
    try:
        row = _chip_refund_row(conn, refund_id)
        if row["status"] != "pending":
            return {**chip_refund_info(row), "error": None}
        error = None
        try:
            card = chipcard.read_card(reader_name)
            if (card["client_number"], card["studio_number"]) != (row["client_number"], row["studio_number"]):
                error = "В четеца има друга карта."
            elif card["balance"] is None:
                error = "Балансът на картата не може да бъде прочетен."
            else:
                chipcard.write_card(reader_name, psc=_card_psc_bytes(card),
                                    balance=round(card["balance"] + row["amount"], 2))
        except chipcard.ChipCardError as exc:
            error = str(exc)
        now = datetime.now().isoformat(timespec="seconds")
        with db.transaction(conn):
            attempts = row["attempts"] + 1
            what = f"Връщане за солариум №{row['bed_id']}: неизползвани {row['unused_min']} мин"
            if error is None:
                conn.execute("UPDATE chip_refunds SET attempts = ?, status = 'done', done_at = ? WHERE id = ?",
                             (attempts, now, refund_id))
                record_sale(conn, "session_payment", f"{what}, чип карта №{row['client_number']}",
                            card_amount=-row["amount"], bed_id=row["bed_id"], session_id=row["session_id"],
                            chip_client_number=row["client_number"], chip_studio_number=row["studio_number"],
                            created_by=username)
            elif attempts >= CHIP_REFUND_ATTEMPTS:
                conn.execute("UPDATE chip_refunds SET attempts = ?, status = 'cash', done_at = ? WHERE id = ?",
                             (attempts, now, refund_id))
                record_sale(conn, "session_payment",
                            f"{what}, в брой вместо на чип карта №{row['client_number']}",
                            cash_amount=-row["amount"], bed_id=row["bed_id"], session_id=row["session_id"],
                            chip_client_number=row["client_number"], chip_studio_number=row["studio_number"],
                            created_by=username)
            else:
                conn.execute("UPDATE chip_refunds SET attempts = ? WHERE id = ?", (attempts, refund_id))
        return {**chip_refund_info(_chip_refund_row(conn, refund_id)), "error": error}
    finally:
        conn.close()


def session_refund_summary(session_id=None):
    """What was given back for a stopped session (cash, barcode cards) and
    its chip card refunds still waiting - or, with no session_id, every chip
    card refund still waiting."""
    conn = db.get_connection()
    try:
        result = {"cash": 0.0, "cards": [], "chips": []}
        if session_id is not None:
            rows = conn.execute(
                "SELECT * FROM sales_log WHERE session_id = ? AND kind = 'session_payment' "
                "AND (cash_amount < 0 OR card_amount < 0) AND chip_client_number IS NULL",
                (session_id,),
            ).fetchall()
            result["cash"] = round(-sum(r["cash_amount"] for r in rows), 2)
            for r in rows:
                if r["card_id"] is not None and r["card_amount"] < 0:
                    card = conn.execute("SELECT name, card_number FROM cards WHERE id = ?", (r["card_id"],)).fetchone()
                    label = (card["card_number"] or f"№{r['card_id']}") + (f" - {card['name']}" if card and card["name"] else "")
                    result["cards"].append({"amount": round(-r["card_amount"], 2), "label": label})
            chips = conn.execute(
                "SELECT * FROM chip_refunds WHERE session_id = ? AND status = 'pending'", (session_id,)
            ).fetchall()
        else:
            chips = conn.execute("SELECT * FROM chip_refunds WHERE status = 'pending' ORDER BY id").fetchall()
        result["chips"] = [chip_refund_info(r) for r in chips]
        return result
    finally:
        conn.close()

# --- cosmetics / products ------------------------------------------------

def list_products(include_inactive=False):
    conn = db.get_connection()
    try:
        query = "SELECT * FROM products"
        if not include_inactive:
            query += " WHERE active = 1"
        query += " ORDER BY name"
        return conn.execute(query).fetchall()
    finally:
        conn.close()


def get_product(product_id):
    conn = db.get_connection()
    try:
        return conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    finally:
        conn.close()


def _check_barcode_unique(conn, barcode, exclude_product_id=None):
    if not barcode:
        return
    query = "SELECT id, name FROM products WHERE barcode = ?"
    params = [barcode]
    if exclude_product_id is not None:
        query += " AND id != ?"
        params.append(exclude_product_id)
    existing = conn.execute(query, params).fetchone()
    if existing is not None:
        raise PaymentError(f"Баркод \"{barcode}\" вече е зададен на продукт „{existing['name']}“.")


def create_product(name, sale_price, initial_stock=0, barcode=""):
    name = (name or "").strip()
    barcode = (barcode or "").strip() or None
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            _check_barcode_unique(conn, barcode)
            conn.execute(
                "INSERT INTO products (name, sale_price, stock_qty, barcode, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    name, max(0.0, float(sale_price)), max(0, int(initial_stock)), barcode,
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
    finally:
        conn.close()


def update_product(product_id, name, sale_price, barcode=""):
    name = (name or "").strip()
    if not name:
        return  # the form requires a name; never blank one out
    barcode = (barcode or "").strip() or None
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            _check_barcode_unique(conn, barcode, exclude_product_id=product_id)
            conn.execute(
                "UPDATE products SET name = ?, sale_price = ?, barcode = ? WHERE id = ?",
                (name, max(0.0, float(sale_price)), barcode, product_id),
            )
    finally:
        conn.close()


def set_product_active(product_id, active):
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute("UPDATE products SET active = ? WHERE id = ?", (1 if active else 0, product_id))
    finally:
        conn.close()


def _by_user_note(username):
    """Who made a stock change, for the end of its protocol description
    (nothing while no user accounts exist)."""
    return f", потребител: {username}" if username else ""


def restock_product(product_id, add_qty, username=None):
    """Inventory replenishment (a new delivery arrived). Written to the
    protocol as a zero-money entry with the before/after counts and who did
    it, so stock added by mistake can be traced. Correcting a count, up or
    down, is a different thing - see adjust_stock."""
    add_qty = int(add_qty)
    if add_qty <= 0:
        return
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            product = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
            if product is None:
                return
            old_qty = product["stock_qty"]
            conn.execute("UPDATE products SET stock_qty = stock_qty + ? WHERE id = ?", (add_qty, product_id))
            record_sale(
                conn, "stock_adjustment",
                f"Доставка: {product['name']} {old_qty} → {old_qty + add_qty} бр. (+{add_qty})"
                + _by_user_note(username),
                qty=add_qty, product_id=product_id,
            )
    finally:
        conn.close()


def adjust_stock(product_id, new_stock_qty, reason="", username=None):
    """Correct a product's stock to a specific counted value - e.g. after a
    physical inventory finds less on the shelf than the system expects
    (shrinkage, breakage, a past counting error). Unlike restock_product
    this can move stock down as well as up. It's written to sales_log (as a
    zero-money entry carrying the before/after counts, whatever reason
    staff gave and who did it) so a manager reviewing the daily protocol can see exactly
    when and why a correction was made, not just that stock changed."""
    new_stock_qty = max(0, int(new_stock_qty))
    reason = (reason or "").strip()
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            product = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
            if product is None:
                raise PaymentError("Продуктът не съществува.")
            old_qty = product["stock_qty"]
            delta = new_stock_qty - old_qty
            if delta == 0:
                return
            conn.execute("UPDATE products SET stock_qty = ? WHERE id = ?", (new_stock_qty, product_id))
            description = f"Корекция на наличност: {product['name']} {old_qty} → {new_stock_qty} бр."
            if reason:
                description += f" ({reason})"
            description += _by_user_note(username)
            record_sale(conn, "stock_adjustment", description, qty=delta, product_id=product_id)
    finally:
        conn.close()


def sell_products(items, card_id=None, card_amount=0, username=None):
    """Check out a whole basket in one atomic transaction. items: iterable
    of (product_id, qty) pairs. Stock is validated for every line up front
    so a multi-item sale never partially applies. One sales_log row is
    recorded per line item (not one combined row for the whole basket),
    each carrying its own product_id and a proportional cash/card split
    (the last line absorbs any rounding remainder, so the per-line
    amounts always sum exactly to the basket's real cash/card totals) -
    this is what lets cosmetics statistics break revenue/count down by
    product rather than only seeing a basket-level total."""
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            lines = []
            total = 0.0
            total_qty = 0
            for product_id, qty in items:
                qty = int(qty)
                if qty <= 0:
                    continue
                product = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
                if product is None:
                    raise PaymentError("Продуктът не съществува.")
                if product["stock_qty"] < qty:
                    raise PaymentError(
                        f"Няма достатъчно наличност от \"{product['name']}\" ({product['stock_qty']} бр.)."
                    )
                lines.append((product, qty))
                total += product["sale_price"] * qty
                total_qty += qty

            if not lines:
                raise PaymentError("Кошницата е празна.")

            total = round(total, 2)
            actual_card_amount = 0.0
            if card_id and card_amount and float(card_amount) > 0:
                actual_card_amount = _deduct_card_money_fifo(conn, card_id, min(float(card_amount), total))
            cash_amount = round(total - actual_card_amount, 2)

            for product, qty in lines:
                conn.execute(
                    "UPDATE products SET stock_qty = stock_qty - ? WHERE id = ?", (qty, product["id"])
                )

            remaining_cash, remaining_card = cash_amount, actual_card_amount
            for idx, (product, qty) in enumerate(lines):
                if idx == len(lines) - 1:
                    line_cash, line_card = remaining_cash, remaining_card
                else:
                    line_total = round(product["sale_price"] * qty, 2)
                    share = line_total / total if total > 0 else 0
                    line_card = round(actual_card_amount * share, 2)
                    line_cash = round(line_total - line_card, 2)
                    remaining_cash = round(remaining_cash - line_cash, 2)
                    remaining_card = round(remaining_card - line_card, 2)
                record_sale(
                    conn, "product_sale", f"Продажба: {product['name']} x{qty}",
                    cash_amount=line_cash, card_amount=line_card,
                    qty=qty, card_id=card_id, product_id=product["id"],
                    created_by=username,
                )
    finally:
        conn.close()


# --- services --------------------------------------------------------------
# A second sellable category alongside cosmetics, for the other things
# beauty studios combined with tanning typically sell (haircut, manicure/
# pedicure, facial/derma care, massage, waxing, ...). No stock concept -
# a service isn't a physical item to run out of, so there's no restock/
# adjust_stock counterpart here.

def list_services(include_inactive=False):
    conn = db.get_connection()
    try:
        query = "SELECT * FROM services"
        if not include_inactive:
            query += " WHERE active = 1"
        query += " ORDER BY name"
        return conn.execute(query).fetchall()
    finally:
        conn.close()


def get_service(service_id):
    conn = db.get_connection()
    try:
        return conn.execute("SELECT * FROM services WHERE id = ?", (service_id,)).fetchone()
    finally:
        conn.close()


def create_service(name, sale_price):
    name = (name or "").strip()
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute(
                "INSERT INTO services (name, sale_price, created_at) VALUES (?, ?, ?)",
                (name, max(0.0, float(sale_price)), datetime.now().isoformat(timespec="seconds")),
            )
    finally:
        conn.close()


def update_service(service_id, name, sale_price):
    name = (name or "").strip()
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute(
                "UPDATE services SET name = ?, sale_price = ? WHERE id = ?",
                (name, max(0.0, float(sale_price)), service_id),
            )
    finally:
        conn.close()


def set_service_active(service_id, active):
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            conn.execute("UPDATE services SET active = ? WHERE id = ?", (1 if active else 0, service_id))
    finally:
        conn.close()


def sell_services(items, card_id=None, card_amount=0, username=None):
    """Check out a basket of performed services in one atomic transaction -
    same shape as sell_products (one sales_log row per line item, with a
    proportional cash/card split that sums exactly), minus every
    stock-related step, since there's no stock to validate or decrement."""
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            lines = []
            total = 0.0
            for service_id, qty in items:
                qty = int(qty)
                if qty <= 0:
                    continue
                service = conn.execute("SELECT * FROM services WHERE id = ?", (service_id,)).fetchone()
                if service is None:
                    raise PaymentError("Услугата не съществува.")
                lines.append((service, qty))
                total += service["sale_price"] * qty

            if not lines:
                raise PaymentError("Кошницата е празна.")

            total = round(total, 2)
            actual_card_amount = 0.0
            if card_id and card_amount and float(card_amount) > 0:
                actual_card_amount = _deduct_card_money_fifo(conn, card_id, min(float(card_amount), total))
            cash_amount = round(total - actual_card_amount, 2)

            remaining_cash, remaining_card = cash_amount, actual_card_amount
            for idx, (service, qty) in enumerate(lines):
                if idx == len(lines) - 1:
                    line_cash, line_card = remaining_cash, remaining_card
                else:
                    line_total = round(service["sale_price"] * qty, 2)
                    share = line_total / total if total > 0 else 0
                    line_card = round(actual_card_amount * share, 2)
                    line_cash = round(line_total - line_card, 2)
                    remaining_cash = round(remaining_cash - line_cash, 2)
                    remaining_card = round(remaining_card - line_card, 2)
                record_sale(
                    conn, "service_sale", f"Услуга: {service['name']} x{qty}",
                    cash_amount=line_cash, card_amount=line_card,
                    qty=qty, card_id=card_id, service_id=service["id"],
                    created_by=username,
                )
    finally:
        conn.close()


# --- sales log -------------------------------------------------------------

def list_sales_log(date=None, kind=None):
    date = date or datetime.now().strftime("%Y-%m-%d")
    conn = db.get_connection()
    try:
        query = "SELECT * FROM sales_log WHERE created_at LIKE ?"
        params = [f"{date}%"]
        if kind:
            query += " AND kind = ?"
            params.append(kind)
        # Most recent first; id breaks ties between rows logged in the same second.
        query += " ORDER BY created_at DESC, id DESC"
        return conn.execute(query, params).fetchall()
    finally:
        conn.close()


def sales_log_summary(date=None):
    date = date or datetime.now().strftime("%Y-%m-%d")
    conn = db.get_connection()
    try:
        # Voided entries stay in list_sales_log for the protocol table (shown
        # struck through, for audit), but never count toward the day's totals.
        rows = conn.execute(
            "SELECT kind, COUNT(*) AS count, COALESCE(SUM(cash_amount), 0) AS cash_total, "
            "COALESCE(SUM(card_amount), 0) AS card_total, COALESCE(SUM(virtual_amount), 0) AS virtual_total "
            "FROM sales_log WHERE created_at LIKE ? AND voided_at IS NULL GROUP BY kind",
            (f"{date}%",),
        ).fetchall()
        return {
            "by_kind": rows,
            "totals": {
                "cash_total": sum(r["cash_total"] for r in rows),
                "card_total": sum(r["card_total"] for r in rows),
                "virtual_total": sum(r["virtual_total"] for r in rows),
            },
        }
    finally:
        conn.close()


# --- same-day sale/recharge correction --------------------------------------
# Lets staff undo a mis-scanned or mis-keyed cosmetics/service sale, or a
# recharge nobody meant to add, on the day it happened - not an open-ended
# undo, since older entries may already have been counted in a closed day's
# reporting. The original entry is kept (marked voided_at/voided_by) rather
# than deleted, so the log always shows what actually happened.

_VOIDABLE_KINDS = {"product_sale", "service_sale", "card_recharge"}


def void_sales_log_entry(entry_id, username=None):
    conn = db.get_connection()
    try:
        with db.transaction(conn):
            entry = conn.execute("SELECT * FROM sales_log WHERE id = ?", (entry_id,)).fetchone()
            if entry is None:
                raise PaymentError("Записът не съществува.")
            if entry["kind"] not in _VOIDABLE_KINDS:
                raise PaymentError("Този тип запис не може да се анулира.")
            if entry["voided_at"]:
                raise PaymentError("Записът вече е анулиран.")
            if entry["created_at"][:10] != datetime.now().strftime("%Y-%m-%d"):
                raise PaymentError("Анулиране е възможно само в деня на операцията.")

            if entry["kind"] == "card_recharge":
                lot = (
                    conn.execute("SELECT * FROM card_lots WHERE id = ?", (entry["lot_id"],)).fetchone()
                    if entry["lot_id"] else None
                )
                if lot is None:
                    raise PaymentError("Не е намерен съответният запис за презареждането в картата.")
                if round(lot["remaining_amount"], 2) != round(lot["virtual_amount"], 2):
                    raise PaymentError(
                        "Презареждането вече е частично използвано и не може да се анулира."
                    )
                conn.execute("UPDATE card_lots SET remaining_amount = 0 WHERE id = ?", (lot["id"],))
            else:
                if entry["product_id"]:
                    conn.execute(
                        "UPDATE products SET stock_qty = stock_qty + ? WHERE id = ?",
                        (entry["qty"] or 0, entry["product_id"]),
                    )
                if entry["card_id"] and round(entry["card_amount"], 2) > 0:
                    # Give the card_amount back as its own lot rather than
                    # trying to reconstruct exactly which lot(s) paid for
                    # it - the balance ends up identical either way, and
                    # this needs no record of what FIFO draw happened.
                    _require_active_card(conn, entry["card_id"])
                    now = datetime.now().isoformat(timespec="seconds")
                    conn.execute(
                        "INSERT INTO card_lots (card_id, recharge_option_id, virtual_amount, "
                        "remaining_amount, cash_price, created_at) VALUES (?, NULL, ?, ?, 0, ?)",
                        (entry["card_id"], round(entry["card_amount"], 2),
                         round(entry["card_amount"], 2), now),
                    )

            conn.execute(
                "UPDATE sales_log SET voided_at = ?, voided_by = ? WHERE id = ?",
                (datetime.now().isoformat(timespec="seconds"), username, entry_id),
            )
    finally:
        conn.close()


def card_history(*, card_id=None, chip_client_number=None, chip_studio_number=None,
                  date_from=None, date_to=None):
    """Every local sales_log row tied to one card, most recent first (the
    report's whole point is "what did this client just do", not an
    accounting ledger that reads top-to-bottom) - for the printable
    payment/recharge history. Virtual cards are looked up by card_id;
    chip cards by the (chip_client_number, chip_studio_number) pair,
    which is what's actually stable for one physical card's whole life
    (see migration 0015) - client_number alone isn't unique across a
    chain, since each studio allocates it independently.

    date_from/date_to (plain 'YYYY-MM-DD' strings) narrow the range,
    inclusive of the whole of date_to's day - created_at is an ISO
    datetime, so a bare date compares as that day's midnight otherwise
    and would exclude everything from date_to itself.

    This can only ever return what happened at THIS studio's own
    database - a card used at a sibling studio in the same chain has
    history there too, invisible here. Callers printing this should say
    so, not imply it's the card's complete lifetime history."""
    conn = db.get_connection()
    try:
        if card_id is not None:
            where, params = ["card_id = ?"], [card_id]
        elif chip_client_number is not None and chip_studio_number is not None:
            where, params = ["chip_client_number = ? AND chip_studio_number = ?"], [
                chip_client_number, chip_studio_number,
            ]
        else:
            return []
        if date_from:
            where.append("created_at >= ?")
            params.append(date_from)
        if date_to:
            where.append("created_at <= ?")
            params.append(f"{date_to}T23:59:59")
        return conn.execute(
            f"SELECT * FROM sales_log WHERE {' AND '.join(where)} ORDER BY created_at DESC", params
        ).fetchall()
    finally:
        conn.close()


def list_clients(this_studio_number, min_last_visit=None, require_birthdate=False):
    """A unified client directory across both independent card mechanisms
    (virtual barcode cards and chip cards), each with its own last-visit
    date - for the Clients page's filter/export, which is the one place
    in this app that deliberately treats them as "the same kind of
    thing" (everywhere else, by design, they stay separate).

    this_studio_number scopes the chip side's last-visit lookup the same
    way card_history does - chip_client_number alone isn't unique across
    a chain. min_last_visit ('YYYY-MM-DD') drops anyone who hasn't had a
    sales_log entry on or after that date, including anyone with none at
    all (a client who never visited hasn't visited "recently" either).
    require_birthdate drops anyone without one set, for the birthday
    export."""
    conn = db.get_connection()
    try:
        rows = conn.execute(
            """
            SELECT 'card' AS kind, c.id AS id,
                   COALESCE(c.card_number, CAST(c.id AS TEXT)) AS number,
                   c.name, c.phone, c.email, c.birthdate, c.note,
                   (SELECT MAX(created_at) FROM sales_log WHERE card_id = c.id) AS last_visit
            FROM cards c WHERE c.status = 'active'
            UNION ALL
            SELECT 'chip' AS kind, cc.id AS id, cc.client_number AS number, cc.name, cc.phone,
                   cc.email, cc.birthdate, cc.note,
                   (SELECT MAX(created_at) FROM sales_log
                    WHERE chip_client_number = cc.client_number AND chip_studio_number = ?) AS last_visit
            FROM chip_cards cc WHERE cc.status = 'active'
            """,
            (this_studio_number,),
        ).fetchall()
    finally:
        conn.close()

    result = [dict(r) for r in rows]
    if min_last_visit:
        result = [r for r in result if r["last_visit"] and r["last_visit"] >= min_last_visit]
    if require_birthdate:
        result = [r for r in result if r["birthdate"]]
    result.sort(key=lambda r: (r["name"] or "").lower())
    return result
