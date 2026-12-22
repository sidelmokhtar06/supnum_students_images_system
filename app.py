import hmac
import io
import os
import re
import secrets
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
# Each level has its own folder: uploads/L1/, uploads/L3/ (+ originals/ inside: untouched photos, kept in case
# the white-background cut-out went wrong). A matricule is 5-8 digits starting with one of its level's prefixes.
LEVELS = {
    "L1": ("26",),                          # promo 2026
    "L3": ("24", "23", "22", "21", "20"),   # promo 2024, plus students who repeated a year
}
for _level in LEVELS:
    (UPLOAD_DIR / _level / "originals").mkdir(parents=True, exist_ok=True)
WHATSAPP = "22237360696"  # admin's WhatsApp (international format, no "+"): students whose matricule is taken write here
MAX_SIDE = 1200  # px, photos are resized so the longest side fits
MAX_DISK = 350 * 1024 * 1024  # photos only; the 512 MB account also holds ~100 MB of libraries
Image.MAX_IMAGE_PIXELS = 60_000_000  # bigger images are refused instead of eating all the memory
warnings.simplefilter("error", Image.DecompressionBombWarning)

# PRODUCTION=1 on the real server (HTTPS behind a proxy, e.g. PythonAnywhere): trust the proxy for the
# visitor's IP, send cookies over HTTPS only and tell browsers to always use HTTPS.
PRODUCTION = os.environ.get("PRODUCTION") == "1"

# Example values from the docs/chat: anyone could know them, so they're never accepted.
EXAMPLE_SECRETS = {
    "type-any-long-random-text-here-1234567890", "paste-a-long-random-string-here", "a-long-random-string",
    "any-long-random-text-1234567890abcdef", "change-me", "dev", "x",
}
EXAMPLE_PASSWORDS = {
    "your-strong-password", "the-password-your-colleagues-will-use", "choose-a-password",
    "choose-a-strong-password", "un-mot-de-passe-solide", "un-vrai-mot-de-passe", "mot-de-passe",
    "test-local-123", "admin", "change-me",
}


def load_secret_key():
    """SECRET_KEY signs the admin login cookie: whoever knows it can forge an admin session.
    A missing, short or example key is replaced by a random one kept on the server (never in git)."""
    key = os.environ.get("SECRET_KEY", "")
    if len(key) >= 32 and key not in EXAMPLE_SECRETS:
        return key
    path = BASE_DIR / ".secret_key"
    if not path.exists():
        path.write_text(secrets.token_hex(32))
        path.chmod(0o600)
    return path.read_text().strip()


app = Flask(__name__)
app.secret_key = load_secret_key()
app.config.update(
    MAX_CONTENT_LENGTH=25 * 1024 * 1024,  # raw phone photos can be big; we shrink them
    SESSION_COOKIE_SAMESITE="Lax",  # blocks cross-site POSTs to admin actions
    SESSION_COOKIE_SECURE=PRODUCTION,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),  # admin is logged out after 8 hours
)
if PRODUCTION:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
if PRODUCTION and (len(ADMIN_PASSWORD) < 12 or ADMIN_PASSWORD.lower() in EXAMPLE_PASSWORDS):
    raise RuntimeError("ADMIN_PASSWORD is too weak: use 12+ characters, not an example from the docs.")

MAX_FAILS, LOCK_SECONDS = 5, 15 * 60
failed_logins = {}  # ip -> (count, first failure time); per process, reset on restart

# Uploads per IP. Generous, because a whole classroom or campus Wi-Fi shares one public IP;
# enough to stop a script from filling the disk with fake photos.
MAX_UPLOADS, UPLOAD_WINDOW = 30, 10 * 60
recent_uploads = {}  # ip -> [timestamps]; per process, reset on restart


def too_many_uploads(ip):
    now = time.time()
    for other in [k for k, ts in recent_uploads.items() if now - ts[-1] > UPLOAD_WINDOW]:
        del recent_uploads[other]  # forget quiet IPs so the dict stays small
    stamps = [x for x in recent_uploads.get(ip, []) if now - x < UPLOAD_WINDOW]
    if len(stamps) >= MAX_UPLOADS:
        recent_uploads[ip] = stamps
        return True
    recent_uploads[ip] = stamps + [now]
    return False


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
        # cdn.jsdelivr.net + storage.googleapis.com: the MediaPipe model that whitens the background in the browser
        "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net 'wasm-unsafe-eval'; "
        "connect-src 'self' https://cdn.jsdelivr.net https://storage.googleapis.com; "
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


def to_jpeg(file):
    """Open an uploaded image, fix its rotation and shrink it. Raises if it isn't a valid image."""
    img = Image.open(file.stream)
    img.draft("RGB", (MAX_SIDE, MAX_SIDE))  # JPEGs are decoded at reduced size: fast, little memory
    img = ImageOps.exif_transpose(img).convert("RGB")  # fix phone rotation
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    return img


def move_old_photos():
    """Before levels existed, every photo was an L1 photo saved straight in uploads/. Move them into uploads/L1/."""
    for old, new in ((UPLOAD_DIR, UPLOAD_DIR / "L1"), (UPLOAD_DIR / "originals", UPLOAD_DIR / "L1" / "originals")):
        if not old.is_dir():
            continue
        for f in old.iterdir():
            if f.is_file() and not (new / f.name).exists():
                try:
                    f.rename(new / f.name)
                except FileNotFoundError:
                    pass  # another server process moved it first
    try:
        (UPLOAD_DIR / "originals").rmdir()
    except OSError:
        pass  # already gone, or not empty


move_old_photos()


def photos(level):
    return sorted(p.name for p in (UPLOAD_DIR / level).iterdir() if p.is_file())


def valid_level(level):
    if level not in LEVELS:
        abort(404)
    return level


def matches_level(matricule, level):
    return bool(re.fullmatch(r"\d{5,8}", matricule)) and matricule[:2] in LEVELS.get(level, ())


def require_admin():
    if not session.get("admin"):
        abort(redirect(url_for("login")))


def is_taken(matricule):
    """A matricule belongs to one student, so it is checked against every level."""
    return any(any((UPLOAD_DIR / level).glob(f"{matricule}.*")) for level in LEVELS)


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


def check_matricule(matricule, level):
    """Return an error message, or None if the matricule can be used for this level."""
    if level not in LEVELS:
        return t("err_level")
    if not matches_level(matricule, level):
        return TEXT[lang()]["js"]["lv"][level]["invalid"]
    if is_taken(matricule):
        return t("err_taken", m=matricule)
    return None


@app.route("/check/<matricule>")
def check(matricule):
    error = check_matricule(matricule, request.args.get("level"))
    return {"ok": error is None, "error": error, "taken": error is not None and is_taken(matricule)}


@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "POST":
        matricule = request.form.get("matricule", "").strip().upper()
        level = request.form.get("level")
        file = request.files.get("photo")
        error = check_matricule(matricule, level)
        back = redirect(url_for("index", level=level if level in LEVELS else None))
        if too_many_uploads(request.remote_addr):
            flash(t("err_slow"), "error")
        elif error:
            flash(error, "error")
            if is_taken(matricule):
                flash(matricule, "taken")  # shows the WhatsApp button
        elif not file:
            flash(t("err_nophoto"), "error")
        elif sum(p.stat().st_size for p in UPLOAD_DIR.rglob("*") if p.is_file()) > MAX_DISK:
            flash(t("err_full"), "error")
        else:
            try:
                img = to_jpeg(file)
            except Exception:
                flash(t("err_badimg"), "error")
                return back
            try:
                # "xb" fails if the file already exists, so two simultaneous uploads can't overwrite each other.
                with open(UPLOAD_DIR / level / f"{matricule}.jpg", "xb") as out:
                    img.save(out, "JPEG", quality=85)
            except FileExistsError:
                flash(t("err_taken", m=matricule), "error")
                flash(matricule, "taken")
                return back
            original = request.files.get("original")  # sent when the browser whitened the background
            if original:
                try:
                    to_jpeg(original).save(UPLOAD_DIR / level / "originals" / f"{matricule}.jpg", "JPEG", quality=85)
                except Exception:
                    pass  # the white-background photo is what matters
            flash(t("ok_saved", m=matricule), "ok")
        return back
    level = request.args.get("level")  # a link like /?level=L3 pre-selects the level
    return render_template("index.html", lang=lang(), t=TEXT[lang()], levels=LEVELS,
                           level=level if level in LEVELS else None, whatsapp=WHATSAPP)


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
    level = request.args.get("level", "L1")
    level = level if level in LEVELS else "L1"
    folder = UPLOAD_DIR / level
    items = [(n, (folder / n).stat().st_mtime) for n in photos(level)]
    items.sort(key=lambda it: it[1], reverse=True)  # newest first
    originals = {p.name for p in (folder / "originals").iterdir()}
    counts = {lv: len(photos(lv)) for lv in LEVELS}
    return render_template("admin.html", items=items, originals=originals, datetime=datetime,
                           level=level, counts=counts)


@app.route("/admin/photo/<level>/<name>")
def photo(level, name):
    require_admin()
    existing_photo(level, name)
    return send_from_directory(UPLOAD_DIR / level, name, as_attachment="dl" in request.args)


@app.route("/admin/original/<level>/<name>")
def original(level, name):
    require_admin()
    existing_photo(level, name)
    return send_from_directory(UPLOAD_DIR / level / "originals", name)


def existing_photo(level, name):
    if name not in photos(valid_level(level)):
        abort(404)
    return UPLOAD_DIR / level / name


@app.post("/admin/delete")
def delete():
    require_admin()
    level, name = request.form["level"], request.form["name"]
    existing_photo(level, name).unlink()
    (UPLOAD_DIR / level / "originals" / name).unlink(missing_ok=True)
    flash(f"{name} ({level}) supprimée.", "ok")
    return redirect(url_for("admin", level=level))


@app.post("/admin/rename")
def rename():
    require_admin()
    level = request.form["level"]
    src = existing_photo(level, request.form["name"])
    matricule = request.form.get("matricule", "").strip().upper()
    if not matches_level(matricule, level):
        flash(f"Matricule invalide pour {level} (doit commencer par {' / '.join(LEVELS[level])}).", "error")
    elif is_taken(matricule):
        flash(f"Une photo existe déjà pour {matricule}.", "error")
    else:
        src.rename(src.with_name(f"{matricule}{src.suffix}"))
        old_original = UPLOAD_DIR / level / "originals" / src.name
        if old_original.exists():
            old_original.rename(old_original.with_name(f"{matricule}{src.suffix}"))
        flash(f"{src.stem} renommée en {matricule}.", "ok")
    return redirect(url_for("admin", level=level))


@app.route("/admin/download-all/<level>")
def download_all(level):
    require_admin()
    folder = UPLOAD_DIR / valid_level(level)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in photos(level):
            zf.write(folder / name, name)
            if (folder / "originals" / name).exists():
                zf.write(folder / "originals" / name, f"originals/{name}")
    buf.seek(0)
    return send_file(buf, download_name=f"supnum_photos_{level}.zip", as_attachment=True)


@app.errorhandler(413)
def too_large(_):
    flash(t("err_toobig"), "error")
    return redirect(url_for("index"))


if __name__ == "__main__":
    app.run()
