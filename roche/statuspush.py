"""Sending the status page to a web page of the owner's (a Cloudflare
Worker, see worker/README.md), where people log in with Discord to see it.

The Muse VM can reach out but nobody can reach in, so Roche pushes: every
``status_push.every_minutes`` the hook starts ``roche status-page --push``
in the background, which POSTs the page (with the words of messages left
out) to ``<url>/push``, signed with a secret only Roche and the Worker
know: HMAC-SHA256 over ``"<unix time>." + body``, hex, in the
``X-Roche-Signature`` header with the time in ``X-Roche-Timestamp``. The
Worker refuses anything unsigned or more than five minutes off.

The secret is handled like the bot token: written to a file by the Muse,
moved into ``$ROCHE_HOME/status-push-secret`` (mode 600) with
``roche status-page --secret-file``, never printed or logged.
"""
import hashlib
import hmac
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from roche import __version__, config, journal
from roche.store import Store

MIN_SECRET = 32
TIMEOUT = 20.0


class PushError(Exception):
    pass


def secret_path():
    return config.home() / "status-push-secret"


def read_secret() -> str | None:
    try:
        s = secret_path().read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return s or None


def set_secret_from_file(path: str) -> None:
    """Move a pasted secret into place (the file given is deleted)."""
    src = os.path.expanduser(path)
    try:
        secret = open(src, encoding="utf-8").read().strip()
    except FileNotFoundError:
        raise PushError(f"{path} does not exist") from None
    if len(secret) < MIN_SECRET or any(c.isspace() for c in secret):
        raise PushError(f"the secret must be at least {MIN_SECRET} characters with no spaces "
                        "(make one with `openssl rand -hex 32`)")
    config.ensure_home()
    config.atomic_write(secret_path(), secret + "\n", mode=0o600)
    try:
        os.unlink(src)
    except OSError:
        pass


def sign(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def check_url(url: str) -> str | None:
    """Why ``url`` cannot be pushed to (or None)."""
    u = urllib.parse.urlsplit(url)
    local = u.hostname in ("127.0.0.1", "localhost")
    if u.scheme != "https" and not (u.scheme == "http" and local):
        return "status_push.url must start with https://"
    if not u.hostname or u.query or u.fragment:
        return "status_push.url must be the Worker's address, like https://roche-status.example.workers.dev"
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


def push(cfg, page: str, now: float | None = None) -> dict:
    """POST the page; records the outcome in the state and returns it."""
    now = time.time() if now is None else now
    url = cfg["status_push"]["url"].rstrip("/")
    try:
        why = check_url(url) if url else "status_push.url is empty"
        if why:
            raise PushError(why)
        secret = read_secret()
        if not secret:
            raise PushError("no secret: `roche status-page --secret-file <file>` first")
        body = page.encode()
        ts = str(int(now))
        req = urllib.request.Request(url + "/push", data=body, method="POST")
        req.add_header("Content-Type", "text/html; charset=utf-8")
        req.add_header("User-Agent", f"Roche/{__version__}")
        req.add_header("X-Roche-Timestamp", ts)
        req.add_header("X-Roche-Signature", sign(secret, ts, body))
        try:
            with urllib.request.build_opener(_NoRedirect()).open(req, timeout=TIMEOUT) as resp:
                resp.read()
        except urllib.error.HTTPError as e:
            raise PushError(f"the page refused it: HTTP {e.code}") from None
        except (urllib.error.URLError, OSError) as e:
            raise PushError(f"network error: {getattr(e, 'reason', e)}") from None
        rec = {"at": now, "ok": True, "bytes": len(body)}
    except PushError as e:
        rec = {"at": now, "ok": False, "error": str(e)[:200]}
    with Store().transaction() as tx:
        prev = tx.state.get("status_push") or {}
        rec["spawned"] = prev.get("spawned", 0)
        if not rec["ok"] and prev.get("ok", True):
            journal.record("report-status-push-failed", "status-push", error=rec["error"])
        tx.state["status_push"] = rec
    return rec


def due(cfg, state: dict, now: float) -> bool:
    sp = cfg["status_push"]
    if not sp["enabled"] or not sp["url"]:
        return False
    last = (state.get("status_push") or {}).get("spawned", 0)
    return now - last >= sp["every_minutes"] * 60


def mark_spawned(store, now: float) -> None:
    with store.transaction() as tx:
        tx.state.setdefault("status_push", {})["spawned"] = now
