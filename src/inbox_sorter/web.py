"""A small web UI for editing rules and looking at statistics."""

from __future__ import annotations

import datetime as dt
import hmac
import logging
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from flask import (
    Flask, Response, abort, flash, redirect, render_template, request, session, url_for,
)

from . import db
from .config import Config
from .db import Store
from .sorter import archive_cutoff

log = logging.getLogger(__name__)

PERIODS = (7, 30, 90)
FILED = (db.MOVED, db.TRASHED, db.ARCHIVED)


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


def _safe_next(target: str | None) -> str:
    # Only redirect to a path on this site after login.
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return "/"


def create_app(config: Config, store: Store) -> Flask:
    app = Flask(__name__)
    app.secret_key = _secret_key(config.data_dir)
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=dt.timedelta(days=30),
    )
    web = config.web
    names = [a.name for a in config.accounts]

    @app.before_request
    def guard() -> Response | None:
        if request.path == "/healthz" or request.path.startswith("/static/"):
            return None
        if request.method == "POST":
            # Block cross-site form posts: the browser must say the form came from here.
            source = request.headers.get("Origin") or request.headers.get("Referer")
            if not source or urlsplit(source).netloc != request.host:
                abort(403)
        if web.password and request.endpoint != "login" and not session.get("user"):
            return redirect(url_for("login", next=request.full_path.rstrip("?")))
        return None

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if not web.password:
            return redirect("/")
        error = None
        if request.method == "POST":
            user = request.form.get("username", "")
            password = request.form.get("password", "")
            ok_user = hmac.compare_digest(user.encode(), web.username.encode())
            ok_pw = hmac.compare_digest(password.encode(), web.password.encode())
            if ok_user and ok_pw:
                session.clear()
                session.permanent = True
                session["user"] = user
                return redirect(_safe_next(request.form.get("next")))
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
        filed = totals.get(db.MOVED, 0) + totals.get(db.TRASHED, 0)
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
        )

    @app.post("/rules")
    def rules_post():
        account = current_account()
        allowed, _ = store.get_account_folders(account)
        action = request.form.get("action")
        kind = request.form.get("kind")
        value = (request.form.get("value") or "").strip().lower().lstrip("@")
        folder = request.form.get("folder")
        if kind not in ("sender", "domain") or not value:
            flash("Enter a sender address or a domain.", "error")
        elif kind == "sender" and "@" not in value:
            flash(f"{value!r} is not an email address. Use a domain rule for whole domains.", "error")
        elif action in ("add", "update"):
            if folder not in allowed:
                flash(f"{folder} can't be used: only the inbox and folders starting with @.", "error")
                return redirect(url_for("rules", account=account))
            store.set_rule(account, kind, value, folder, "manual")
            flash(f"{kind.capitalize()} {value} now goes to {folder}.", "ok")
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
        today = dt.date.today()
        folders = []
        for item in store.archive_settings(account):
            cutoff = archive_cutoff(item["mode"], item["value"], today)
            folders.append({**item, "cutoff": cutoff})
        return render_template("archive.html", account=account, folders=folders)

    @app.post("/archive")
    def archive_post():
        account = current_account()
        folder = request.form.get("folder", "")
        mode = request.form.get("mode") or None
        value = (request.form.get("value") or "").strip() or None
        error = None
        if mode == "date":
            try:
                value = dt.date.fromisoformat(value or "").isoformat()
            except ValueError:
                error = "Pick a date."
        elif mode == "days":
            if not (value or "").isdigit() or not 1 <= int(value) <= 36500:
                error = "Enter a number of days between 1 and 36500."
        elif mode is None:
            value = None
        else:
            abort(400)
        if error:
            flash(error, "error")
        elif store.set_archive_setting(account, folder, mode, value):
            if mode is None:
                flash(f"Archiving into {folder} is off.", "ok")
            else:
                cutoff = archive_cutoff(mode, value, dt.date.today())
                flash(f"Inbox mail received before {cutoff:%d %b %Y} will go to {folder}.", "ok")
        else:
            flash(f"{folder} is not an archive folder on the server.", "error")
        return redirect(url_for("archive", account=account))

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

    if not config.web.password:
        log.warning("Web UI has no password set; anyone on your network can change rules")
    log.info("Web UI on http://%s:%d", config.web.host, config.web.port)
    waitress_serve(create_app(config, store), host=config.web.host, port=config.web.port, threads=4, _quiet=True)
