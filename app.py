import os
import ssl
import re
import requests
import tempfile
from functools import wraps
from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    session,
    flash,
    jsonify,
    send_file,
)
from werkzeug.utils import secure_filename
import openpyxl
from models import db, Member, DOMAINS, DAYS, TIME_SLOTS, default_timetable
from ocr_parser import parse_timetable

# ─── Configuration ────────────────────────────────────────────────────────────
BASE_DIR = os.path.abspath(os.path.dirname(__file__))

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "mdc_leisure_secret_2024")

# Use DATABASE_URL env var (PostgreSQL on Vercel), fallback to SQLite locally
database_url = os.environ.get("DATABASE_URL", f"sqlite:///{os.path.join(BASE_DIR, 'site.db')}")

# Fix driver for Vercel: use pg8000 (pure-Python) instead of psycopg2
if database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql+pg8000://", 1)
elif database_url.startswith("postgresql://") and "+pg8000" not in database_url:
    database_url = database_url.replace("postgresql://", "postgresql+pg8000://", 1)

# Strip sslmode query param — pg8000 doesn't support it (uses ssl_context instead)
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
parsed_url = urlparse(database_url)
qs = parse_qs(parsed_url.query)
qs.pop("sslmode", None)
clean_query = urlencode(qs, doseq=True)
database_url = urlunparse(parsed_url._replace(query=clean_query))

# Debug: Print masked connection info to Vercel logs
try:
    parsed = urlparse(database_url)
    print(f"[DB Debug] Connecting to Host: {parsed.hostname}")
    print(f"[DB Debug] User: {parsed.username}")
    print(f"[DB Debug] Port: {parsed.port}")
    print(f"[DB Debug] Driver: pg8000")
except Exception as e:
    print(f"[DB Debug] Could not parse URL: {e}")

app.config["SQLALCHEMY_DATABASE_URI"] = database_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# Database engine options for serverless:
#   - NullPool: don't keep connections open between requests (serverless has no persistent process)
#   - connect_args ssl_context: pg8000 needs ssl_context for SSL, NOT sslmode query param
from sqlalchemy.pool import NullPool
engine_options = {"poolclass": NullPool}
if "pg8000" in database_url:
    engine_options["connect_args"] = {"ssl_context": ssl.create_default_context()}
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = engine_options

ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "nitish")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "boss")

EB_POSITIONS = [
    "President",
    "Vice-President",
    "Technical Head",
    "Creative Head",
    "Secretary",
    "Head of Operations",
]

db.init_app(app)

# Removed global db.create_all() here to avoid Vercel context errors.
# The database tables are created in wsgi.py on serverless cold starts.

# ─── Helpers ──────────────────────────────────────────────────────────────────

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("admin_logged_in"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


# ─── Auth Routes ──────────────────────────────────────────────────────────────

@app.route("/", methods=["GET"])
def index():
    if session.get("admin_logged_in"):
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("admin_logged_in"):
        return redirect(url_for("dashboard"))
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        if username == ADMIN_USERNAME and password == ADMIN_PASSWORD:
            session["admin_logged_in"] = True
            return redirect(url_for("dashboard"))
        error = "Invalid credentials. Please try again."
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ─── Dashboard ────────────────────────────────────────────────────────────────

@app.route("/dashboard")
@login_required
def dashboard():
    total = Member.query.count()
    domain_stats = {}
    domain_members = {}
    for domain in DOMAINS:
        members_in_domain = Member.query.filter_by(domain=domain).order_by(Member.name).all()
        domain_stats[domain] = len(members_in_domain)
        domain_members[domain] = [{"name": m.name, "position": m.position} for m in members_in_domain]
    all_members = Member.query.order_by(Member.domain, Member.name).all()
    return render_template("dashboard.html", total=total, domain_stats=domain_stats,
                           domain_members=domain_members, domains=DOMAINS, members=all_members)


# ─── Members ──────────────────────────────────────────────────────────────────

@app.route("/members")
@login_required
def members():
    all_members = Member.query.order_by(Member.domain, Member.name).all()
    return render_template("members.html", members=all_members, domains=DOMAINS)


# ─── Download Excel Sheet ─────────────────────────────────────────────────────

EXCEL_FILE = os.path.join(BASE_DIR, "members.xlsx")

@app.route("/download_excel")
@login_required
def download_excel():
    """Download members.xlsx (replaces Windows-only os.startfile for cloud deploy)."""
    if not os.path.exists(EXCEL_FILE):
        flash("members.xlsx not found.", "error")
        return redirect(url_for("members"))
    return send_file(
        EXCEL_FILE,
        as_attachment=True,
        download_name="members.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


# ─── Edit / Delete Member ─────────────────────────────────────────────────────

@app.route("/member/<int:member_id>/delete", methods=["POST"])
@login_required
def delete_member(member_id):
    member = Member.query.get_or_404(member_id)
    db.session.delete(member)
    db.session.commit()
    flash(f"Member '{member.name}' deleted.", "success")
    return redirect(url_for("members"))


@app.route("/member/<int:member_id>/edit", methods=["GET", "POST"])
@login_required
def edit_member(member_id):
    member = Member.query.get_or_404(member_id)

    if request.method == "POST":
        name     = request.form.get("name", "").strip()
        reg_no   = request.form.get("reg_no", "").strip()
        email    = request.form.get("email", "").strip()
        phone    = request.form.get("phone", "").strip()
        domain   = request.form.get("domain", "").strip()
        position = request.form.get("position", "").strip()

        if not all([name, reg_no, email, phone, domain, position]):
            flash("All fields are required.", "error")
            return render_template("edit_member.html", member=member, domains=DOMAINS)

        if domain not in DOMAINS:
            flash("Invalid domain selected.", "error")
            return render_template("edit_member.html", member=member, domains=DOMAINS)

        allowed_positions = EB_POSITIONS if domain == "EB" else ["Lead", "Member"]
        if position not in allowed_positions:
            flash(f"Invalid position for domain '{domain}'.", "error")
            return render_template("edit_member.html", member=member, domains=DOMAINS)

        if not re.match(r'^[^@]+@(gitam\.in|student\.gitam\.edu)$', email, re.IGNORECASE):
            flash("Email must be @gitam.in or @student.gitam.edu only.", "error")
            return render_template("edit_member.html", member=member, domains=DOMAINS)

        if not re.match(r'^\d{10}$', phone):
            flash("Phone number must be exactly 10 digits with no spaces.", "error")
            return render_template("edit_member.html", member=member, domains=DOMAINS)

        existing = Member.query.filter_by(reg_no=reg_no).first()
        if existing and existing.id != member_id:
            flash("Another member already has this registration number.", "error")
            return render_template("edit_member.html", member=member, domains=DOMAINS)

        member.name     = name
        member.reg_no   = reg_no
        member.email    = email
        member.phone    = phone
        member.domain   = domain
        member.position = position

        db.session.commit()
        flash(f"Member '{name}' updated successfully!", "success")
        return redirect(url_for("members"))

    return render_template("edit_member.html", member=member, domains=DOMAINS)


# ─── Google Drive Download ────────────────────────────────────────────────────

def download_drive_image(share_link):
    """
    Downloads an image from a Google Drive share link to a temporary file.
    Returns the temp file path, or None if failed.
    """
    if not share_link:
        return None

    match = re.search(r"/file/d/([a-zA-Z0-9_-]+)", share_link)
    if not match:
        match = re.search(r"id=([a-zA-Z0-9_-]+)", share_link)
    if not match:
        return None

    file_id = match.group(1)
    download_url = f"https://drive.google.com/uc?export=download&id={file_id}"

    try:
        response = requests.get(download_url, stream=True, timeout=30)
        response.raise_for_status()

        fd, temp_path = tempfile.mkstemp(suffix=".png")
        with os.fdopen(fd, "wb") as f:
            for chunk in response.iter_content(chunk_size=8192):
                f.write(chunk)
        return temp_path
    except Exception as e:
        print(f"[Drive] Error downloading image: {e}")
        return None


# ─── Excel Sync ───────────────────────────────────────────────────────────────

LAST_EXCEL_MTIME = 0

@app.before_request
def sync_excel_data():
    """Auto-syncs members.xlsx → DB whenever the file changes (local dev only)."""
    global LAST_EXCEL_MTIME
    if not os.path.exists(EXCEL_FILE):
        return

    try:
        current_mtime = os.path.getmtime(EXCEL_FILE)
    except OSError:
        return

    if current_mtime <= LAST_EXCEL_MTIME:
        return

    try:
        wb = openpyxl.load_workbook(EXCEL_FILE, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if len(rows) > 1:
            raw_headers = [str(h).strip().lower() if h else "" for h in rows[0]]

            def get_col(row_vals, col_name):
                try:
                    idx = raw_headers.index(col_name)
                    v = row_vals[idx]
                    return str(v).strip() if v is not None else ""
                except (ValueError, IndexError):
                    return ""

            synced_reg_nos = set()
            for row_vals in rows[1:]:
                if all((v is None or str(v).strip() == "") for v in row_vals):
                    continue

                reg_no = get_col(row_vals, "reg_no")
                if not reg_no:
                    continue

                synced_reg_nos.add(reg_no)

                name                 = get_col(row_vals, "name")
                email                = get_col(row_vals, "email")
                phone                = get_col(row_vals, "phone")
                domain               = get_col(row_vals, "domain")
                position             = get_col(row_vals, "position")
                timetable_drive_link = get_col(row_vals, "timetable_drive_link")

                member = Member.query.filter_by(reg_no=reg_no).first()
                needs_ocr = False

                if not member:
                    member = Member(
                        reg_no=reg_no,
                        name=name or "Unknown",
                        email=email or "",
                        phone=phone or "",
                        domain=domain or (DOMAINS[0] if DOMAINS else ""),
                        position=position or "Member",
                        timetable_drive_link=timetable_drive_link or None,
                    )
                    member.timetable = default_timetable()
                    db.session.add(member)
                    needs_ocr = bool(timetable_drive_link)
                else:
                    if name:     member.name = name
                    if email:    member.email = email
                    if phone:    member.phone = phone
                    if domain:   member.domain = domain
                    if position: member.position = position

                    # Re-run OCR only when the Drive link changes
                    if timetable_drive_link and timetable_drive_link != member.timetable_drive_link:
                        member.timetable_drive_link = timetable_drive_link
                        needs_ocr = True

                if needs_ocr:
                    print(f"[OCR] Downloading timetable for {reg_no}...")
                    temp_img = download_drive_image(timetable_drive_link)
                    if temp_img:
                        try:
                            new_timetable = parse_timetable(temp_img)
                            if new_timetable:
                                member.timetable = new_timetable
                            print(f"[OCR] Done for {reg_no}")
                        except Exception as e:
                            print(f"[OCR] Failed for {reg_no}: {e}")
                        finally:
                            try:
                                os.remove(temp_img)
                            except OSError:
                                pass
                    else:
                        print(f"[OCR] Could not download image for {reg_no} — check Drive sharing settings")

            db.session.commit()
    except Exception as e:
        print(f"[Excel sync] Error: {e}")

    LAST_EXCEL_MTIME = current_mtime


# ─── Timetable Editor ─────────────────────────────────────────────────────────

@app.route("/member/<int:member_id>/timetable")
@login_required
def member_timetable(member_id):
    member = Member.query.get_or_404(member_id)
    return render_template(
        "edit_timetable.html",
        member=member,
        timetable=member.timetable,
        days=DAYS,
        slots=TIME_SLOTS,
    )


@app.route("/member/<int:member_id>/save_timetable", methods=["POST"])
@login_required
def save_timetable(member_id):
    member = Member.query.get_or_404(member_id)
    data = request.get_json()
    if not data or "timetable" not in data:
        return jsonify({"success": False, "error": "No timetable data received."}), 400
    member.timetable = data["timetable"]
    db.session.commit()
    flash(f"Timetable for '{member.name}' updated successfully!", "success")
    return jsonify({"success": True, "redirect": url_for("members")})


# ─── Leisure Finder ───────────────────────────────────────────────────────────

@app.route("/finder")
@login_required
def finder():
    return render_template("finder.html", domains=DOMAINS, days=DAYS)


@app.route("/api/find_slots", methods=["POST"])
@login_required
def find_slots():
    data = request.get_json()
    group = data.get("group", "all")
    day   = data.get("day", "Monday")

    if day not in DAYS:
        return jsonify({"error": "Invalid day"}), 400

    if group == "all":
        group_members = Member.query.all()
    else:
        group_members = Member.query.filter_by(domain=group).all()

    if not group_members:
        return jsonify({"case": "no_members", "message": "No members found in this group."})

    total = len(group_members)

    slot_free_members = {}
    for slot in TIME_SLOTS:
        free = []
        for m in group_members:
            status = m.timetable.get(day, {}).get(slot, "Free")
            if status == "Free":
                free.append({"id": m.id, "name": m.name, "domain": m.domain})
        slot_free_members[slot] = free

    common_slots = [
        slot for slot, free_list in slot_free_members.items()
        if len(free_list) == total
    ]

    if common_slots:
        return jsonify({
            "case": "A",
            "total_members": total,
            "common_slots": common_slots,
            "slot_details": {s: slot_free_members[s] for s in common_slots},
        })

    best_slot  = max(slot_free_members, key=lambda s: len(slot_free_members[s]))
    best_count = len(slot_free_members[best_slot])

    if best_count == 0:
        return jsonify({
            "case": "none",
            "message": "No members are free on this day.",
            "total_members": total,
        })

    sorted_slots = sorted(slot_free_members.items(), key=lambda x: -len(x[1]))
    top_slots = [
        {"slot": s, "count": len(fl), "members": fl}
        for s, fl in sorted_slots
        if len(fl) > 0
    ][:5]

    return jsonify({
        "case": "B",
        "total_members": total,
        "best_slot": best_slot,
        "best_count": best_count,
        "best_members": slot_free_members[best_slot],
        "top_slots": top_slots,
    })


# ─── Entry Point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app.run(debug=True)
