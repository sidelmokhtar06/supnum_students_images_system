import hmac
import io
import os
import re
import time
import warnings
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from flask import (Flask, abort, flash, redirect, render_template, request,
                   send_file, send_from_directory, session, url_for)
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener
from werkzeug.middleware.proxy_fix import ProxyFix

from i18n import LANGS, TEXT

register_heif_opener()  # lets Pillow open iPhone HEIC photos

BASE_DIR = Path(__file__).parent
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
MATRICULE_RE = re.compile(r"^26\d{3,6}$")  # promo 2026: "26" + digits
MAX_SIDE = 1200  # px, photos are resized so the longest side fits
MAX_DISK = 450 * 1024 * 1024  # stop accepting photos before the server's disk is full
Image.MAX_IMAGE_PIXELS = 60_000_000  # bigger images are refused instead of eating all the memory
warnings.simplefilter("error", Image.DecompressionBombWarning)

# PRODUCTION=1 on the real server (HTTPS behind a proxy, e.g. PythonAnywhere): trust the proxy for the
# visitor's IP, send cookies over HTTPS only and tell browsers to always use HTTPS.
PRODUCTION = os.environ.get("PRODUCTION") == "1"

app = Flask(__name__)
app.secret_key = os.environ["SECRET_KEY"]
app.config.update(
    MAX_CONTENT_LENGTH=25 * 1024 * 1024,  # raw phone photos can be big; we shrink them
    SESSION_COOKIE_SAMESITE="Lax",  # blocks cross-site POSTs to admin actions
    SESSION_COOKIE_SECURE=PRODUCTION,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),  # admin is logged out after 8 hours
)
if PRODUCTION:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
if len(ADMIN_PASSWORD) < 10:
    print("WARNING: ADMIN_PASSWORD is short, use at least 10 characters.")

MAX_FAILS, LOCK_SECONDS = 5, 15 * 60
failed_logins = {}  # ip -> (count, first failure time); per process, reset on restart


@app.before_request
def same_origin_posts_only():
    # A form posted from another website is refused (extra protection on top of SameSite cookies).
    origin = request.headers.get("Origin")
    # X-Forwarded-Host covers proxies like the Cloudflare tunnel; browsers can't set it cross-site.
    allowed = {request.host, request.headers.get("X-Forwarded-Host")}
    if request.method == "POST" and origin and origin.split("://", 1)[-1] not in allowed:
        abort(403)


@app.after_request
def security_headers(response):
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
        "img-src 'self' blob: data:; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    if PRODUCTION:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    if request.path.startswith("/admin"):
        response.headers["Cache-Control"] = "no-store"  # don't keep admin pages/photos in shared browsers
    return response


def photos():
    return sorted(p.name for p in UPLOAD_DIR.iterdir() if p.is_file())


def require_admin():
    if not session.get("admin"):
        abort(redirect(url_for("login")))


def is_taken(matricule):
    return any(UPLOAD_DIR.glob(f"{matricule}.*"))


def lang():
    """Student page language: ?lang=, then the saved cookie, then the browser's language, else French."""
    choice = request.args.get("lang") or request.cookies.get("lang") or request.accept_languages.best_match(LANGS)
    return choice if choice in LANGS else "fr"


def t(key, **kw):
    return TEXT[lang()][key].format(**kw)


@app.after_request
def remember_lang(response):
    if request.args.get("lang") in LANGS:
        response.set_cookie("lang", request.args["lang"], max_age=60 * 60 * 24 * 365, samesite="Lax")
    return response


def check_matricule(matricule):
    """Return an error message, or None if the matricule can be used."""
    if not MATRICULE_RE.match(matricule):
        return t("err_invalid")
    if is_taken(matricule):
        return t("err_taken", m=matricule)
    return None


@app.route("/check/<matricule>")
def check(matricule):
    error = check_matricule(matricule)
    return {"ok": error is None, "error": error}


@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "POST":
        matricule = request.form.get("matricule", "").strip().upper()
        file = request.files.get("photo")
        error = check_matricule(matricule)
        if error:
            flash(error, "error")
        elif not file:
            flash(t("err_nophoto"), "error")
        elif sum(p.stat().st_size for p in UPLOAD_DIR.iterdir()) > MAX_DISK:
            flash(t("err_full"), "error")
        else:
            try:
                img = Image.open(file.stream)
                img.draft("RGB", (MAX_SIDE, MAX_SIDE))  # JPEGs are decoded at reduced size: fast, little memory
                img = ImageOps.exif_transpose(img)  # fix phone rotation
                img = img.convert("RGB")
                img.thumbnail((MAX_SIDE, MAX_SIDE))
            except Exception:
                flash(t("err_badimg"), "error")
                return redirect(url_for("index"))
            try:
                # "xb" fails if the file already exists, so two simultaneous uploads can't overwrite each other.
                with open(UPLOAD_DIR / f"{matricule}.jpg", "xb") as out:
                    img.save(out, "JPEG", quality=85)
            except FileExistsError:
                flash(t("err_taken", m=matricule), "error")
                return redirect(url_for("index"))
            flash(t("ok_saved", m=matricule), "ok")
        return redirect(url_for("index"))
    return render_template("index.html", lang=lang(), t=TEXT[lang()])


@app.route("/admin/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        ip = request.remote_addr
        count, since = failed_logins.get(ip, (0, time.time()))
        if time.time() - since > LOCK_SECONDS:
            count, since = 0, time.time()
        if count >= MAX_FAILS:
            flash("Trop d'essais. Réessaie dans 15 minutes.", "error")
        elif hmac.compare_digest(request.form.get("password", "").encode(), ADMIN_PASSWORD.encode()):
            failed_logins.pop(ip, None)
            session.clear()  # fresh session on login
            session.permanent = True
            session["admin"] = True
            return redirect(url_for("admin"))
        else:
            failed_logins[ip] = (count + 1, since)
            time.sleep(1)  # slows down password guessing
            flash("Mot de passe incorrect.", "error")
    return render_template("login.html")


@app.route("/admin/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/admin")
def admin():
    require_admin()
    items = [(n, (UPLOAD_DIR / n).stat().st_mtime) for n in photos()]
    items.sort(key=lambda it: it[1], reverse=True)  # newest first
    return render_template("admin.html", items=items, datetime=datetime)


@app.route("/admin/photo/<name>")
def photo(name):
    require_admin()
    return send_from_directory(UPLOAD_DIR, name, as_attachment="dl" in request.args)


def existing_photo(name):
    if name not in photos():
        abort(404)
    return UPLOAD_DIR / name


@app.post("/admin/delete")
def delete():
    require_admin()
    existing_photo(request.form["name"]).unlink()
    flash(f"{request.form['name']} supprimée.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/rename")
def rename():
    require_admin()
    src = existing_photo(request.form["name"])
    matricule = request.form.get("matricule", "").strip().upper()
    if not MATRICULE_RE.match(matricule):
        flash("Matricule invalide.", "error")
    elif is_taken(matricule):
        flash(f"Une photo existe déjà pour {matricule}.", "error")
    else:
        src.rename(UPLOAD_DIR / f"{matricule}{src.suffix}")
        flash(f"{src.stem} renommée en {matricule}.", "ok")
    return redirect(url_for("admin"))


@app.route("/admin/download-all")
def download_all():
    require_admin()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in photos():
            zf.write(UPLOAD_DIR / name, name)
    buf.seek(0)
    return send_file(buf, download_name="supnum_photos.zip", as_attachment=True)


@app.errorhandler(413)
def too_large(_):
    flash(t("err_toobig"), "error")
    return redirect(url_for("index"))


if __name__ == "__main__":
    app.run()
