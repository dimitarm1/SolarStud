import os
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, Response, abort, g, jsonify, redirect, render_template, request, send_file, session, url_for

import auth
import chipcard
import controller_link
import db
import legacy_import
import models
import sales
import stats

ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg"}
# Under db.DATA_DIR (persistent, frozen-build-aware - see db._persistent_base_dir),
# not static/: an uploaded photo is runtime state the app itself wrote,
# not a bundled build asset, and a packaged .exe's static/ folder is a
# fresh temp-dir extraction on every launch, gone on exit.
BED_PHOTOS_DIR = db.DATA_DIR / "bed_photos"
MAX_BED_PHOTO_BYTES = 15 * 1024 * 1024  # 15MB - generous for a phone photo, not a dumping ground
DEBUG = True
PORT = 5000

app = Flask(__name__)
# Freshly random on every process start (never persisted) - so a restart
# always invalidates old session cookies, which is exactly what "the
# operator must enter his password on program start" needs.
app.secret_key = os.urandom(24)
db.init_db()

VERSION = "V1.2"

NAV_ITEMS = [
    {"id": "tanning", "label": "Солариуми", "icon": "sun"},
    {"id": "cosmetics", "label": "Козметика", "icon": "leaf"},
    {"id": "services", "label": "Услуги", "icon": "sparkle"},
    {"id": "cards", "label": "Карти", "icon": "card"},
    {"id": "studio", "label": "Студио", "icon": "home"},
]

# Only what isn't in NAV_ITEMS already. Statistics and users are opened
# from the Studio page.
BOTTOM_BUTTONS = [
    # Label/icon deliberately look like a plain "about this app" button -
    # a normal click goes to app_info (build/version/studio name/db path),
    # and the real financial Protocol page is only reachable by double
    # right-clicking this same button (main.js) - see app_info's own
    # docstring for why this is just UI obscurity, not new access control.
    {"id": "protocol", "label": "Информация", "icon": "protocol"},
]

# Endpoints reachable with no login at all, even once users exist.
_PUBLIC_ENDPOINTS = {"login", "logout", "static"}


@app.before_request
def _require_login():
    if request.endpoint in _PUBLIC_ENDPOINTS or request.endpoint is None:
        return None
    if not auth.any_active_admin_exists():
        g.current_user = None
        return None
    user_id = session.get("user_id")
    user = auth.get_user(user_id) if user_id is not None else None
    if user is None or not user["active"]:
        session.clear()
        return redirect(url_for("login", next=request.path))
    g.current_user = user
    return None


def _current_username():
    user = getattr(g, "current_user", None)
    return user["username"] if user is not None else None


@app.context_processor
def _inject_current_user():
    return {"current_user": getattr(g, "current_user", None), "is_admin": auth.is_admin()}


@app.context_processor
def _inject_remaining_label():
    return {"remaining_label": models.remaining_label}


@app.context_processor
def _inject_card_mode():
    mode = models.get_card_mode()
    return {
        "card_mode": mode,
        "use_barcode_cards": mode != "chip",
        "use_chip_cards": mode != "barcode",
    }


@app.errorhandler(403)
def _forbidden(exc):
    return render_template("403.html", version=VERSION, server_time=datetime.now().strftime("%H:%M:%S")), 403


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user = auth.verify_login(request.form.get("username", ""), request.form.get("password", ""))
        if user is None:
            return render_template(
                "login.html", version=VERSION, server_time=datetime.now().strftime("%H:%M:%S"),
                error="Грешно потребителско име или парола.", message=None,
                next=request.form.get("next", ""),
            )
        session["user_id"] = user["id"]
        return redirect(request.form.get("next") or url_for("index"))
    return render_template(
        "login.html", version=VERSION, server_time=datetime.now().strftime("%H:%M:%S"),
        error=None, message=request.args.get("message"), next=request.args.get("next", ""),
    )


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def index():
    beds = models.list_beds()
    # A failed action from a bed card's right-click menu, see _back_after_bed_action.
    failed_bed_id = request.args.get("bed_id", type=int)
    return render_template(
        "index.html",
        version=VERSION,
        beds=beds,
        hw_error=request.args.get("hw_error"),
        hw_error_bed=next((b["number"] for b in beds if b["id"] == failed_bed_id), None),
        nav_items=NAV_ITEMS,
        bottom_buttons=BOTTOM_BUTTONS,
        server_time=datetime.now().strftime("%H:%M:%S"),
    )


@app.route("/bed/<int:bed_id>")
def bed_detail(bed_id):
    bed = models.get_bed(bed_id)
    if bed is None:
        abort(404)
    return render_template(
        "bed_detail.html",
        version=VERSION,
        bed=bed,
        nav_items=NAV_ITEMS,
        bottom_buttons=BOTTOM_BUTTONS,
        server_time=datetime.now().strftime("%H:%M:%S"),
        session_min=models.MIN_SESSION_MINUTES,
        session_max=models.MAX_SESSION_MINUTES,
        session_default=models.DEFAULT_SESSION_MINUTES,
        prep_min_bound=models.MIN_PREP_MINUTES,
        prep_max_bound=models.MAX_PREP_MINUTES,
        cool_min_bound=models.MIN_COOL_MINUTES,
        cool_max_bound=models.MAX_COOL_MINUTES,
        controller_address_min=models.MIN_CONTROLLER_ADDRESS,
        controller_address_max=models.MAX_REAL_CONTROLLER_ADDRESS,
        demo_address_min=models.MIN_DEMO_CONTROLLER_ADDRESS,
        demo_address_max=models.MAX_CONTROLLER_ADDRESS,
        lamp_hours_min=models.LAMP_HOURS_MIN,
        lamp_hours_max=models.LAMP_HOURS_MAX,
        lamp_hours_step=models.LAMP_HOURS_STEP,
        hw_error=request.args.get("hw_error"),
        payment_error=request.args.get("payment_error"),
    )


@app.route("/bed/<int:bed_id>/start", methods=["POST"])
def start_bed(bed_id):
    if models.get_bed(bed_id) is None:
        abort(404)
    total_min = request.form.get("total_min", type=int, default=models.DEFAULT_SESSION_MINUTES)
    card_id = request.form.get("card_id", type=int, default=None)
    card_amount = request.form.get("card_amount", type=float, default=0.0)
    chip_amount = request.form.get("chip_amount", type=float, default=0.0)
    try:
        models.start_session_with_payment(
            bed_id, total_min=total_min, card_id=card_id, requested_card_amount=card_amount,
            chip_amount=chip_amount, chip_reader_name=models.get_chip_reader_name() or None,
        )
    except controller_link.ControllerLinkError as exc:
        return redirect(url_for("bed_detail", bed_id=bed_id, hw_error=str(exc)))
    except (sales.PaymentError, chipcard.ChipCardError) as exc:
        return redirect(url_for("bed_detail", bed_id=bed_id, payment_error=str(exc)))
    return redirect(url_for("index"))


@app.route("/bed/<int:bed_id>/extend", methods=["POST"])
def extend_bed(bed_id):
    if models.get_bed(bed_id) is None:
        abort(404)
    try:
        models.extend_session_with_payment(
            bed_id,
            new_total_min=request.form.get("total_min", type=int, default=0),
            card_id=request.form.get("card_id", type=int, default=None),
            requested_card_amount=request.form.get("card_amount", type=float, default=0.0),
            chip_amount=request.form.get("chip_amount", type=float, default=0.0),
            chip_reader_name=models.get_chip_reader_name() or None,
        )
    except controller_link.ControllerLinkError as exc:
        return redirect(url_for("bed_detail", bed_id=bed_id, hw_error=str(exc)))
    except (sales.PaymentError, chipcard.ChipCardError) as exc:
        return redirect(url_for("bed_detail", bed_id=bed_id, payment_error=str(exc)))
    return redirect(url_for("index"))


@app.route("/bed/<int:bed_id>/test", methods=["POST"])
def test_bed(bed_id):
    if models.get_bed(bed_id) is None:
        abort(404)
    try:
        models.start_test_session(bed_id)
    except (controller_link.ControllerLinkError, sales.PaymentError) as exc:
        return _back_after_bed_action(bed_id, error=str(exc))
    return _back_after_bed_action(bed_id)


def _back_after_bed_action(bed_id, error=None, refund=None):
    """Back to wherever the action was chosen: the main screen's right-click
    menu (its form sends from_main) or the session card. refund: a session
    whose unused minutes were paid back - the page then tells the operator
    (main.js, showRefunds)."""
    if request.form.get("from_main"):
        return redirect(url_for("index", bed_id=bed_id if error else None, hw_error=error, refund=refund))
    return redirect(url_for("bed_detail", bed_id=bed_id, hw_error=error, refund=refund))


@app.route("/api/refunds")
def refunds_summary():
    return jsonify(sales.session_refund_summary(request.args.get("session_id", type=int)))


@app.route("/api/chip-refunds/<int:refund_id>/attempt", methods=["POST"])
def chip_refund_attempt(refund_id):
    try:
        return jsonify(sales.attempt_chip_refund(
            refund_id, models.get_chip_reader_name() or None, username=_current_username(),
        ))
    except sales.PaymentError as exc:
        return jsonify({"error": str(exc)}), 404


@app.route("/bed/<int:bed_id>/stop", methods=["POST"])
def stop_bed(bed_id):
    if models.get_bed(bed_id) is None:
        abort(404)
    try:
        refunded_session = models.stop_session(bed_id, username=_current_username())
    except controller_link.ControllerLinkError as exc:
        return _back_after_bed_action(bed_id, error=str(exc))
    return _back_after_bed_action(bed_id, refund=refunded_session)


@app.route("/bed/<int:bed_id>/skip-prep", methods=["POST"])
def skip_prep_bed(bed_id):
    if models.get_bed(bed_id) is None:
        abort(404)
    try:
        models.skip_prep(bed_id)
    except controller_link.ControllerLinkError as exc:
        return _back_after_bed_action(bed_id, error=str(exc))
    return _back_after_bed_action(bed_id)


@app.route("/bed/<int:bed_id>/photo")
def bed_photo(bed_id):
    bed = models.get_bed(bed_id)
    if bed is None or not bed["picture_path"]:
        abort(404)
    path = Path(bed["picture_path"])
    if path.suffix.lower() not in ALLOWED_IMAGE_EXTENSIONS or not path.is_file():
        abort(404)
    return send_file(path, conditional=True)


@app.route("/bed/<int:bed_id>/photo/upload", methods=["POST"])
def bed_photo_upload(bed_id):
    """Drag-and-drop / file-picker counterpart to the manual "Път до
    изображение" field: browsers never expose a dropped/picked file's
    real filesystem path (a deliberate, unbypassable security
    restriction - the same one the field's own hint text already
    explains), so there's no way to "autofill the path" from a drop.
    What a drop CAN give us is the file's actual bytes, so instead we
    upload and store those ourselves under BED_PHOTOS_DIR and hand back
    its real absolute path - the exact same thing a manually-typed local
    path already is, so it's served the exact same way, through
    /bed/<id>/photo rather than Flask's own static file handling (which,
    like static/ itself, would mean a packaged .exe re-serving a stale
    bundled copy instead of this file, or not finding it at all).

    This only saves the file to disk - it does NOT touch the database,
    so a drop behaves like typing into the text field: it still needs
    "Запази настройките" to actually stick, same as every other field
    on this form, and a dropped-then-abandoned file is just an orphan
    on disk rather than a half-saved bed record."""
    if models.get_bed(bed_id) is None:
        abort(404)
    photo = request.files.get("photo")
    if photo is None or not photo.filename:
        return jsonify({"ok": False, "error": "Няма избран файл."}), 400

    ext = Path(photo.filename).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        return jsonify({
            "ok": False,
            "error": f"Неподдържан файлов формат ({ext or '?'}). Позволени: "
                     + ", ".join(sorted(ALLOWED_IMAGE_EXTENSIONS)),
        }), 400

    photo.seek(0, os.SEEK_END)
    size = photo.tell()
    photo.seek(0)
    if size > MAX_BED_PHOTO_BYTES:
        return jsonify({
            "ok": False,
            "error": f"Файлът е твърде голям ({size // (1024 * 1024)}MB, максимум "
                     f"{MAX_BED_PHOTO_BYTES // (1024 * 1024)}MB).",
        }), 400

    BED_PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"bed{bed_id}_{uuid.uuid4().hex[:12]}{ext}"
    saved_path = BED_PHOTOS_DIR / filename
    photo.save(saved_path)

    return jsonify({"ok": True, "picture_path": str(saved_path)})


@app.route("/bed/<int:bed_id>/settings", methods=["POST"])
@auth.admin_required
def update_bed_settings(bed_id):
    if models.get_bed(bed_id) is None:
        abort(404)
    models.update_bed_settings(
        bed_id,
        number=request.form.get("number", ""),
        model=request.form.get("model", ""),
        prep_min=request.form.get("prep_min", type=int, default=models.MIN_PREP_MINUTES),
        cool_min=request.form.get("cool_min", type=int, default=models.MIN_COOL_MINUTES),
        picture_path=request.form.get("picture_path", ""),
        controller_address=request.form.get("controller_address", ""),
        price_per_min=request.form.get("price_per_min", type=float, default=0.0),
        lamp_hours=request.form.get("lamp_hours", type=int),  # None: leave the counter alone
    )
    return redirect(url_for("bed_detail", bed_id=bed_id))


@app.route("/api/controllers/scan")
def scan_controllers():
    exclude_bed_id = request.args.get("bed_id", type=int)
    port = models.get_serial_port()
    if not port:
        return jsonify({"error": "Не е зададен сериен порт. Задайте го в страница Студио."}), 400
    try:
        found = controller_link.scan(port)
    except controller_link.ControllerLinkError as exc:
        return jsonify({"error": str(exc)}), 503

    in_use = models.list_controller_addresses_in_use(exclude_bed_id=exclude_bed_id)
    for entry in found:
        entry["in_use_by_bed_id"] = in_use.get(entry["address"])
    return jsonify({"port": port, "controllers": found})


@app.route("/studio")
@auth.admin_required
def studio():
    beds = models.list_beds()
    options = sales.list_recharge_options(include_inactive=True)
    return render_template(
        "studio.html",
        version=VERSION,
        nav_items=NAV_ITEMS,
        bottom_buttons=BOTTOM_BUTTONS,
        server_time=datetime.now().strftime("%H:%M:%S"),
        card_modes=models.CARD_MODES,
        bed_count=models.get_bed_count(),
        bed_count_min=models.MIN_BEDS,
        bed_count_max=models.MAX_BEDS,
        serial_port=models.get_serial_port(),
        beds=beds,
        recharge_options=options,
        recharge_option_bed_prices={
            option["id"]: sales.list_recharge_option_bed_prices(option["id"]) for option in options
        },
        chip_readers=chipcard.list_readers(),
        chip_reader_name=models.get_chip_reader_name(),
        chip_studio_identity=models.get_chip_studio_identity(),
        chip_known_studio_numbers=models.get_chip_known_studio_numbers_text(),
        chip_psc=models.get_chip_psc(),
        default_card_deposit=models.get_default_card_deposit(),
        extra_backup_paths=models.get_extra_backup_paths_text(),
        window_modes=models.WINDOW_MODES,
        window_mode=models.get_window_mode(),
        error=request.args.get("error"),
        message=request.args.get("message"),
    )


@app.route("/studio/solariums")
@auth.admin_required
def studio_solariums():
    beds = models.list_beds()
    options = sales.list_recharge_options(include_inactive=True)
    return render_template(
        "studio_solariums.html",
        version=VERSION,
        nav_items=NAV_ITEMS,
        bottom_buttons=BOTTOM_BUTTONS,
        server_time=datetime.now().strftime("%H:%M:%S"),
        bed_count=models.get_bed_count(),
        bed_count_min=models.MIN_BEDS,
        bed_count_max=models.MAX_BEDS,
        serial_port=models.get_serial_port(),
        beds=beds,
        recharge_options=options,
        recharge_option_bed_prices={
            option["id"]: sales.list_recharge_option_bed_prices(option["id"]) for option in options
        },
        error=request.args.get("error"),
        message=request.args.get("message"),
    )


@app.route("/studio/bed-count", methods=["POST"])
@auth.admin_required
def studio_set_bed_count():
    current = models.get_bed_count()
    count = request.form.get("bed_count", type=int, default=current)
    models.set_bed_count(count)
    return redirect(url_for("studio_solariums"))


@app.route("/studio/card-mode", methods=["POST"])
@auth.admin_required
def studio_set_card_mode():
    try:
        models.set_card_mode(request.form.get("card_mode", ""))
    except ValueError:
        abort(400)
    return redirect(url_for("studio"))


@app.route("/studio/window-mode", methods=["POST"])
@auth.admin_required
def studio_set_window_mode():
    try:
        models.set_window_mode(request.form.get("window_mode", ""))
    except ValueError:
        abort(400)
    return redirect(url_for("studio"))


@app.route("/studio/serial-port", methods=["POST"])
@auth.admin_required
def studio_set_serial_port():
    models.set_serial_port(request.form.get("serial_port", ""))
    return redirect(url_for("studio_solariums"))


@app.route("/studio/default-card-deposit", methods=["POST"])
@auth.admin_required
def studio_set_default_card_deposit():
    models.set_default_card_deposit(request.form.get("default_card_deposit", type=float, default=0.0))
    return redirect(url_for("studio"))


@app.route("/studio/extra-backup-paths", methods=["POST"])
@auth.admin_required
def studio_set_extra_backup_paths():
    models.set_extra_backup_paths(request.form.get("extra_backup_paths", ""))
    return redirect(url_for("studio"))


@app.route("/studio/chip-reader", methods=["POST"])
@auth.admin_required
def studio_set_chip_reader():
    models.set_chip_reader_name(request.form.get("chip_reader_name", ""))
    return redirect(url_for("studio"))


@app.route("/studio/chip-studio-identity", methods=["POST"])
@auth.admin_required
def studio_set_chip_studio_identity():
    models.set_chip_studio_identity(
        request.form.get("chip_studio_name", ""),
        request.form.get("chip_studio_number", type=int, default=0),
    )
    return redirect(url_for("studio"))


@app.route("/studio/chip-known-studios", methods=["POST"])
@auth.admin_required
def studio_set_chip_known_studios():
    models.set_chip_known_studio_numbers(request.form.get("chip_known_studio_numbers", ""))
    return redirect(url_for("studio"))


@app.route("/studio/chip-psc", methods=["POST"])
@auth.admin_required
def studio_set_chip_psc():
    try:
        models.set_chip_psc(request.form.get("chip_studio_psc", ""))
    except ValueError as exc:
        return redirect(url_for("studio", error=str(exc)))
    return redirect(url_for("studio", message="Защитният код (PSC) на веригата е запазен."))


@app.route("/studio/import-legacy", methods=["POST"])
@auth.admin_required
def studio_import_legacy():
    uploaded = request.files.get("legacy_file")
    if uploaded is None or not uploaded.filename:
        return redirect(url_for("studio", error="Не е избран файл за внасяне."))
    try:
        counts = legacy_import.import_legacy_database(uploaded.read())
    except legacy_import.LegacyImportError as exc:
        return redirect(url_for("studio", error=str(exc)))

    message = (
        f"Данните от старата програма са внесени: {counts['users']} служители, "
        f"{counts['beds']} солариуми обновени, {counts['products']} продукта, "
        f"{counts['chip_cards']} чип клиента, {counts['cards']} виртуални карти с баланс "
        f"({counts['recharge_options']} типове карти добавени от историята), "
        f"{counts['sales_log']} реда в дневника (приблизително пренесени). "
    )
    if counts["psc_set"]:
        message += "Защитният код (PSC) също е обновен - проверете дали записът на чип карти работи. "
    if counts["preserved_admin_username"]:
        message += (
            f"Вашият акаунт „{counts['preserved_admin_username']}“ е запазен - "
            "влезте отново с него, или с някой от служебните акаунти от старата програма."
        )
    else:
        message += "Влезте отново с някой от служебните акаунти от старата програма."
    # The import above just replaced the whole users table, so this
    # session's own account may no longer exist - send the operator
    # straight to a fresh login rather than bouncing them through a page
    # before_request would redirect away from anyway.
    session.clear()
    return redirect(url_for("login", message=message))


@app.route("/api/chipcard/status")
def chipcard_status():
    state, token = chipcard.reader_status(models.get_chip_reader_name() or None)
    return jsonify({"state": state, "token": token})


@app.route("/api/chipcard/read")
def chipcard_read():
    reader_name = models.get_chip_reader_name() or None
    try:
        card = chipcard.read_card(reader_name)
    except chipcard.ChipCardError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 503
    known = sales.find_chip_card_by_client_number(card["client_number"])
    return jsonify({
        "ok": True,
        "card": card,
        "known": {
            "name": known["name"], "phone": known["phone"], "email": known["email"],
            "birthdate": known["birthdate"], "note": known["note"],
        } if known else None,
        "minutes": sales.chip_minutes_by_bed(card["client_number"], card["studio_number"], card["balance"])
        if card["client_number"] is not None and card["balance"] else None,
    })


@app.route("/api/chipcard/quote")
def chipcard_quote():
    return jsonify(sales.quote_chip_session(
        request.args.get("bed_id", type=int),
        request.args.get("total_min", type=int, default=models.DEFAULT_SESSION_MINUTES),
        request.args.get("chip_amount", type=float, default=0.0),
        client_number=request.args.get("client_number", type=int),
        studio_number=request.args.get("studio_number", type=int),
        balance=request.args.get("balance", type=float, default=0.0),
    ))


@app.route("/studio/recharge-options", methods=["POST"])
@auth.admin_required
def studio_create_recharge_option():
    sales.create_recharge_option(
        name=request.form.get("name", ""),
        virtual_amount=request.form.get("virtual_amount", type=float, default=0.0),
        cash_price=request.form.get("cash_price", type=float, default=0.0),
    )
    return redirect(url_for("studio"))


@app.route("/studio/recharge-options/<int:option_id>/update", methods=["POST"])
@auth.admin_required
def studio_update_recharge_option(option_id):
    sales.update_recharge_option(
        option_id,
        name=request.form.get("name", ""),
        virtual_amount=request.form.get("virtual_amount", type=float, default=0.0),
        cash_price=request.form.get("cash_price", type=float, default=0.0),
    )
    return redirect(url_for("studio"))


@app.route("/studio/recharge-options/<int:option_id>/active", methods=["POST"])
@auth.admin_required
def studio_set_recharge_option_active(option_id):
    sales.set_recharge_option_active(option_id, request.form.get("active", type=int, default=1))
    return redirect(url_for("studio"))


@app.route("/studio/recharge-options/<int:option_id>/bed-prices", methods=["POST"])
@auth.admin_required
def studio_set_recharge_option_bed_prices(option_id):
    bed_prices = {}
    for bed in models.list_beds():
        raw = request.form.get(f"bed_{bed['id']}", "").strip()
        bed_prices[bed["id"]] = float(raw) if raw else None
    sales.set_recharge_option_bed_prices(option_id, bed_prices)
    return redirect(url_for("studio_solariums"))


@app.route("/cosmetics")
def cosmetics_page():
    return render_template(
        "cosmetics.html",
        version=VERSION,
        nav_items=NAV_ITEMS,
        bottom_buttons=BOTTOM_BUTTONS,
        server_time=datetime.now().strftime("%H:%M:%S"),
        products=sales.list_products(),
        error=request.args.get("error"),
    )


@app.route("/cosmetics/products", methods=["POST"])
@auth.admin_required
def cosmetics_create_product():
    try:
        sales.create_product(
            name=request.form.get("name", ""),
            sale_price=request.form.get("sale_price", type=float, default=0.0),
            initial_stock=request.form.get("initial_stock", type=int, default=0),
            barcode=request.form.get("barcode", ""),
        )
    except sales.PaymentError as exc:
        return redirect(url_for("cosmetics_page", error=str(exc)))
    return redirect(url_for("cosmetics_page"))


@app.route("/cosmetics/products/<int:product_id>/update", methods=["POST"])
@auth.admin_required
def cosmetics_update_product(product_id):
    try:
        sales.update_product(
            product_id,
            name=request.form.get("name", ""),
            sale_price=request.form.get("sale_price", type=float, default=0.0),
            barcode=request.form.get("barcode", ""),
        )
    except sales.PaymentError as exc:
        return redirect(url_for("cosmetics_page", error=str(exc)))
    return redirect(url_for("cosmetics_page"))


@app.route("/cosmetics/products/<int:product_id>/restock", methods=["POST"])
@auth.admin_required
def cosmetics_restock_product(product_id):
    sales.restock_product(product_id, request.form.get("add_qty", type=int, default=0), _current_username())
    return redirect(url_for("cosmetics_page"))


@app.route("/cosmetics/products/<int:product_id>/adjust-stock", methods=["POST"])
@auth.admin_required
def cosmetics_adjust_stock(product_id):
    try:
        sales.adjust_stock(
            product_id,
            new_stock_qty=request.form.get("new_stock_qty", type=int, default=0),
            reason=request.form.get("reason", ""),
            username=_current_username(),
        )
    except sales.PaymentError as exc:
        return redirect(url_for("cosmetics_page", error=str(exc)))
    return redirect(url_for("cosmetics_page"))


@app.route("/cosmetics/products/<int:product_id>/retire", methods=["POST"])
@auth.admin_required
def cosmetics_retire_product(product_id):
    sales.set_product_active(product_id, 0)
    return redirect(url_for("cosmetics_page"))


@app.route("/cosmetics/checkout", methods=["POST"])
def cosmetics_checkout():
    product_ids = request.form.getlist("product_id", type=int)
    qtys = request.form.getlist("qty", type=int)
    try:
        sales.sell_products(
            zip(product_ids, qtys),
            card_id=request.form.get("card_id", type=int, default=None),
            card_amount=request.form.get("card_amount", type=float, default=0.0),
            username=_current_username(),
        )
    except sales.PaymentError as exc:
        return redirect(url_for("cosmetics_page", error=str(exc)))
    return redirect(url_for("cosmetics_page"))


@app.route("/services")
def services_page():
    return render_template(
        "services.html",
        version=VERSION,
        nav_items=NAV_ITEMS,
        bottom_buttons=BOTTOM_BUTTONS,
        server_time=datetime.now().strftime("%H:%M:%S"),
        services=sales.list_services(),
        error=request.args.get("error"),
    )


@app.route("/services/services", methods=["POST"])
@auth.admin_required
def services_create_service():
    sales.create_service(
        name=request.form.get("name", ""),
        sale_price=request.form.get("sale_price", type=float, default=0.0),
    )
    return redirect(url_for("services_page"))


@app.route("/services/services/<int:service_id>/update", methods=["POST"])
@auth.admin_required
def services_update_service(service_id):
    sales.update_service(
        service_id,
        name=request.form.get("name", ""),
        sale_price=request.form.get("sale_price", type=float, default=0.0),
    )
    return redirect(url_for("services_page"))


@app.route("/services/services/<int:service_id>/retire", methods=["POST"])
@auth.admin_required
def services_retire_service(service_id):
    sales.set_service_active(service_id, 0)
    return redirect(url_for("services_page"))


@app.route("/services/checkout", methods=["POST"])
def services_checkout():
    service_ids = request.form.getlist("service_id", type=int)
    qtys = request.form.getlist("qty", type=int)
    try:
        sales.sell_services(
            zip(service_ids, qtys),
            card_id=request.form.get("card_id", type=int, default=None),
            card_amount=request.form.get("card_amount", type=float, default=0.0),
            username=_current_username(),
        )
    except sales.PaymentError as exc:
        return redirect(url_for("services_page", error=str(exc)))
    return redirect(url_for("services_page"))


CARDS_DEFAULT_LIMIT = 50


@app.route("/cards")
def cards_page():
    search = request.args.get("q", "").strip()
    return render_template(
        "cards.html",
        version=VERSION,
        nav_items=NAV_ITEMS,
        bottom_buttons=BOTTOM_BUTTONS,
        server_time=datetime.now().strftime("%H:%M:%S"),
        cards=sales.list_cards(search=search, limit=CARDS_DEFAULT_LIMIT),
        cards_default_limit=CARDS_DEFAULT_LIMIT,
        search=search,
        recharge_options=sales.list_recharge_options(),
        default_card_deposit=models.get_default_card_deposit(),
        error=request.args.get("error"),
        message=request.args.get("message"),
        chip_refresh=request.args.get("chip_refresh") == "1",
    )


@app.route("/cards", methods=["POST"])
def cards_issue():
    try:
        card_id = sales.issue_card(
            card_number=request.form.get("card_number", ""),
            deposit_amount=request.form.get("deposit_amount", type=float, default=0.0),
            first_recharge_option_id=request.form.get("recharge_option_id", type=int, default=None),
            name=request.form.get("name", ""),
            phone=request.form.get("phone", ""),
        )
    except sales.PaymentError as exc:
        return redirect(url_for("cards_page", error=str(exc)))
    return redirect(url_for("card_detail", card_id=card_id))


@app.route("/cards/chip/issue", methods=["POST"])
def chip_card_issue():
    identity = models.get_chip_studio_identity()
    try:
        client_number = sales.issue_chip_card(
            name=request.form.get("name", ""),
            phone=request.form.get("phone", ""),
            deposit_amount=request.form.get("deposit_amount", type=float, default=0.0),
            recharge_option_id=request.form.get("recharge_option_id", type=int, default=None),
            reader_name=models.get_chip_reader_name() or None,
            studio_name=identity["name"], studio_number=identity["number"],
            allowed_studio_numbers=models.get_chip_known_studio_numbers(),
            chain_psc=bytes.fromhex(models.get_chip_psc()),
        )
    except (sales.PaymentError, chipcard.ChipCardError) as exc:
        return redirect(url_for("cards_page", error=str(exc)))
    return redirect(url_for(
        "cards_page", message=f"Издадена чип карта №{client_number}.", chip_refresh="1"
    ))


@app.route("/cards/chip/recharge", methods=["POST"])
def chip_card_recharge():
    try:
        new_balance = sales.recharge_chip_card(
            recharge_option_id=request.form.get("recharge_option_id", type=int, default=None),
            reader_name=models.get_chip_reader_name() or None,
            this_studio_number=models.get_chip_studio_identity()["number"],
            allowed_studio_numbers=models.get_chip_known_studio_numbers(),
            username=_current_username(),
            credit_amount=request.form.get("credit_amount", type=float, default=None),
        )
    except (sales.PaymentError, chipcard.ChipCardError) as exc:
        return redirect(url_for("cards_page", error=str(exc)))
    return redirect(url_for(
        "cards_page", message=f"Нов баланс по чип картата: {new_balance:.2f} €.", chip_refresh="1"
    ))


@app.route("/cards/chip/clear", methods=["POST"])
def chip_card_clear():
    try:
        client_number = sales.clear_chip_card(
            reader_name=models.get_chip_reader_name() or None,
            allowed_studio_numbers=models.get_chip_known_studio_numbers(),
        )
    except (sales.PaymentError, chipcard.ChipCardError) as exc:
        return redirect(url_for("cards_page", error=str(exc)))
    message = (
        f"Картата (бивш клиент №{client_number}) е нулирана и може да бъде издадена наново."
        if client_number is not None else "Картата е нулирана."
    )
    return redirect(url_for("cards_page", message=message, chip_refresh="1"))


@app.route("/cards/chip/<int:client_number>/update", methods=["POST"])
def chip_card_update_details(client_number):
    try:
        sales.update_chip_card_details(
            client_number,
            name=request.form.get("name", ""),
            phone=request.form.get("phone", ""),
            note=request.form.get("note", ""),
            email=request.form.get("email", ""),
            birthdate=request.form.get("birthdate", ""),
        )
    except sales.PaymentError as exc:
        return redirect(url_for("cards_page", error=str(exc)))
    # Only a same-site relative path is honored (never "//host/..." or an
    # absolute URL), even though this form field is always rendered by us -
    # a redirect target taken from request data is exactly the kind of
    # thing that shouldn't be trusted without that check.
    next_param = request.form.get("next", "")
    next_url = next_param if next_param.startswith("/") and not next_param.startswith("//") else url_for("cards_page")
    return redirect(next_url)


@app.route("/cards/<int:card_id>")
def card_detail(card_id):
    card = sales.get_card(card_id)
    if card is None:
        abort(404)
    return render_template(
        "card_detail.html",
        version=VERSION,
        nav_items=NAV_ITEMS,
        bottom_buttons=BOTTOM_BUTTONS,
        server_time=datetime.now().strftime("%H:%M:%S"),
        card=card,
        card_minutes=sales.card_minutes_by_bed(card_id),
        recharge_options=sales.list_recharge_options(),
        default_card_deposit=models.get_default_card_deposit(),
        error=request.args.get("error"),
    )


@app.route("/cards/<int:card_id>/update", methods=["POST"])
def card_update_details(card_id):
    try:
        sales.update_card_details(
            card_id,
            card_number=request.form.get("card_number", ""),
            name=request.form.get("name", ""),
            phone=request.form.get("phone", ""),
            note=request.form.get("note", ""),
            email=request.form.get("email", ""),
            birthdate=request.form.get("birthdate", ""),
        )
    except sales.PaymentError as exc:
        return redirect(url_for("card_detail", card_id=card_id, error=str(exc)))
    return redirect(url_for("card_detail", card_id=card_id))


@app.route("/cards/<int:card_id>/replace", methods=["POST"])
def card_replace(card_id):
    try:
        sales.replace_card(
            card_id,
            new_card_number=request.form.get("card_number", ""),
            deposit_amount=request.form.get("deposit_amount", type=float, default=0.0),
        )
    except sales.PaymentError as exc:
        return redirect(url_for("card_detail", card_id=card_id, error=str(exc)))
    return redirect(url_for("card_detail", card_id=card_id))


@app.route("/cards/<int:card_id>/recharge", methods=["POST"])
def card_recharge(card_id):
    try:
        sales.recharge_card(
            card_id, request.form.get("recharge_option_id", type=int, default=None),
            username=_current_username(),
            credit_amount=request.form.get("credit_amount", type=float, default=None),
        )
    except sales.PaymentError as exc:
        return redirect(url_for("card_detail", card_id=card_id, error=str(exc)))
    return redirect(url_for("card_detail", card_id=card_id))


@app.route("/cards/<int:card_id>/return", methods=["POST"])
def card_return(card_id):
    try:
        sales.return_card(
            card_id, force_forfeit_balance=request.form.get("force_forfeit_balance", default="") == "1"
        )
    except sales.PaymentError as exc:
        return redirect(url_for("card_detail", card_id=card_id, error=str(exc)))
    return redirect(url_for("cards_page"))


@app.route("/cards/<int:card_id>/delete", methods=["POST"])
def card_delete(card_id):
    search = request.form.get("q", "").strip()
    try:
        refund = sales.delete_card(card_id)
    except sales.PaymentError as exc:
        return redirect(url_for("cards_page", q=search or None, error=str(exc)))
    message = f"Картата №{card_id} е изтрита."
    if refund > 0:
        message += f" Върнете на клиента депозита от {refund:.2f} € в брой."
    return redirect(url_for("cards_page", q=search or None, message=message))


_HISTORY_KIND_LABELS = {
    "session_payment": "Солариум",
    "product_sale": "Продажба",
    "service_sale": "Услуга",
    "card_recharge": "Презареждане",
    "card_deposit_charge": "Депозит",
    "card_deposit_refund": "Връщане на депозит",
    "card_balance_forfeit": "Анулиран баланс",
    "stock_adjustment": "Наличност",  # deliveries and corrections
    "chip_card_cleared": "Нулиране на картата",
    "card_deleted": "Изтрита карта",
    "card_replaced": "Замяна на карта",
}


def _history_totals(rows):
    return {
        "cash_total": sum(r["cash_amount"] for r in rows),
        "card_total": sum(r["card_amount"] for r in rows),
        "virtual_total": sum(r["virtual_amount"] or 0 for r in rows),
    }


@app.route("/cards/<int:card_id>/print")
def card_print(card_id):
    card = sales.get_card(card_id)
    if card is None:
        abort(404)
    date_from = request.args.get("date_from") or None
    date_to = request.args.get("date_to") or None
    history = sales.card_history(card_id=card_id, date_from=date_from, date_to=date_to)
    header_lines = [f"Баркод карта №{card['id']}"]
    if card["card_number"]:
        header_lines.append(f"Номер: {card['card_number']}")
    if card["phone"]:
        header_lines.append(f"Телефон: {card['phone']}")
    return render_template(
        "card_print.html",
        title=card["name"] or f"Баркод карта №{card['id']}",
        header_lines=header_lines,
        note=None,
        kind_labels=_HISTORY_KIND_LABELS,
        history=history,
        totals=_history_totals(history),
        generated_at=datetime.now().strftime("%d.%m.%Y %H:%M"),
        date_from=date_from or "", date_to=date_to or "",
        filter_action=url_for("card_print", card_id=card_id),
        filter_hidden={},
    )


@app.route("/cards/chip/print")
def chip_card_print():
    client_number = request.args.get("client_number", type=int)
    studio_number = request.args.get("studio_number", type=int)
    if client_number is None or studio_number is None:
        abort(400)
    name = request.args.get("name", "")
    phone = request.args.get("phone", "")
    date_from = request.args.get("date_from") or None
    date_to = request.args.get("date_to") or None
    history = sales.card_history(
        chip_client_number=client_number, chip_studio_number=studio_number,
        date_from=date_from, date_to=date_to,
    )
    header_lines = [f"Чип карта №{client_number}", f"Студио №{studio_number}"]
    if phone:
        header_lines.append(f"Телефон: {phone}")
    return render_template(
        "card_print.html",
        title=name or f"Чип карта №{client_number}",
        header_lines=header_lines,
        note=(
            "Показана е само историята, записана в тази студио. Ако картата е била "
            "използвана и в други студиа от веригата, тези записи не са налични тук."
        ),
        date_from=date_from or "", date_to=date_to or "",
        filter_action=url_for("chip_card_print"),
        filter_hidden={
            "client_number": client_number, "studio_number": studio_number, "name": name, "phone": phone,
        },
        kind_labels=_HISTORY_KIND_LABELS,
        history=history,
        totals=_history_totals(history),
        generated_at=datetime.now().strftime("%d.%m.%Y %H:%M"),
    )


def _ics_escape(text):
    return text.replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;").replace("\n", "\\n")


def _build_birthdays_ics(clients):
    """One all-day, yearly-recurring VEVENT per client with a parseable
    birthdate ('YYYY-MM-DD', from the HTML date inputs - anything else is
    silently skipped rather than guessed at) - a standard .ics, importable
    into Google Calendar, Outlook, or Apple Calendar (each has its own
    "import calendar" option for a file like this). The RRULE is what
    makes it repeat every year; the specific year in the stored birthdate
    otherwise doesn't matter for that."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Solar Studio//Birthdays//BG"]
    now_stamp = datetime.now().strftime("%Y%m%dT%H%M%SZ")
    for client in clients:
        try:
            born = datetime.strptime(client["birthdate"], "%Y-%m-%d")
        except ValueError:
            continue
        name = client["name"] or f"Клиент №{client['number']}"
        lines += [
            "BEGIN:VEVENT",
            f"UID:birthday-{client['kind']}-{client['id']}@solarstudio",
            f"DTSTAMP:{now_stamp}",
            f"DTSTART;VALUE=DATE:{born.strftime('%Y%m%d')}",
            f"DTEND;VALUE=DATE:{(born + timedelta(days=1)).strftime('%Y%m%d')}",
            "RRULE:FREQ=YEARLY",
            f"SUMMARY:Рожден ден: {_ics_escape(name)}",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


@app.route("/clients")
def clients_page():
    min_last_visit = request.args.get("min_last_visit") or None
    studio_number = models.get_chip_studio_identity()["number"]
    return render_template(
        "clients.html",
        version=VERSION,
        nav_items=NAV_ITEMS,
        bottom_buttons=BOTTOM_BUTTONS,
        server_time=datetime.now().strftime("%H:%M:%S"),
        clients=sales.list_clients(studio_number, min_last_visit=min_last_visit),
        min_last_visit=min_last_visit or "",
        error=request.args.get("error"),
        message=request.args.get("message"),
    )


@app.route("/clients/export.ics")
def clients_export_ics():
    min_last_visit = request.args.get("min_last_visit") or None
    studio_number = models.get_chip_studio_identity()["number"]
    clients = sales.list_clients(studio_number, min_last_visit=min_last_visit, require_birthdate=True)
    return Response(
        _build_birthdays_ics(clients),
        mimetype="text/calendar",
        headers={"Content-Disposition": "attachment; filename=birthdays.ics"},
    )


@app.route("/info")
def app_info():
    """A deliberately unremarkable "about this app" page - what the
    Protocol bottom button actually opens on a normal click now (see
    BOTTOM_BUTTONS), so its real destination (the financial Protocol
    report, still gated by @auth.admin_required exactly as before) isn't
    advertised by the button's own label. This page itself is not
    access-gated: there's nothing sensitive on it, and gating it would
    itself be a tell (a 403 here would announce something's hidden).

    "Build date" is the running program's own file mtime - sys.executable
    for a packaged .exe (set the moment build_exe.bat produced it), or
    this source file's own mtime in dev mode - rather than a manually
    maintained constant, which is exactly the kind of thing that quietly
    goes stale by the second release."""
    build_path = Path(sys.executable) if getattr(sys, "frozen", False) else Path(__file__)
    try:
        build_date = datetime.fromtimestamp(build_path.stat().st_mtime).strftime("%d.%m.%Y %H:%M")
    except OSError:
        build_date = "—"
    return render_template(
        "info.html",
        version=VERSION,
        nav_items=NAV_ITEMS,
        bottom_buttons=BOTTOM_BUTTONS,
        server_time=datetime.now().strftime("%H:%M:%S"),
        build_date=build_date,
        studio_name=models.get_chip_studio_identity()["name"],
        db_path=str(db.DB_PATH),
    )


@app.route("/protocol")
def protocol():
    today = datetime.now().strftime("%Y-%m-%d")
    is_admin = auth.is_admin()
    # A regular user sees only today's protocol, full stop - the date
    # picker is hidden for them in the template, but the real restriction
    # has to live here too, since a date in the URL is just as easy to
    # type by hand as to pick from the calendar.
    date = (request.args.get("date") or today) if is_admin else today
    return render_template(
        "protocol.html",
        version=VERSION,
        nav_items=NAV_ITEMS,
        bottom_buttons=BOTTOM_BUTTONS,
        server_time=datetime.now().strftime("%H:%M:%S"),
        date=date,
        is_admin=is_admin,
        entries=sales.list_sales_log(date=date),
        summary=sales.sales_log_summary(date=date),
        kind_labels=_HISTORY_KIND_LABELS,
        today=today,
        error=request.args.get("error"),
    )


@app.route("/protocol/<int:entry_id>/void", methods=["POST"])
def protocol_void_entry(entry_id):
    date = request.form.get("date") or datetime.now().strftime("%Y-%m-%d")
    try:
        sales.void_sales_log_entry(entry_id, username=_current_username())
    except sales.PaymentError as exc:
        return redirect(url_for("protocol", date=date, error=str(exc)))
    return redirect(url_for("protocol", date=date))


@app.route("/protocol/print")
def protocol_print():
    today = datetime.now().strftime("%Y-%m-%d")
    date = (request.args.get("date") or today) if auth.is_admin() else today
    summary = sales.sales_log_summary(date=date)
    return render_template(
        "card_print.html",
        title=f"Дневен отчет — {date}",
        header_lines=[],
        note=None,
        kind_labels=_HISTORY_KIND_LABELS,
        history=sales.list_sales_log(date=date),
        totals=summary["totals"],
        generated_at=datetime.now().strftime("%d.%m.%Y %H:%M"),
    )


@app.route("/stats")
@auth.admin_required
def stats_page():
    date_to = request.args.get("date_to") or datetime.now().strftime("%Y-%m-%d")
    date_from = request.args.get("date_from") or (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    return render_template(
        "stats.html",
        version=VERSION,
        nav_items=NAV_ITEMS,
        bottom_buttons=BOTTOM_BUTTONS,
        server_time=datetime.now().strftime("%H:%M:%S"),
        metrics=stats.METRICS,
        breakdowns=stats.BREAKDOWNS,
        allowed_breakdowns={m["id"]: [b["id"] for b in stats.allowed_breakdowns(m["id"])] for m in stats.METRICS},
        split_by_bed_breakdowns={
            m["id"]: [b["id"] for b in stats.BREAKDOWNS if stats.supports_split_by_bed(m["id"], b["id"])]
            for m in stats.METRICS
        },
        date_from=date_from,
        date_to=date_to,
    )


@app.route("/api/stats/report")
@auth.admin_required
def api_stats_report():
    metric = request.args.get("metric", stats.METRICS[0]["id"])
    breakdown = request.args.get("breakdown", "none")
    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")
    split_by_bed = request.args.get("split_by_bed") == "1"
    if not date_from or not date_to:
        return jsonify({"error": "Моля, изберете период (начална и крайна дата)."}), 400
    try:
        return jsonify(stats.run_report(metric, breakdown, date_from, date_to, split_by_bed=split_by_bed))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/users")
@auth.admin_required
def users_page():
    return render_template(
        "users.html",
        version=VERSION,
        nav_items=NAV_ITEMS,
        bottom_buttons=BOTTOM_BUTTONS,
        server_time=datetime.now().strftime("%H:%M:%S"),
        users=auth.list_users(),
        no_admin_yet=not auth.any_active_admin_exists(),
        error=request.args.get("error"),
        message=request.args.get("message"),
    )


@app.route("/users", methods=["POST"])
@auth.admin_required
def users_create():
    try:
        auth.create_user(
            username=request.form.get("username", ""),
            password=request.form.get("password", ""),
            role=request.form.get("role", "user"),
        )
    except auth.AuthError as exc:
        return redirect(url_for("users_page", error=str(exc)))
    return redirect(url_for("users_page", message="Потребителят е добавен."))


@app.route("/users/<int:user_id>/update", methods=["POST"])
@auth.admin_required
def users_update(user_id):
    try:
        auth.update_user(
            user_id,
            username=request.form.get("username"),
            role=request.form.get("role"),
            new_password=request.form.get("new_password") or None,
            active=request.form.get("active", type=int, default=0),
        )
    except auth.AuthError as exc:
        return redirect(url_for("users_page", error=str(exc)))
    return redirect(url_for("users_page", message="Потребителят е обновен."))


@app.route("/users/<int:user_id>/delete", methods=["POST"])
@auth.admin_required
def users_delete(user_id):
    try:
        auth.delete_user(user_id)
    except auth.AuthError as exc:
        return redirect(url_for("users_page", error=str(exc)))
    return redirect(url_for("users_page", message="Потребителят е изтрит."))


CARD_SEARCH_LIMIT = 20


@app.route("/api/cards/search")
def search_cards():
    number = request.args.get("number", "").strip()
    if number:
        # A scanned barcode: that exact card or nothing, never a partial match.
        found = sales.find_card_by_number(number)
        usable = found and (found["status"] == "active" or request.args.get("include_returned"))
        cards = [sales.get_card(found["id"])] if usable else []
    else:
        # include_returned: as the Cards page lists them (the main screen's
        # scan fallback); the payment pickers only want active cards.
        search = request.args.get("q", "").strip()
        status = None if request.args.get("include_returned") else "active"
        cards = sales.list_cards(status=status, search=search, limit=CARD_SEARCH_LIMIT)
    results = [
        {
            "id": c["id"],
            # The card's number first, where a narrow field can't cut it off:
            # its barcode, or for a card without one (from the old program)
            # its own number, which is what's printed on it.
            "label": " · ".join(
                part for part in [c["card_number"] or f"№{c['id']}", c["name"], c["phone"]] if part
            ),
            "balance": c["balance"],
        }
        for c in cards
    ]
    return jsonify({"cards": results})


@app.route("/api/sessions/quote")
def quote_session():
    bed_id = request.args.get("bed_id", type=int)
    total_min = request.args.get("total_min", type=int, default=models.DEFAULT_SESSION_MINUTES)
    card_id = request.args.get("card_id", type=int)
    card_amount = request.args.get("card_amount", type=float, default=0.0)
    return jsonify(sales.quote_session_payment(bed_id, total_min, card_id, card_amount))


@app.route("/api/status")
def status():
    return jsonify(
        {
            "time": datetime.now().strftime("%H:%M:%S"),
            "beds": models.list_beds(),
        }
    )


def run_server(debug=DEBUG, open_browser=False):
    """Start the server. Shared by `python app.py` (dev workflow: debug
    mode, auto-reload) and run.py (the double-click launcher: no debug
    mode, no reloader, opens the browser once the server answers).

    Under the debug reloader there are two processes: a parent monitor
    (WERKZEUG_RUN_MAIN unset) and the child that actually serves requests
    (WERKZEUG_RUN_MAIN="true"). The backup scheduler and the browser-open
    both only run in the process that will actually stick around, so
    neither fires twice.
    """
    is_main_process = not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true"

    if is_main_process:
        db.start_backup_scheduler()

    if open_browser and is_main_process:
        _open_browser_when_ready(f"http://127.0.0.1:{PORT}/")

    app.run(debug=debug, use_reloader=debug, host="0.0.0.0", port=PORT)


def _open_browser_when_ready(url, timeout_seconds=15):
    def wait_and_open():
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(url, timeout=0.5)
                break
            except (OSError, urllib.error.URLError):
                time.sleep(0.25)  # server socket isn't listening yet - keep polling
        webbrowser.open(url)

    threading.Thread(target=wait_and_open, daemon=True).start()


if __name__ == "__main__":
    run_server(debug=DEBUG)
