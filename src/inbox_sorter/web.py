"""A small web UI for editing rules and looking at statistics."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import logging
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from flask import (
    Flask, Response, abort, flash, redirect, render_template, request, session, url_for,
)

from . import db, settings as app_settings
from .config import Config
from .db import Store
from .sorter import ARCHIVE_NAME, CC_NAME, NEXTWEEK_NAME, NOREPLIES_NAME, NO_REPLY_WINDOW_DAYS, TOMORROW_NAME, utc_iso

log = logging.getLogger(__name__)

PERIODS = (7, 30, 90)
FILED = (db.MOVED, db.TRASHED, db.ARCHIVED, db.AUTO_SORTED, db.CC_SORTED, db.AUTO_REPLY, db.AI_SORTED)
UNKNOWN_LABELS = {
    "strict": "Strict: only people you've written to stay in the inbox (Sanebox's default)",
    "bulk": "Bulk only: newsletters and mailing lists are moved, other strangers stay",
    "off": "Off: mail from unknown senders always stays in the inbox",
}


def daily_series(counts: dict[str, int], days: int) -> list[dict]:
    today = dt.datetime.now(dt.timezone.utc).date()
    series = []
    for offset in range(days - 1, -1, -1):
        day = today - dt.timedelta(days=offset)
        series.append({"day": day.isoformat(), "label": day.strftime("%d %b"), "n": counts.get(day.isoformat(), 0)})
    return series


def _secret_key(data_dir: Path) -> bytes:
    """A signing key for login cookies, kept in the data folder so logins survive restarts."""
    path = data_dir / "web-secret.key"
    try:
        key = path.read_bytes()
        if len(key) >= 32:
            return key
    except OSError:
        pass
    key = secrets.token_bytes(32)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(key)
        path.chmod(0o600)
    except OSError:
        log.warning("Could not save the web UI key; you'll be logged out on restart")
    return key


PASSWORD_FILE = "web-password"


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def check_hash(password: str, stored: str) -> bool:
    try:
        scheme, salt, digest = stored.strip().split("$")
        if scheme != "scrypt":
            return False
        actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
        return hmac.compare_digest(actual.hex(), digest)
    except (ValueError, TypeError):
        return False


def stored_password_hash(data_dir: Path) -> str | None:
    """A password set with `inbox-sorter set-password` overrides the one in .env."""
    try:
        value = (data_dir / PASSWORD_FILE).read_text().strip()
        return value or None
    except OSError:
        return None


def _safe_next(target: str | None) -> str:
    # Only redirect to a path on this site after login.
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return "/"


def create_app(config: Config, store: Store) -> Flask:
    app = Flask(__name__)
    app.secret_key = _secret_key(config.data_dir)
    app.config.update(
        # A unique name, so another web app on the same Pi can't overwrite our cookie.
        SESSION_COOKIE_NAME="inbox_sorter_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=dt.timedelta(days=30),
    )
    web = config.web
    names = [a.name for a in config.accounts]

    def password_required() -> bool:
        return bool(web.password or stored_password_hash(config.data_dir))

    def password_ok(password: str) -> bool:
        stored = stored_password_hash(config.data_dir)
        if stored:
            return check_hash(password, stored)
        return bool(web.password) and hmac.compare_digest(password.encode(), web.password.encode())

    def csrf_token() -> str:
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(24)
        return session["csrf"]

    app.jinja_env.globals["csrf_token"] = csrf_token

    @app.template_filter("local")
    def local_time(value: str | None) -> str:
        """Show a stored UTC time in the Pi's time zone (TZ)."""
        if not value:
            return ""
        try:
            when = dt.datetime.fromisoformat(value.replace(" ", "T"))
        except ValueError:
            return value
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt.timezone.utc)
        return when.astimezone(app_settings.local_zone()).strftime("%a %d %b %H:%M")

    @app.before_request
    def guard() -> Response | None:
        if request.path == "/healthz" or request.path.startswith("/static/"):
            return None
        if request.method == "POST" and request.endpoint != "login":
            # Block cross-site form posts: the form must carry our token, or the
            # browser must say the form came from this site.
            token = request.form.get("csrf", "")
            token_ok = bool(session.get("csrf")) and hmac.compare_digest(token, session["csrf"])
            source = request.headers.get("Origin") or request.headers.get("Referer")
            origin_ok = bool(source) and urlsplit(source).netloc == request.host
            if not (token_ok or origin_ok):
                abort(403)
        if password_required() and request.endpoint != "login" and not session.get("user"):
            return redirect(url_for("login", next=request.full_path.rstrip("?")))
        return None

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if not password_required():
            return redirect("/")
        error = None
        if request.method == "POST":
            user = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            ok_user = hmac.compare_digest(user.lower().encode(), web.username.lower().encode())
            ok_pw = password_ok(password) or password_ok(password.strip())
            if ok_user and ok_pw:
                session.clear()
                session.permanent = True
                session["user"] = user
                log.info("Web UI login from %s", request.remote_addr)
                return redirect(_safe_next(request.form.get("next")))
            log.warning(
                "Web UI login failed from %s: %s", request.remote_addr,
                "wrong password" if ok_user else f"unknown user {user!r} (expected {web.username!r})",
            )
            time.sleep(1)  # slow down password guessing
            error = "Wrong username or password."
        return render_template(
            "login.html", error=error, next=request.values.get("next", "/"),
            username=request.form.get("username", web.username),
        )

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    def current_account() -> str:
        name = request.values.get("account") or names[0]
        if name not in names:
            abort(404)
        return name

    @app.context_processor
    def globals_() -> dict:
        return {"accounts": names, "dry_run": config.dry_run}

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/")
    def dashboard():
        account = current_account()
        days = request.args.get("days", 30, type=int)
        if days not in PERIODS:
            days = 30
        totals = store.action_totals(account, days)
        filed = sum(totals.get(a, 0) for a in (db.MOVED, db.TRASHED, db.CC_SORTED, db.AUTO_REPLY, db.AI_SORTED))
        moved_back = totals.get(db.MOVED_BACK, 0)
        series = daily_series(store.daily_counts(account, days, FILED), days)
        folders = store.folder_counts(account, days, FILED)
        rule_counts = store.rule_counts(account)
        return render_template(
            "dashboard.html",
            account=account,
            days=days,
            periods=PERIODS,
            filed=filed,
            moved_back=moved_back,
            accuracy=(1 - moved_back / filed) if filed else None,
            learned=totals.get(db.LEARNED, 0),
            auto_sorted=totals.get(db.AUTO_SORTED, 0),
            ai_sorted=totals.get(db.AI_SORTED, 0),
            ai_guesses=totals.get(db.AI_GUESS, 0),
            archived=totals.get(db.ARCHIVED, 0),
            unsubscribed=totals.get(db.UNSUBSCRIBED, 0),
            series=series,
            series_max=max([s["n"] for s in series] + [1]),
            folders=folders,
            folders_max=max([n for _, n in folders] + [1]),
            top_senders=store.top_senders(account, days, FILED),
            rule_counts=rule_counts,
            rule_total=sum(rule_counts.values()),
        )

    @app.get("/rules")
    def rules():
        account = current_account()
        folder = request.args.get("folder") or None
        q = (request.args.get("q") or "").strip() or None
        folders, blackhole = store.get_account_folders(account)
        items = store.list_rules(account, folder, q)
        return render_template(
            "rules.html",
            account=account,
            folder=folder,
            q=q or "",
            rules=items,
            folders=folders or [config.account(account).inbox],
            blackhole=blackhole,
            trash=config.account(account).trash_folder,
            unknown_mode=store.get_setting(account, "unknown_senders") or config.account(account).unknown_senders,
            unknown_labels=UNKNOWN_LABELS,
            contacts=store.contact_count(account),
        )

    @app.post("/rules")
    def rules_post():
        account = current_account()
        allowed, _ = store.get_account_folders(account)
        action = request.form.get("action")
        kind = request.form.get("kind")
        value = (request.form.get("value") or "").strip().lower().lstrip("@")
        folder = request.form.get("folder")
        if kind == "subject":
            value = (request.form.get("value") or "").strip().lower()
        if kind not in ("sender", "domain", "subject") or not value:
            flash("Enter a sender address, a domain or subject text.", "error")
        elif kind == "subject" and len(value) < 3:
            flash("Subject text needs at least 3 characters, or it would match too much.", "error")
        elif kind == "sender" and "@" not in value:
            flash(f"{value!r} is not an email address. Use a domain rule for whole domains.", "error")
        elif action in ("add", "update"):
            if folder not in allowed:
                flash(f"{folder} can't be used: only the inbox and folders starting with @.", "error")
                return redirect(url_for("rules", account=account))
            store.set_rule(account, kind, value, folder, "manual")
            label = f'Subject containing "{value}"' if kind == "subject" else f"{kind.capitalize()} {value}"
            flash(f"{label} now goes to {folder}.", "ok")
        elif action == "delete":
            if store.delete_rule(account, kind, value):
                flash(f"Removed the rule for {value}.", "ok")
        else:
            abort(400)
        back = {k: v for k, v in (("folder", request.form.get("f")), ("q", request.form.get("q"))) if v}
        return redirect(url_for("rules", account=account, **back))

    @app.get("/archive")
    def archive():
        account = current_account()
        folders, blackhole = store.get_account_folders(account)
        inbox = config.account(account).inbox
        expiry = store.folder_expiry(account)
        rows = [{"folder": f, "days": expiry.get(f)} for f in folders if f != inbox]
        return render_template(
            "archive.html", account=account, rows=rows,
            archive=store.get_archive_folder(account), archive_name=ARCHIVE_NAME,
        )

    @app.post("/archive")
    def archive_post():
        account = current_account()
        folders, _ = store.get_account_folders(account)
        folder = request.form.get("folder", "")
        raw = (request.form.get("days") or "").strip()
        if folder not in folders or folder == config.account(account).inbox:
            flash(f"{folder} can't expire: only @-folders can.", "error")
        elif not raw:
            store.set_folder_expiry(account, folder, None)
            flash(f"Mail in {folder} no longer expires.", "ok")
        elif not raw.isdigit() or not 1 <= int(raw) <= 36500:
            flash("Enter a number of days between 1 and 36500, or leave it empty for never.", "error")
        else:
            store.set_folder_expiry(account, folder, int(raw))
            flash(f"Mail in {folder} older than {int(raw)} days will move to the archive.", "ok")
        return redirect(url_for("archive", account=account))

    @app.post("/settings/unknown")
    def unknown_post():
        account = current_account()
        mode = request.form.get("mode")
        if mode not in UNKNOWN_LABELS:
            abort(400)
        store.set_setting(account, "unknown_senders", mode)
        flash(f"Unknown senders: {UNKNOWN_LABELS[mode].split(':')[0].lower()}.", "ok")
        return redirect(url_for("rules", account=account))

    @app.get("/settings")
    def settings_page():
        account = current_account()
        rows = [{"s": s, "value": app_settings.get(store, account, s.key)} for s in app_settings.SETTINGS]
        found = set(filter(None, (store.get_setting(account, "special_folders") or "").split(",")))
        custom = sorted(f for f in found if f not in (CC_NAME, NOREPLIES_NAME, TOMORROW_NAME, NEXTWEEK_NAME))
        from .classifier import MIN_CLASS_SAMPLES, MIN_TOTAL_SAMPLES
        counts = store.ai_sample_counts(account)
        trained = {f: n for f, n in counts.items() if n >= MIN_CLASS_SAMPLES}
        return render_template(
            "settings.html", account=account, rows=rows, zone=str(app_settings.local_zone()),
            ai_counts=counts, ai_ready=len(trained) >= 2 and sum(trained.values()) >= MIN_TOTAL_SAMPLES,
            ai_min=MIN_CLASS_SAMPLES, ollama_url=config.ai.ollama_url, ollama_model=config.ai.ollama_model,
            special=[(n, n in found) for n in (CC_NAME, NOREPLIES_NAME, TOMORROW_NAME, NEXTWEEK_NAME, *custom)],
        )

    @app.post("/settings")
    def settings_post():
        account = current_account()
        errors = []
        for s in app_settings.SETTINGS:
            try:
                if s.kind == "bool":
                    # A checkbox sends a hidden "0" followed by "1" when ticked.
                    raw = "1" if "1" in request.form.getlist(s.key) else "0"
                else:
                    raw = request.form.get(s.key)
                store.set_setting(account, s.key, app_settings.parse(s.key, raw))
            except ValueError as exc:
                errors.append(str(exc))
        for e in errors:
            flash(e, "error")
        if not errors:
            flash("Settings saved. They apply from the next check of your mail.", "ok")
        return redirect(url_for("settings_page", account=account))

    @app.post("/settings/ai-reset")
    def ai_reset():
        account = current_account()
        store.clear_ai_samples(account)
        flash("The AI model starts over: it reads examples from your folders again over the next few minutes.", "ok")
        return redirect(url_for("settings_page", account=account))

    @app.get("/snoozed")
    def snoozed():
        account = current_account()
        return render_template("snoozed.html", account=account, items=store.list_snoozed(account))

    @app.get("/noreplies")
    def noreplies():
        account = current_account()
        now = dt.datetime.now(dt.timezone.utc)
        days = app_settings.get(store, account, "no_reply_days")
        items = store.awaiting_reply(
            account, utc_iso(now - dt.timedelta(days=days)), utc_iso(now - dt.timedelta(days=NO_REPLY_WINDOW_DAYS))
        )
        return render_template(
            "noreplies.html", account=account, items=items, days=days, window=NO_REPLY_WINDOW_DAYS,
        )

    @app.get("/deepclean")
    def deepclean():
        account = current_account()
        folders, blackhole = store.get_account_folders(account)
        inbox = config.account(account).inbox
        jobs = store.recent_jobs(account, 10)
        return render_template(
            "deepclean.html", account=account, rows=store.deepclean(account),
            scanned_at=store.get_setting(account, "deepclean_at"),
            folders=[f for f in folders if f != inbox], blackhole=blackhole, jobs=jobs,
            busy=any(j["status"] == "queued" for j in jobs),
        )

    @app.post("/deepclean")
    def deepclean_post():
        account = current_account()
        action = request.form.get("action")
        if action == "scan":
            store.queue_job(account, "deepclean_scan", {})
            flash("Scanning your inbox. This page fills in within a minute or two; reload it to see the result.", "ok")
        elif action == "move":
            folders, _ = store.get_account_folders(account)
            sender = (request.form.get("sender") or "").strip().lower()
            folder = request.form.get("folder", "")
            if not sender or folder not in folders or folder == config.account(account).inbox:
                flash("Pick a sender and an @-folder.", "error")
            else:
                rule = request.form.get("rule") == "1"
                store.queue_job(account, "deepclean_move", {"sender": sender, "folder": folder, "rule": rule})
                flash(
                    f"Moving mail from {sender} to {folder}"
                    + (" and adding a rule for future mail" if rule else "") + ". This happens within a minute or two.",
                    "ok",
                )
        else:
            abort(400)
        return redirect(url_for("deepclean", account=account))

    @app.get("/unsubscribes")
    def unsubscribes():
        account = current_account()
        return render_template(
            "unsubscribes.html", account=account, items=store.list_unsubscribes(account)
        )

    @app.get("/activity")
    def activity():
        account = current_account()
        return render_template("activity.html", account=account, events=store.recent_events(account))

    return app


def serve(config: Config, store: Store) -> None:
    from waitress import serve as waitress_serve

    if stored_password_hash(config.data_dir):
        log.info("Web UI login: user %r, password set with `inbox-sorter set-password`", config.web.username)
    elif config.web.password:
        log.info(
            "Web UI login: user %r, password from %s (%d characters)",
            config.web.username, config.web.password_source, len(config.web.password),
        )
    else:
        log.warning("Web UI has no password set; anyone on your network can change rules")
    log.info("Web UI on http://%s:%d", config.web.host, config.web.port)
    waitress_serve(create_app(config, store), host=config.web.host, port=config.web.port, threads=4, _quiet=True)
