"""inbox-sorter: sort IMAP mail by training folders."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading

from .config import Config, ConfigError, load_config
from .db import Store
from .mailbox import ImapMailbox, Reconnect, is_at_folder
from .ollama import Ollama
from .sorter import Sorter
from .unsubscribe import Unsubscriber

log = logging.getLogger("inbox_sorter")

DEFAULT_CONFIG = os.environ.get("INBOX_SORTER_CONFIG", "/data/config.yaml")
MAX_BACKOFF = 600


def run_account(config: Config, name: str, store: Store, stop: threading.Event, once: bool) -> None:
    account = config.account(name)
    backoff = 5
    while not stop.is_set():
        mailbox = None
        try:
            mailbox = ImapMailbox(account)
            log.info("[%s] Connected to %s", name, account.host)
            unsubscriber = Unsubscriber(account.smtp, account.username, config.dry_run)
            llm = None
            if config.ai.ollama_url:
                llm = Ollama(config.ai.ollama_url, config.ai.ollama_model, config.ai.ollama_timeout,
                             config.ai.folder_descriptions)
            sorter = Sorter(account, mailbox, store, config.dry_run, unsubscriber,
                            web_url=config.web.public_url, llm=llm)
            sorter.apply_config_rules()
            backoff = 5
            while not stop.is_set():
                sorter.run_cycle()
                if once:
                    return
                # Wakes early when new mail arrives in the inbox (IMAP IDLE);
                # otherwise rescans the training folders every scan_interval.
                mailbox.wait_for_changes(account.inbox, config.scan_interval)
        except Reconnect as exc:
            log.debug("[%s] Reconnecting: %s", name, exc)
            stop.wait(1)
        except Exception as exc:  # network errors, server hiccups, auth failures
            if once:
                raise
            log.error("[%s] %s: %s; reconnecting in %ds", name, type(exc).__name__, exc, backoff)
            stop.wait(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF)
        finally:
            if mailbox is not None:
                mailbox.close()


def cmd_run(config: Config, args) -> int:
    if args.dry_run:
        config.dry_run = True
    store = Store(config.db_path)
    store.prune_filed()
    store.prune_events()
    log.info(
        "Starting inbox-sorter for %d account(s)%s",
        len(config.accounts), " in DRY-RUN mode (nothing is moved)" if config.dry_run else "",
    )
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    threads = [
        threading.Thread(
            target=run_account, args=(config, a.name, store, stop, args.once),
            name=a.name, daemon=True,
        )
        for a in config.accounts
    ]
    if config.web.enabled and not args.once:
        threads.append(threading.Thread(target=_serve_web, args=(config, store), name="web", daemon=True))
    for t in threads:
        t.start()
    while any(t.is_alive() for t in threads) and not stop.is_set():
        for t in threads:
            t.join(timeout=1)
    log.info("Stopped")
    return 0


def _serve_web(config: Config, store: Store) -> None:
    from .web import serve

    try:
        serve(config, store)
    except Exception:
        log.exception("Web UI stopped")


def cmd_web(config: Config, args) -> int:
    from .web import serve

    serve(config, Store(config.db_path))
    return 0


def cmd_set_password(config: Config, args) -> int:
    import getpass

    from .web import PASSWORD_FILE, hash_password

    path = config.data_dir / PASSWORD_FILE
    if args.clear:
        path.unlink(missing_ok=True)
        print("Removed. The web UI uses the password from .env again.")
        return 0
    if not sys.stdin.isatty():
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass("New web UI password: ")
        if getpass.getpass("Again: ") != password:
            print("The passwords don't match.", file=sys.stderr)
            return 1
    if len(password) < 6:
        print("Use at least 6 characters.", file=sys.stderr)
        return 1
    path.write_text(hash_password(password) + "\n")
    path.chmod(0o600)
    print(f"Saved. Log in as {config.web.username!r} with the new password; no restart needed.")
    return 0


def cmd_folders(config: Config, args) -> int:
    for account in config.accounts:
        if args.account and account.name != args.account:
            continue
        try:
            mailbox = ImapMailbox(account)
        except Exception as exc:
            print(f"{account.name}: could not log in to {account.host}: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        try:
            print(f"{account.name}:")
            for folder, delim in sorted(mailbox.list_folders()):
                mark = "  (used)" if is_at_folder(folder, delim) else ""
                print(f"  {folder}{mark}")
        finally:
            mailbox.close()
    return 0


def cmd_rules(config: Config, args) -> int:
    store = Store(config.db_path)
    if args.rules_cmd == "list":
        rules = store.list_rules(args.account)
        for r in rules:
            print(f"{r.account:12} {r.folder:24} {r.kind:7} {r.value:40} {r.source}")
        print(f"{len(rules)} rule(s)")
        return 0

    config.account(args.account)  # validate the name
    if args.sender:
        kind, value = "sender", args.sender
    elif args.subject:
        kind, value = "subject", args.subject.strip()
    else:
        kind, value = "domain", args.domain.lstrip("@")
    value = value.lower()
    if args.rules_cmd == "add":
        store.set_rule(args.account, kind, value, args.folder, "manual")
        print(f"Added: {kind} {value.lower()} -> {args.folder}")
    else:
        ok = store.delete_rule(args.account, kind, value)
        print("Removed" if ok else "No such rule")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="inbox-sorter", description=__doc__)
    p.add_argument("-c", "--config", default=DEFAULT_CONFIG, help="Path to config.yaml")
    sub = p.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="Run the sorter")
    run.add_argument("--once", action="store_true", help="Run one cycle per account and exit")
    run.add_argument("--dry-run", action="store_true", help="Only log what would be moved")

    sub.add_parser("web", help="Run only the web UI")

    setpw = sub.add_parser("set-password", help="Set the web UI password (overrides .env)")
    setpw.add_argument("--clear", action="store_true", help="Go back to the password from .env")

    folders = sub.add_parser("folders", help="List the folders on the IMAP server")
    folders.add_argument("--account")

    rules = sub.add_parser("rules", help="List, add or remove rules")
    rsub = rules.add_subparsers(dest="rules_cmd", required=True)
    rlist = rsub.add_parser("list")
    rlist.add_argument("--account")
    for name in ("add", "remove"):
        r = rsub.add_parser(name)
        r.add_argument("--account", required=True)
        target = r.add_mutually_exclusive_group(required=True)
        target.add_argument("--sender")
        target.add_argument("--domain")
        target.add_argument("--subject", help="Text the subject contains")
        if name == "add":
            r.add_argument("--folder", required=True)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s %(levelname)-7s %(message)s",
    )
    handlers = {"run": cmd_run, "web": cmd_web, "set-password": cmd_set_password, "folders": cmd_folders, "rules": cmd_rules}
    return handlers[args.cmd](config, args)
