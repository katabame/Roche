"""Discord REST API v10 client (standard library only).

Two ways to authenticate:

- TokenFileAuth: the token in $ROCHE_HOME/token (mode 600). Needed by the
  gateway daemon, which must log in with the real token.
- VaultAuth: Muse's registered connection. The helper puts a surrogate in
  the Authorization header and Muse swaps in the real value on egress to
  discord.com only. The stored value must be the WHOLE header value,
  "Bot <token>": a surrogate inside a larger string is not swapped.

Redirects are refused on every request so the credential never follows
one to another host.
"""

import http.client
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from roche import __version__, config

API_BASE = "https://discord.com/api/v10"
ALLOWED_HOSTS = ["discord.com"]
VAULT_HELPERS = "/opt/muse/skills/custom-connector-setup/bin"
USER_AGENT = f"DiscordBot (https://discord.com/developers/docs, {__version__}) roche"
# Anything shaped like a Discord bot token (id.timestamp.hmac).
TOKEN_SHAPE = re.compile(r"[A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6,7}\.[A-Za-z0-9_-]{27,}")


class DiscordError(Exception):
    def __init__(self, status: int, body, method: str = "", path: str = ""):
        self.status = status
        self.body = body
        self.method = method
        self.path = path
        msg = body.get("message") if isinstance(body, dict) else str(body)[:200]
        super().__init__(f"{method} {path} -> HTTP {status}: {msg}")


class AuthError(Exception):
    pass


def read_token_file(path=None) -> str:
    path = path or config.token_path()
    try:
        raw = open(path, encoding="utf-8").read()
    except FileNotFoundError as e:
        raise AuthError(f"no token at {path}: run `roche connect` first") from e
    return normalize_token(raw)


def normalize_token(raw: str) -> str:
    tok = raw.strip().strip('"').strip("'").strip()
    if tok.lower().startswith("bot "):
        tok = tok[4:].strip()
    return tok


class TokenFileAuth:
    name = "token-file"

    def __init__(self, token: str | None = None):
        self._token = token if token is not None else read_token_file()

    @property
    def token(self) -> str:
        return self._token

    def apply(self, request: urllib.request.Request) -> None:
        request.add_header("Authorization", f"Bot {self._token}")

    def read(self, response) -> bytes:
        return response.read()


class VaultAuth:
    name = "vault"
    token = None

    def __init__(self, credential: str):
        self.credential = credential
        if VAULT_HELPERS not in sys.path:
            sys.path.insert(0, VAULT_HELPERS)
        try:
            import dynamic_credentials  # type: ignore
        except ImportError as e:
            raise AuthError(
                "vault auth needs Muse's dynamic_credentials helper "
                f"({VAULT_HELPERS}); use auth token-file outside Muse") from e
        self._dc = dynamic_credentials

    def apply(self, request: urllib.request.Request) -> None:
        self._dc.add_surrogate_to_request(request, self.credential,
                                          allowed_hosts=ALLOWED_HOSTS)

    def read(self, response) -> bytes:
        return self._dc.read_response_body(response)


def make_auth(cfg) -> TokenFileAuth | VaultAuth:
    if cfg.auth == "vault":
        return VaultAuth(cfg["credential"])
    return TokenFileAuth()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code,
                                     "redirect refused", headers, fp)


class Client:
    def __init__(self, auth, base: str | None = None, timeout: float = 20.0):
        self.auth = auth
        self.base = (base or os.environ.get("ROCHE_API_BASE") or API_BASE).rstrip("/")
        if self.base != API_BASE and isinstance(auth, VaultAuth):
            raise AuthError("vault auth only talks to discord.com")
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect())

    def request(self, method: str, path: str, body=None, query: dict | None = None,
                retries: int = 3, files: list | None = None):
        """``files``: [(filename, bytes, content_type)], sent as
        multipart/form-data with ``body`` as payload_json."""
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        content_type = "application/json"
        if files:
            data, content_type = encode_multipart(body or {}, files)
        else:
            data = json.dumps(body).encode() if body is not None else None
        reselected = False
        for attempt in range(retries + 1):
            req = urllib.request.Request(url, data=data, method=method)
            req.add_header("User-Agent", USER_AGENT)
            if data is not None:
                req.add_header("Content-Type", content_type)
            self.auth.apply(req)
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    raw = self.auth.read(resp)
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as e:
                raw = e.read() if e.fp else b""
                try:
                    payload = json.loads(raw) if raw else {}
                except ValueError:
                    payload = {"message": raw.decode("utf-8", "replace")[:300]}
                if e.code == 429 and attempt < retries:
                    wait = float(payload.get("retry_after") or e.headers.get("Retry-After") or 1)
                    time.sleep(min(wait, 30) + 0.1)
                    continue
                if e.code >= 500 and attempt < retries:
                    time.sleep(2 ** attempt + random.random())
                    continue
                raise DiscordError(e.code, payload, method, path) from None
            except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
                # OSError covers ssl.SSLError and resets while reading the
                # body; HTTPException an IncompleteRead; ValueError a body
                # cut short (bad JSON). All are network trouble.
                from roche import netenv

                if netenv.FOLLOW and not reselected and "407" in str(e):
                    # The daemon's proxy credentials went stale: pick
                    # settings that work and send once more. Nothing was
                    # sent past the proxy, so a POST is safe to repeat.
                    reselected = True
                    if netenv.choose(urllib.parse.urlsplit(url).hostname or "discord.com"):
                        continue
                if attempt < retries and method == "GET":
                    time.sleep(2 ** attempt + random.random())
                    continue
                raise DiscordError(0, {"message": f"network error: {e}"}, method, path) from None
        raise AssertionError("unreachable")

    # Convenience wrappers ------------------------------------------------
    def get(self, path, **query):
        return self.request("GET", path, query=query or None)

    def post(self, path, body=None, files=None):
        return self.request("POST", path, body if body is not None else {}, files=files)


def encode_multipart(payload: dict, files: list) -> tuple[bytes, str]:
    """Discord's message upload: payload_json plus files[n] parts, with
    ``attachments`` naming each file by its index."""
    payload = dict(payload)
    payload["attachments"] = [{"id": i, "filename": name}
                              for i, (name, _, _) in enumerate(files)]
    boundary = "roche-" + os.urandom(12).hex()
    out = bytearray()

    def part(headers: str, content: bytes) -> None:
        out.extend(f"--{boundary}\r\n{headers}\r\n\r\n".encode())
        out.extend(content)
        out.extend(b"\r\n")

    part('Content-Disposition: form-data; name="payload_json"\r\n'
         "Content-Type: application/json", json.dumps(payload).encode())
    for i, (name, content, ctype) in enumerate(files):
        safe = name.replace('"', "_").replace("\r", "_").replace("\n", "_")
        part(f'Content-Disposition: form-data; name="files[{i}]"; filename="{safe}"\r\n'
             f"Content-Type: {ctype}", content)
    out.extend(f"--{boundary}--\r\n".encode())
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def scrub_secrets(text: str, token: str | None) -> str | None:
    """Why ``text`` must not be sent, or None when it is clean."""
    if TOKEN_SHAPE.search(text):
        return "it contains something shaped like a Discord token"
    if token:
        squashed = re.sub(r"[^A-Za-z0-9]", "", text)
        tok_sq = re.sub(r"[^A-Za-z0-9]", "", token)
        if token in text or token[::-1] in text or (tok_sq and tok_sq in squashed):
            return "it contains the bot token"
    return None
