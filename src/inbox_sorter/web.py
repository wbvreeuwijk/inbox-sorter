"""A small web UI for editing rules and looking at statistics."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import logging
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from flask import (
    Flask, Response, abort, flash, redirect, render_template, request, session, url_for,
)

from . import db, settings as app_settings
from .accounts import PRESET_BY_KEY, PRESETS, NAME_RE, Registry, data_to_account, test_connection
from .config import AccountConfig, AsspConfig, Config, ConfigError, UNKNOWN_MODES
from .db import Store
from .sorter import ARCHIVE_NAME, CC_NAME, NEXTWEEK_NAME, NOREPLIES_NAME, NO_REPLY_WINDOW_DAYS, TOMORROW_NAME, utc_iso

log = logging.getLogger(__name__)

PERIODS = (7, 30, 90)
EVENT_LABELS = {
    "moved": "Filed", "trashed": "Black-holed", "learned": "Learned", "moved_back": "Moved back",
    "unsubscribe": "Unsubscribe", "auto": "Auto-sorted", "archived": "Archived", "deleted": "Deleted (old)",
    "cc": "CC", "autoreply": "Auto-reply", "snoozed": "Back from snooze", "ai": "Filed by AI",
    "ai_guess": "AI guess", "assp_spam": "Reported as spam", "assp_ham": "Reported as not spam",
    "assp_reply": "ASSP reply", "assp_failed": "ASSP report failed",
    "attachment": "Attachment saved", "attachment_failed": "Attachment not saved",
}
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
    registry = Registry(config, store)
    admin_name = web.username.lower()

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
    def local_time(value: str | None, seconds: bool = False) -> str:
        """Show a stored UTC time in the Pi's time zone (TZ)."""
        if not value:
            return ""
        try:
            when = dt.datetime.fromisoformat(value.replace(" ", "T"))
        except ValueError:
            return value
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt.timezone.utc)
        return when.astimezone(app_settings.local_zone()).strftime("%a %d %b %H:%M" + (":%S" if seconds else ""))

    @app.before_request
    def guard() -> Response | None:
        if request.path in ("/healthz", "/favicon.ico") or request.path.startswith("/static/"):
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
            user = request.form.get("username", "").strip().lower()
            password = request.form.get("password", "")
            stored = store.get_user(user)
            if stored:
                ok_user = True
                ok_pw = check_hash(password, stored["password"]) or check_hash(password.strip(), stored["password"])
                is_admin = bool(stored["is_admin"])
            else:
                ok_user = hmac.compare_digest(user.encode(), admin_name.encode())
                ok_pw = ok_user and (password_ok(password) or password_ok(password.strip()))
                is_admin = True
            if ok_user and ok_pw:
                session.clear()
                session.permanent = True
                session["user"] = user
                session["admin"] = is_admin
                log.info("Web UI login by %s from %s", user, request.remote_addr)
                return redirect(_safe_next(request.form.get("next")))
            log.warning(
                "Web UI login failed from %s: %s", request.remote_addr,
                "wrong password" if ok_user else f"unknown user {user!r}",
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

    def current_user() -> str | None:
        """The logged-in user, or None when no login is set up (everything is visible)."""
        return session.get("user") if password_required() else None

    def is_admin() -> bool:
        return not password_required() or bool(session.get("admin"))

    def my_accounts() -> list[str]:
        return registry.names_for(current_user())

    def current_account() -> str:
        names = my_accounts()
        if not names:
            abort(redirect(url_for("accounts")))
        name = request.values.get("account") or session.get("account") or names[0]
        if name not in names:
            name = names[0] if not request.values.get("account") else abort(404)
        session["account"] = name
        return name

    def acct(name: str) -> AccountConfig:
        return registry.get(name)

    @app.context_processor
    def globals_() -> dict:
        return {"accounts": my_accounts(), "dry_run": config.dry_run, "is_admin": is_admin(),
                "user": current_user()}

    @app.get("/favicon.ico")
    def favicon():
        return app.send_static_file("favicon.ico")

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
            folders=folders or [acct(account).inbox],
            blackhole=blackhole,
            trash=acct(account).trash_folder,
            unknown_mode=store.get_setting(account, "unknown_senders") or acct(account).unknown_senders,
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
        if kind == "sender_subject":
            raw = (request.form.get("value") or "").strip().lower()
            who, _, text = raw.partition("|")
            value = f"{who.strip()}|{text.strip()}" if text.strip() else ""
        if kind not in ("sender", "domain", "subject", "sender_subject") or not value:
            if kind == "sender_subject":
                flash('Write it as "sender | subject words", for example "shop@example.com | invoice".', "error")
            else:
                flash("Enter a sender address, a domain or subject text.", "error")
        elif kind == "subject" and len(value) < 3:
            flash("Subject text needs at least 3 characters, or it would match too much.", "error")
        elif kind == "sender_subject" and ("@" not in value.split("|")[0] or len(value.split("|", 1)[1]) < 3):
            flash("Use a full sender address and at least 3 characters of subject text.", "error")
        elif kind == "sender" and "@" not in value:
            flash(f"{value!r} is not an email address. Use a domain rule for whole domains.", "error")
        elif action in ("add", "update"):
            if folder not in allowed:
                flash(f"{folder} can't be used: only the inbox and folders starting with @.", "error")
                return redirect(url_for("rules", account=account))
            store.set_rule(account, kind, value, folder, "manual")
            if kind == "subject":
                label = f'Subject like "{value}"'
            elif kind == "sender_subject":
                who, text = value.split("|", 1)
                label = f'Mail from {who} with a subject like "{text}"'
            else:
                label = f"{kind.capitalize()} {value}"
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
        inbox = acct(account).inbox
        expiry, delete = store.folder_expiry(account), store.folder_delete(account)
        archive_folder = store.get_archive_folder(account)
        rows = [
            {"folder": f, "action": "delete" if f in delete else "archive" if f in expiry else "keep",
             "days": delete.get(f) or expiry.get(f), "can_archive": True}
            for f in folders if f != inbox
        ]
        if archive_folder:
            rows.append({"folder": archive_folder, "action": "delete" if archive_folder in delete else "keep",
                         "days": delete.get(archive_folder), "can_archive": False})
        return render_template(
            "archive.html", account=account, rows=rows,
            archive=archive_folder, archive_name=ARCHIVE_NAME,
        )

    def _days(raw: str | None) -> int | None:
        """Days from the form: None for empty; ValueError if not 1-36500."""
        raw = (raw or "").strip()
        if not raw:
            return None
        if not raw.isdigit() or not 1 <= int(raw) <= 36500:
            raise ValueError
        return int(raw)

    @app.post("/archive")
    def archive_post():
        account = current_account()
        folders, _ = store.get_account_folders(account)
        archive_folder = store.get_archive_folder(account)
        folder = request.form.get("folder", "")
        can_archive = folder in folders and folder != acct(account).inbox
        back = redirect(url_for("archive", account=account))
        if not can_archive and not (archive_folder and folder == archive_folder):
            flash(f"{folder} can't expire: only @-folders can.", "error")
            return back
        action = request.form.get("action", "keep")
        if action not in ("keep", "archive", "delete") or (action == "archive" and not can_archive):
            flash("Pick keep, move to the archive or delete.", "error")
            return back
        days = None
        if action != "keep":
            try:
                days = _days(request.form.get("days"))
            except ValueError:
                days = None
            if days is None:
                flash("Enter a number of days between 1 and 36500.", "error")
                return back
        # A folder either archives or deletes old mail, never both.
        if can_archive:
            store.set_folder_expiry(account, folder, days if action == "archive" else None)
        store.set_folder_delete(account, folder, days if action == "delete" else None)
        if action == "archive":
            flash(f"Mail in {folder} older than {days} days will move to the archive.", "ok")
        elif action == "delete":
            flash(f"Mail in {folder} older than {days} days will be deleted.", "ok")
        else:
            flash(f"Mail in {folder} stays there forever.", "ok")
        return back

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
        inbox = acct(account).inbox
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
            if not sender or folder not in folders or folder == acct(account).inbox:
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

    # --- mail accounts ---------------------------------------------------

    def _status_of(name: str) -> dict:
        import json as _json
        raw = store.get_setting(name, "status")
        try:
            status = _json.loads(raw) if raw else {}
        except ValueError:
            status = {}
        if status.get("at"):
            status["when"] = dt.datetime.fromtimestamp(status["at"], app_settings.local_zone()).strftime("%a %d %b %H:%M")
        return status

    def _form_account(existing: AccountConfig | None) -> tuple[AccountConfig | None, str, str]:
        """Build an account from the form; return (account, preset, error)."""
        f = request.form
        preset = PRESET_BY_KEY.get(f.get("preset", "other"), PRESET_BY_KEY["other"])
        email = (f.get("username") or "").strip()
        name = existing.name if existing else ((f.get("name") or "").strip() or email.lower())
        password = f.get("password") or ""
        if preset.app_password:
            password = password.replace(" ", "")
        password = password.strip() or (existing.password if existing else "")
        host = (f.get("host") or preset.host).strip()
        try:
            port = int(f.get("port") or preset.port)
            smtp_port = int(f.get("smtp_port") or preset.smtp_port or 465)
        except ValueError:
            return None, preset.key, "Ports must be numbers."
        if not NAME_RE.match(name):
            return None, preset.key, "Use letters, digits, @ . _ + - for the account name."
        if not email or not host:
            return None, preset.key, "Fill in the email address and the IMAP server."
        if not password:
            return None, preset.key, "Fill in the password."
        if not existing and name in [a.name for a in registry.all()]:
            return None, preset.key, f"There is already an account called {name}."
        security = f.get("security", "ssl")
        smtp_host = (f.get("smtp_host") or preset.smtp_host).strip()
        smtp_security = f.get("smtp_security") or ("ssl" if smtp_port == 465 else "starttls" if smtp_port == 587 else "none")
        auth_values = f.getlist("smtp_auth")
        old_smtp = existing.smtp if existing else None
        smtp_password = (f.get("smtp_password") or "").strip() or (
            old_smtp.password if old_smtp and old_smtp.password != existing.password else "")
        data = {
            "host": host, "port": port, "ssl": security == "ssl", "starttls": security == "starttls",
            "username": email, "trash_folder": "auto" if f.get("trash") == "1" else None,
            "unknown_senders": f.get("unknown_senders") if f.get("unknown_senders") in UNKNOWN_MODES else "strict",
            "addresses": [a.strip().lower() for a in (f.get("addresses") or "").replace(",", " ").split() if "@" in a],
            "smtp": {"host": smtp_host, "port": smtp_port, "ssl": smtp_security == "ssl",
                     "starttls": smtp_security == "starttls", "auth": "1" in auth_values or not auth_values,
                     "username": (f.get("smtp_username") or "").strip() or email}
            if smtp_host else None,
        }
        if f.get("assp") == "1":
            if not smtp_host:
                return None, preset.key, "Reporting to ASSP needs an SMTP server."
            base = AsspConfig()
            data["assp"] = {
                "spam_address": (f.get("assp_spam") or base.spam_address).strip(),
                "ham_address": (f.get("assp_ham") or base.ham_address).strip(),
                "spam_folder": (f.get("assp_spam_folder") or base.spam_folder).strip(),
                "ham_folder": (f.get("assp_ham_folder") or base.ham_folder).strip(),
                "reply_from": (f.get("assp_reply_from") or "").strip().lower(),
                "remove_replies": f.get("assp_remove_replies") == "1",
            }
            for key in ("spam_address", "ham_address"):
                if "@" not in data["assp"][key]:
                    return None, preset.key, "The ASSP report addresses must be email addresses."
            for key in ("spam_folder", "ham_folder"):
                if not data["assp"][key].startswith("@"):
                    return None, preset.key, "The spam folders must start with @, like @Spam and @NotSpam."
        return data_to_account(name, data, password, smtp_password or None), preset.key, ""

    def accounts_view(form: dict | None = None, edit: str | None = None, new: bool = False):
        names = my_accounts()
        rows = []
        for name in names:
            a = registry.get(name)
            rows.append({"name": name, "email": a.username, "host": a.host, "status": _status_of(name),
                         "from_config": registry.from_config(name)})
        editing = None
        if edit and edit in names and not registry.from_config(edit):
            editing = {"acct": registry.get(edit), "data": registry.stored_data(edit) or {}}
        current = session.get("account")
        return render_template(
            "accounts.html", account=current if current in names else (names[0] if names else None),
            rows=rows, presets=PRESETS, editing=editing, unknown_modes=UNKNOWN_MODES,
            new=new or not names, form=form or {},
        )

    def _form_dict() -> dict:
        form = request.form.to_dict()
        form["smtp_auth"] = "1" if "1" in request.form.getlist("smtp_auth") else "0"
        return form

    @app.get("/accounts")
    def accounts():
        return accounts_view(edit=request.args.get("edit"), new=request.args.get("new") == "1")

    @app.post("/accounts")
    def accounts_post():
        action = request.form.get("action")
        names = my_accounts()
        existing_name = request.form.get("existing") or ""
        if existing_name and existing_name not in names:
            abort(404)
        existing = registry.get(existing_name) if existing_name else None
        if action in ("test", "save"):
            account, preset, error = _form_account(existing)
            if error:
                flash(error, "error")
                return accounts_view(_form_dict(), existing_name or None, not existing_name)
            if action == "test":
                ok, message = test_connection(account)
                flash(message + ("" if not ok else " Nothing is saved yet: choose Save to start sorting."), "ok" if ok else "error")
                return accounts_view(_form_dict(), existing_name or None, not existing_name)
            owner = (current_user() or admin_name) if not existing else registry.owners().get(existing.name, admin_name)
            try:
                registry.save(owner, account, preset)
            except ConfigError as exc:
                flash(str(exc), "error")
                return redirect(url_for("accounts"))
            session["account"] = account.name
            flash(f"Saved {account.name}. The sorter connects within a few seconds; the status below shows how it went.", "ok")
            return redirect(url_for("accounts"))
        if action == "delete" and existing:
            if request.form.get("confirm") != "1":
                flash("Tick the box to confirm. Deleting removes the account's rules and statistics too; your mail stays where it is.", "error")
                return redirect(url_for("accounts", edit=existing.name))
            try:
                registry.delete(existing.name)
            except ConfigError as exc:
                flash(str(exc), "error")
                return redirect(url_for("accounts"))
            session.pop("account", None)
            flash(f"Deleted {existing.name}. Your mail on the server is untouched.", "ok")
            return redirect(url_for("accounts"))
        abort(400)

    # --- users and passwords -----------------------------------------------

    @app.get("/users")
    def users():
        if not is_admin() or not password_required():
            abort(403 if password_required() else 404)
        owners = registry.owners()
        rows = [{"username": admin_name, "is_admin": True, "builtin": True}] + [
            {**u, "builtin": False} for u in store.list_users() if u["username"] != admin_name
        ]
        for r in rows:
            r["accounts"] = [n for n, o in owners.items() if o == r["username"]]
        return render_template("users.html", account=session.get("account"), rows=rows)

    @app.post("/users")
    def users_post():
        if not is_admin() or not password_required():
            abort(403)
        action = request.form.get("action")
        username = (request.form.get("username") or "").strip().lower()
        if action == "add":
            password = request.form.get("password") or ""
            if not re.fullmatch(r"[a-z0-9._-]{2,32}", username):
                flash("Usernames use 2 to 32 lowercase letters, digits, dots, dashes or underscores.", "error")
            elif username == admin_name or store.get_user(username):
                flash(f"{username} already exists.", "error")
            elif len(password) < 8:
                flash("Use a password of at least 8 characters.", "error")
            else:
                store.save_user(username, hash_password(password), request.form.get("admin") == "1")
                flash(f"Added {username}. They can log in now and add their own mail accounts.", "ok")
        elif action == "delete":
            user = store.get_user(username)
            if not user or username == admin_name:
                abort(400)
            if request.form.get("confirm") != "1":
                flash("Tick the box to confirm. Their mail accounts, rules and statistics are deleted too.", "error")
            else:
                for name, owner in registry.owners().items():
                    if owner == username and not registry.from_config(name):
                        registry.delete(name)
                store.delete_user(username)
                flash(f"Deleted {username} and their accounts. Their mail on the server is untouched.", "ok")
        else:
            abort(400)
        return redirect(url_for("users"))

    @app.route("/password", methods=["GET", "POST"])
    def password_page():
        if not password_required():
            abort(404)
        user = current_user()
        if request.method == "POST":
            current = request.form.get("current") or ""
            new = request.form.get("new") or ""
            stored = store.get_user(user)
            ok = check_hash(current, stored["password"]) if stored else password_ok(current)
            if not ok:
                flash("Your current password is wrong.", "error")
            elif len(new) < 8:
                flash("Use a new password of at least 8 characters.", "error")
            elif new != request.form.get("again"):
                flash("The new passwords don't match.", "error")
            else:
                if stored:
                    store.save_user(user, hash_password(new), bool(stored["is_admin"]))
                else:
                    path = config.data_dir / PASSWORD_FILE
                    path.write_text(hash_password(new) + "\n")
                    path.chmod(0o600)
                flash("Password changed.", "ok")
                return redirect(url_for("password_page"))
        return render_template("password.html", account=session.get("account"))

    @app.get("/unsubscribes")
    def unsubscribes():
        account = current_account()
        return render_template(
            "unsubscribes.html", account=account, items=store.list_unsubscribes(account)
        )

    from . import attachments as attach_mod, cloud, secretbox as _sb
    attach = attach_mod.Settings(store, _sb.load_key(config.data_dir))

    @app.get("/attachments")
    def attachments_page():
        account = current_account()
        opts = attach.options(account)
        app_creds = attach.app()
        eff = attach.effective_app()
        example = attach_mod.folder_path(opts.root, opts.levels, "news@shop.example", "RE: Your invoice 2026-117",
                                         dt.datetime(2026, 12, 23))
        return render_template(
            "attachments.html", account=account, opts=opts, levels=attach_mod.LEVELS, providers=cloud.PROVIDERS,
            connected={p: attach.connected(account, p) for p in cloud.PROVIDERS},
            browser_ready={p: cloud.browser_sign_in_ready(p, eff) for p in cloud.PROVIDERS},
            device_ready={p: cloud.device_sign_in_ready(p, eff) for p in cloud.PROVIDERS},
            builtin={p: cloud.browser_sign_in_ready(p, cloud.effective_app({})) for p in cloud.PROVIDERS},
            app_creds={k: v for k, v in app_creds.items() if "secret" not in k},
            has_secret={k: bool(app_creds.get(k)) for k in ("google_client_secret", "google_web_client_secret")},
            pending=attach.pending(account), example="/".join(example),
            uploads=store.recent_attachments(account),
        )

    @app.post("/attachments")
    def attachments_post():
        account = current_account()
        opts = attach.options(account)
        provider = request.form.get("provider", opts.provider)
        if provider not in cloud.PROVIDERS:
            abort(400)
        try:
            min_mb = float((request.form.get("min_mb") or "").replace(",", "."))
            if not 0.1 <= min_mb <= 10000:
                raise ValueError
        except ValueError:
            flash("Enter a size between 0.1 and 10000 MB.", "error")
            return redirect(url_for("attachments_page", account=account))
        levels = [lv for lv in (request.form.get(f"level{i}") for i in (1, 2, 3)) if lv in attach_mod.LEVELS]
        opts = attach_mod.Options(
            enabled=request.form.getlist("enabled")[-1:] == ["1"], provider=provider, min_mb=min_mb,
            root=(request.form.get("root") or "").strip()[:80], levels=levels,
        )
        if opts.enabled and not attach.connected(account, provider):
            opts.enabled = False
            flash(f"Saved, but switched off until {cloud.PROVIDERS[provider]} is connected.", "error")
        else:
            flash("Attachment settings saved." + (" Large attachments are now saved to the cloud." if opts.enabled else ""), "ok")
        attach.save_options(account, opts)
        return redirect(url_for("attachments_page", account=account))

    @app.post("/attachments/app")
    def attachments_app():
        if not is_admin():
            abort(403)
        current = attach.app()
        new = {k: (request.form.get(k) or "").strip() for k in (
            "google_client_id", "google_web_client_id", "onedrive_client_id", "onedrive_tenant", "relay_url")}
        for key in ("google_client_secret", "google_web_client_secret"):
            secret = (request.form.get(key) or "").strip()
            new[key] = secret or current.get(key, "")
        attach.save_app(new)
        flash("Cloud app settings saved.", "ok")
        return redirect(url_for("attachments_page", account=current_account()))

    @app.post("/attachments/connect")
    def attachments_connect():
        account = current_account()
        provider = request.form.get("provider", "")
        if provider not in cloud.PROVIDERS:
            abort(400)
        app_creds = attach.effective_app()
        if request.form.get("mode") != "code" and cloud.browser_sign_in_ready(provider, app_creds):
            verifier, challenge = cloud.pkce()
            nonce = secrets.token_urlsafe(16)
            session["oauth"] = {"provider": provider, "verifier": verifier, "nonce": nonce, "account": account}
            state = cloud.encode_state(url_for("attachments_callback", _external=True), nonce)
            return redirect(cloud.authorize_url(provider, app_creds, state, challenge))
        try:
            flow = cloud.start_sign_in(provider, app_creds)
        except cloud.CloudError as exc:
            flash(f"Could not start the {cloud.PROVIDERS[provider]} sign-in: {exc}", "error")
            return redirect(url_for("attachments_page", account=account))
        attach.set_pending(account, flow)
        return redirect(url_for("attachments_page", account=account))

    @app.get("/attachments/oauth/callback")
    def attachments_callback():
        pending = session.pop("oauth", None)
        state = cloud.decode_state(request.args.get("state", ""))
        if not pending or state.get("n") != pending.get("nonce"):
            flash("That sign-in didn't come from this page. Click Connect again.", "error")
            return redirect(url_for("attachments_page"))
        account, provider = pending["account"], pending["provider"]
        if account not in my_accounts():
            abort(403)
        name = cloud.PROVIDERS[provider]
        if request.args.get("error"):
            flash(f"{name} sign-in was cancelled: {request.args.get('error_description') or request.args['error']}", "error")
            return redirect(url_for("attachments_page", account=account))
        try:
            tokens = cloud.exchange_code(provider, attach.effective_app(), request.args.get("code", ""), pending["verifier"])
        except cloud.CloudError as exc:
            flash(f"{name} sign-in failed: {exc}", "error")
            return redirect(url_for("attachments_page", account=account))
        attach.save_tokens(account, provider, tokens)
        opts = attach.options(account)
        opts.provider = provider
        attach.save_options(account, opts)
        flash(f"{name} is connected.", "ok")
        return redirect(url_for("attachments_page", account=account))

    @app.get("/attachments/poll")
    def attachments_poll():
        account = current_account()
        flow = attach.pending(account)
        if not flow:
            return {"state": "none"}
        if flow["expires_at"] < time.time():
            attach.set_pending(account, None)
            return {"state": "error", "message": "The code expired. Start again."}
        try:
            tokens = cloud.finish_sign_in(flow["provider"], attach.effective_app(), flow["device_code"])
        except cloud.Pending:
            return {"state": "waiting"}
        except cloud.CloudError as exc:
            attach.set_pending(account, None)
            return {"state": "error", "message": str(exc)}
        attach.save_tokens(account, flow["provider"], tokens)
        attach.set_pending(account, None)
        opts = attach.options(account)
        opts.provider = flow["provider"]
        attach.save_options(account, opts)
        flash(f"{cloud.PROVIDERS[flow['provider']]} is connected.", "ok")
        return {"state": "done"}

    @app.post("/attachments/cancel")
    def attachments_cancel():
        account = current_account()
        attach.set_pending(account, None)
        return redirect(url_for("attachments_page", account=account))

    @app.post("/attachments/disconnect")
    def attachments_disconnect():
        account = current_account()
        provider = request.form.get("provider", "")
        if provider not in cloud.PROVIDERS:
            abort(400)
        attach.save_tokens(account, provider, None)
        opts = attach.options(account)
        if opts.provider == provider and opts.enabled:
            opts.enabled = False
            attach.save_options(account, opts)
        flash(f"{cloud.PROVIDERS[provider]} is disconnected; saving attachments is off.", "ok")
        return redirect(url_for("attachments_page", account=account))

    @app.get("/activity")
    def activity():
        account = current_account()
        tab = request.args.get("tab", "events")
        action = request.args.get("action", "")
        q = (request.args.get("q") or "").strip()
        try:
            limit = max(50, min(2000, int(request.args.get("limit", 200))))
        except ValueError:
            limit = 200
        level = request.args.get("level", "")
        events = store.recent_events(account, limit, action, q) if tab == "events" else []
        lines = _log_lines(account, 0, level, q) if tab == "log" else []
        return render_template(
            "activity.html", account=account, tab=tab, events=events, actions=store.event_actions(account),
            action=action, q=q, limit=limit, level=level, lines=lines, labels=EVENT_LABELS,
        )

    def _log_lines(account: str, after: int, level: str, q: str) -> list[dict]:
        accounts = [account] + ([""] if is_admin() else [])
        lines = store.log_lines(accounts, after=after, limit=1000, min_level=level, search=q)
        for line in lines:
            line["when"] = local_time(line["ts"], seconds=True)
        return lines

    @app.get("/activity/log.json")
    def activity_log_json():
        account = current_account()
        try:
            after = int(request.args.get("after", 0))
        except ValueError:
            after = 0
        lines = _log_lines(account, after, request.args.get("level", ""), (request.args.get("q") or "").strip())
        return {"lines": lines}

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
