"""Google Drive and OneDrive: sign-in with a device code, folders and uploads.

Both use the OAuth device flow: the web UI shows a short code, you enter it
on google.com/device or microsoft.com/devicelogin from any phone or laptop,
and the Pi never needs a public address. Only the standard library is used.

Google Drive asks for the drive.file scope, so the sorter can only see the
files and folders it created itself.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)

GOOGLE = "google"
ONEDRIVE = "onedrive"
PROVIDERS = {GOOGLE: "Google Drive", ONEDRIVE: "OneDrive"}

GOOGLE_DEVICE = "https://oauth2.googleapis.com/device/code"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_SCOPE = "https://www.googleapis.com/auth/drive.file"
GOOGLE_FILES = "https://www.googleapis.com/drive/v3/files"
GOOGLE_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER_MIME = "application/vnd.google-apps.folder"

MS_LOGIN = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/{what}"
MS_SCOPE = "Files.ReadWrite offline_access"
GRAPH = "https://graph.microsoft.com/v1.0"
MS_CHUNK = 320 * 1024 * 10  # upload sessions want multiples of 320 KiB

TIMEOUT = 120

GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"

# The project's own registered apps, so nobody has to register one. A small
# static page (docs/oauth/index.html, on GitHub Pages) receives the sign-in and
# hands it back to the Pi that started it, because Google and Microsoft only
# return to https addresses, never to http://pi:8000. Environment variables or
# the admin's own app IDs on the Attachments page take precedence.
BUILTIN_APP = {
    "google_web_client_id": "",
    "google_web_client_secret": "",
    "onedrive_client_id": "",
    "relay_url": "https://wbvreeuwijk.github.io/inbox-sorter/oauth/",
}
ENV = {
    "google_web_client_id": "INBOX_SORTER_GOOGLE_CLIENT_ID",
    "google_web_client_secret": "INBOX_SORTER_GOOGLE_CLIENT_SECRET",
    "onedrive_client_id": "INBOX_SORTER_ONEDRIVE_CLIENT_ID",
    "relay_url": "INBOX_SORTER_OAUTH_RELAY",
}


def effective_app(own: dict) -> dict:
    """The admin's own app settings, filled in with the environment and the built-in apps."""
    app = dict(BUILTIN_APP)
    for key, var in ENV.items():
        if os.environ.get(var):
            app[key] = os.environ[var]
    app.update({k: v for k, v in own.items() if v})
    return app


def browser_sign_in_ready(provider: str, app: dict) -> bool:
    if not app.get("relay_url"):
        return False
    if provider == GOOGLE:
        return bool(app.get("google_web_client_id") and app.get("google_web_client_secret"))
    return bool(app.get("onedrive_client_id"))


def device_sign_in_ready(provider: str, app: dict) -> bool:
    return bool(app.get("google_client_id") if provider == GOOGLE else app.get("onedrive_client_id"))


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def encode_state(return_url: str, nonce: str) -> str:
    raw = json.dumps({"r": return_url, "n": nonce}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def decode_state(state: str) -> dict:
    try:
        pad = "=" * (-len(state) % 4)
        return json.loads(base64.urlsafe_b64decode(state + pad))
    except (ValueError, TypeError):
        return {}


def authorize_url(provider: str, app: dict, state: str, challenge: str) -> str:
    """Where the browser goes to sign in; it comes back through the relay page."""
    params = {
        "response_type": "code", "redirect_uri": app["relay_url"], "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256",
    }
    if provider == GOOGLE:
        params.update(client_id=app["google_web_client_id"], scope=GOOGLE_SCOPE,
                      access_type="offline", prompt="consent", include_granted_scopes="true")
        return GOOGLE_AUTH + "?" + urllib.parse.urlencode(params)
    params.update(client_id=app["onedrive_client_id"], scope=MS_SCOPE, response_mode="query")
    tenant = app.get("onedrive_tenant") or "consumers"
    return MS_LOGIN.format(tenant=tenant, what="authorize") + "?" + urllib.parse.urlencode(params)


def exchange_code(provider: str, app: dict, code: str, verifier: str) -> dict:
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": app["relay_url"], "code_verifier": verifier}
    if provider == GOOGLE:
        data.update(client_id=app["google_web_client_id"], client_secret=app["google_web_client_secret"])
        status, _, raw = _http("POST", GOOGLE_TOKEN, data, form=True)
    else:
        data.update(client_id=app["onedrive_client_id"], scope=MS_SCOPE)
        url = MS_LOGIN.format(tenant=app.get("onedrive_tenant") or "consumers", what="token")
        status, _, raw = _http("POST", url, data, form=True)
    payload = _json(raw)
    if status != 200 or not payload.get("access_token"):
        raise CloudError(_error(status, payload))
    tokens = _tokens(payload)
    tokens["flow"] = "browser"
    return tokens


class CloudError(Exception):
    pass


class Pending(Exception):
    """The user hasn't entered the code yet."""


def _http(method: str, url: str, data: bytes | dict | None = None, headers: dict | None = None,
          form: bool = False, timeout: int = TIMEOUT) -> tuple[int, dict, bytes]:
    headers = dict(headers or {})
    body = None
    if isinstance(data, dict):
        if form:
            body = urllib.parse.urlencode(data).encode()
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        else:
            body = json.dumps(data).encode()
            headers.setdefault("Content-Type", "application/json; charset=UTF-8")
    elif data is not None:
        body = data
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise CloudError(f"network error: {exc}") from exc


def _json(raw: bytes) -> dict:
    try:
        return json.loads(raw or b"{}")
    except ValueError:
        return {"error": raw[:200].decode("utf-8", "replace")}


def _error(status: int, payload: dict) -> str:
    err = payload.get("error")
    if isinstance(err, dict):
        return f"HTTP {status}: {err.get('message') or err.get('code')}"
    return f"HTTP {status}: {payload.get('error_description') or err or payload}"


# --- sign-in (device flow) ------------------------------------------------

def start_sign_in(provider: str, app: dict) -> dict:
    """Ask for a device code. Returns user_code, url, device_code, interval, expires_at."""
    if provider == GOOGLE:
        if not app.get("google_client_id"):
            raise CloudError("No Google client ID set yet")
        status, _, raw = _http("POST", GOOGLE_DEVICE, {"client_id": app["google_client_id"], "scope": GOOGLE_SCOPE}, form=True)
        url_key = "verification_url"
    elif provider == ONEDRIVE:
        if not app.get("onedrive_client_id"):
            raise CloudError("No Microsoft application (client) ID set yet")
        url = MS_LOGIN.format(tenant=app.get("onedrive_tenant") or "consumers", what="devicecode")
        status, _, raw = _http("POST", url, {"client_id": app["onedrive_client_id"], "scope": MS_SCOPE}, form=True)
        url_key = "verification_uri"
    else:
        raise CloudError(f"Unknown provider {provider!r}")
    payload = _json(raw)
    if status != 200:
        raise CloudError(_error(status, payload))
    return {
        "provider": provider,
        "user_code": payload["user_code"],
        "url": payload.get(url_key) or payload.get("verification_uri") or payload.get("verification_url"),
        "device_code": payload["device_code"],
        "interval": int(payload.get("interval", 5)),
        "expires_at": time.time() + int(payload.get("expires_in", 900)),
    }


def finish_sign_in(provider: str, app: dict, device_code: str) -> dict:
    """Poll once. Returns tokens, raises Pending while waiting, CloudError when it failed."""
    grant = "urn:ietf:params:oauth:grant-type:device_code"
    if provider == GOOGLE:
        status, _, raw = _http("POST", GOOGLE_TOKEN, {
            "client_id": app["google_client_id"], "client_secret": app.get("google_client_secret", ""),
            "device_code": device_code, "grant_type": grant}, form=True)
    else:
        url = MS_LOGIN.format(tenant=app.get("onedrive_tenant") or "consumers", what="token")
        status, _, raw = _http("POST", url, {
            "client_id": app["onedrive_client_id"], "device_code": device_code, "grant_type": grant}, form=True)
    payload = _json(raw)
    if status == 200 and payload.get("access_token"):
        return _tokens(payload)
    if payload.get("error") in ("authorization_pending", "slow_down"):
        raise Pending()
    raise CloudError(_error(status, payload))


def _tokens(payload: dict, old: dict | None = None) -> dict:
    tokens = {
        "access_token": payload["access_token"],
        "refresh_token": payload.get("refresh_token") or (old or {}).get("refresh_token", ""),
        "expires_at": time.time() + int(payload.get("expires_in", 3600)) - 60,
    }
    if old and old.get("flow"):
        tokens["flow"] = old["flow"]
    return tokens


def refresh(provider: str, app: dict, tokens: dict) -> dict:
    if not tokens.get("refresh_token"):
        raise CloudError("Not signed in")
    if provider == GOOGLE:
        web = tokens.get("flow") == "browser"
        status, _, raw = _http("POST", GOOGLE_TOKEN, {
            "client_id": app.get("google_web_client_id" if web else "google_client_id", ""),
            "client_secret": app.get("google_web_client_secret" if web else "google_client_secret", ""),
            "refresh_token": tokens["refresh_token"], "grant_type": "refresh_token"}, form=True)
    else:
        url = MS_LOGIN.format(tenant=app.get("onedrive_tenant") or "consumers", what="token")
        status, _, raw = _http("POST", url, {
            "client_id": app.get("onedrive_client_id", ""), "refresh_token": tokens["refresh_token"],
            "grant_type": "refresh_token", "scope": MS_SCOPE}, form=True)
    payload = _json(raw)
    if status != 200 or not payload.get("access_token"):
        raise CloudError("Sign-in expired, connect again: " + _error(status, payload))
    return _tokens(payload, tokens)


# --- clients ----------------------------------------------------------------

class Drive:
    """Common part: keeps the access token fresh and caches folder ids."""

    provider = ""

    def __init__(self, app: dict, tokens: dict, save_tokens, folder_cache: dict | None = None):
        self.app = app
        self.tokens = tokens
        self.save_tokens = save_tokens  # called with new tokens after a refresh
        self.folders: dict[str, str] = folder_cache if folder_cache is not None else {}

    def _auth(self) -> dict:
        if time.time() >= self.tokens.get("expires_at", 0):
            self.tokens = refresh(self.provider, self.app, self.tokens)
            self.save_tokens(self.tokens)
        return {"Authorization": f"Bearer {self.tokens['access_token']}"}

    def upload(self, path: list[str], filename: str, data: bytes, mime: str) -> tuple[str, str]:
        """Store a file under the folder path; returns (file id, link to open it)."""
        raise NotImplementedError


class GoogleDrive(Drive):
    provider = GOOGLE

    @staticmethod
    def _quote(name: str) -> str:
        return name.replace("\\", "\\\\").replace("'", "\\'")

    def _folder(self, path: list[str]) -> str:
        parent = "root"
        for depth in range(1, len(path) + 1):
            key = "/".join(path[:depth])
            if key in self.folders:
                parent = self.folders[key]
                continue
            name = path[depth - 1]
            q = (f"name = '{self._quote(name)}' and '{parent}' in parents and "
                 f"mimeType = '{FOLDER_MIME}' and trashed = false")
            status, _, raw = _http("GET", GOOGLE_FILES + "?" + urllib.parse.urlencode(
                {"q": q, "fields": "files(id)", "spaces": "drive"}), headers=self._auth())
            payload = _json(raw)
            if status != 200:
                raise CloudError(_error(status, payload))
            if payload.get("files"):
                folder_id = payload["files"][0]["id"]
            else:
                status, _, raw = _http("POST", GOOGLE_FILES + "?fields=id", {
                    "name": name, "mimeType": FOLDER_MIME, "parents": [parent]}, headers=self._auth())
                payload = _json(raw)
                if status not in (200, 201):
                    raise CloudError(_error(status, payload))
                folder_id = payload["id"]
            self.folders[key] = parent = folder_id
        return parent

    def upload(self, path, filename, data, mime):
        parent = self._folder(path)
        status, headers, raw = _http(
            "POST", GOOGLE_UPLOAD + "?uploadType=resumable&fields=id,webViewLink",
            {"name": filename, "parents": [parent]},
            headers={**self._auth(), "X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(len(data))},
        )
        if status != 200 or "location" not in headers:
            raise CloudError(_error(status, _json(raw)))
        status, _, raw = _http("PUT", headers["location"], data,
                               headers={"Content-Type": mime, "Content-Length": str(len(data))}, timeout=600)
        payload = _json(raw)
        if status not in (200, 201):
            raise CloudError(_error(status, payload))
        return payload["id"], payload.get("webViewLink") or f"https://drive.google.com/file/d/{payload['id']}/view"


class OneDrive(Drive):
    provider = ONEDRIVE

    @staticmethod
    def _path(parts: list[str]) -> str:
        return "/".join(urllib.parse.quote(p, safe="") for p in parts)

    def _folder(self, path: list[str]) -> None:
        for depth in range(1, len(path) + 1):
            key = "/".join(path[:depth])
            if key in self.folders:
                continue
            parent = path[: depth - 1]
            url = f"{GRAPH}/me/drive/root/children" if not parent else f"{GRAPH}/me/drive/root:/{self._path(parent)}:/children"
            status, _, raw = _http("POST", url, {
                "name": path[depth - 1], "folder": {}, "@microsoft.graph.conflictBehavior": "fail"}, headers=self._auth())
            if status not in (200, 201, 409):  # 409: it exists already
                raise CloudError(_error(status, _json(raw)))
            self.folders[key] = "ok"

    def upload(self, path, filename, data, mime):
        self._folder(path)
        target = self._path([*path, filename])
        status, _, raw = _http("POST", f"{GRAPH}/me/drive/root:/{target}:/createUploadSession",
                               {"item": {"@microsoft.graph.conflictBehavior": "rename"}}, headers=self._auth())
        payload = _json(raw)
        if status != 200 or "uploadUrl" not in payload:
            raise CloudError(_error(status, payload))
        upload_url, total = payload["uploadUrl"], len(data)
        start, payload = 0, {}
        while start < total or total == 0:
            chunk = data[start : start + MS_CHUNK]
            end = start + len(chunk) - 1
            status, _, raw = _http("PUT", upload_url, chunk, headers={
                "Content-Length": str(len(chunk)), "Content-Range": f"bytes {start}-{end}/{total}"}, timeout=600)
            payload = _json(raw)
            if status not in (200, 201, 202):
                raise CloudError(_error(status, payload))
            start = end + 1
            if total == 0:
                break
        if "id" not in payload:
            raise CloudError("upload did not finish")
        return payload["id"], payload.get("webUrl", "")


def client(provider: str, app: dict, tokens: dict, save_tokens, folder_cache: dict | None = None) -> Drive:
    cls = {GOOGLE: GoogleDrive, ONEDRIVE: OneDrive}.get(provider)
    if not cls:
        raise CloudError(f"Unknown provider {provider!r}")
    return cls(app, tokens, save_tokens, folder_cache)
