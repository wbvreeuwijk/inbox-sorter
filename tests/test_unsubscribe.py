from inbox_sorter.config import SmtpConfig
from inbox_sorter.mailbox import Message
from inbox_sorter.unsubscribe import Unsubscriber, parse_targets

SMTP = SmtpConfig(host="smtp.test", username="u", password="p")


def msg(unsub="", post=""):
    return Message(1, "a@b.com", "<x>", "s", unsub, post)


def test_parse_targets():
    assert parse_targets("<mailto:u@x.com?subject=bye>, <https://x.com/u?id=1>") == [
        "mailto:u@x.com?subject=bye", "https://x.com/u?id=1",
    ]
    assert parse_targets("") == []


def test_one_click_preferred():
    u = Unsubscriber(SMTP, "me@x", dry_run=False)
    plan = u.plan(msg("<mailto:u@x.com>, <https://x.com/u>", "List-Unsubscribe=One-Click"))
    assert (plan.method, plan.target) == ("one-click", "https://x.com/u")


def test_mailto_when_no_one_click():
    u = Unsubscriber(SMTP, "me@x", dry_run=False)
    assert u.plan(msg("<mailto:u@x.com>, <https://x.com/u>")).method == "mailto"


def test_web_link_is_manual_without_smtp():
    u = Unsubscriber(None, "me@x", dry_run=False)
    plan = u.plan(msg("<mailto:u@x.com>, <https://x.com/u>"))
    assert (plan.method, plan.status) == ("web", "manual")
    assert u.plan(msg("<mailto:u@x.com>")).status == "skipped"


def test_plain_http_is_never_used():
    u = Unsubscriber(None, "me@x", dry_run=False)
    assert u.plan(msg("<http://x.com/u>", "List-Unsubscribe=One-Click")).status == "none"


def test_dry_run_does_nothing():
    u = Unsubscriber(SMTP, "me@x", dry_run=True)
    result = u(msg("<https://x.com/u>", "List-Unsubscribe=One-Click"))
    assert result.status == "skipped"


def test_one_click_post_sends_rfc8058_body():
    import http.server
    import threading

    from inbox_sorter.unsubscribe import one_click_post

    seen = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen["body"] = self.rfile.read(int(self.headers["Content-Length"]))
            seen["type"] = self.headers["Content-Type"]
            self.send_response(200 if self.path == "/ok" else 500)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        assert one_click_post(base + "/ok").status == "ok"
        assert seen == {"body": b"List-Unsubscribe=One-Click", "type": "application/x-www-form-urlencoded"}
        assert one_click_post(base + "/broken").status == "failed"
    finally:
        server.shutdown()
