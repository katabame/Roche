"""Network environment: HTTP proxies and CA settings.

The Muse VM may reach the internet only through an HTTP proxy named in
environment variables that its shells and hooks get but a systemd
service does not. Roche keeps a copy of those variables in
``$ROCHE_HOME/env`` (mode 600, read by the systemd unit through
EnvironmentFile) and tunnels the Gateway WebSocket through the proxy with
HTTP CONNECT. urllib (the REST client) reads the same variables itself.
"""
from __future__ import annotations

import base64
import os
import socket
import urllib.parse
import urllib.request

from roche import config

VARS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY",
        "all_proxy", "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")


class ProxyError(OSError):
    pass


def env_path():
    return config.home() / "env"


def snapshot(environ=None) -> dict:
    environ = os.environ if environ is None else environ
    return {k: environ[k] for k in VARS if environ.get(k)}


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def read_env_file() -> dict:
    out = {}
    try:
        lines = env_path().read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return out
    for line in lines:
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] == '"':
            v = v[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        out[k.strip()] = v
    return out


def write_env_file(values: dict) -> bool:
    """Save ``values``; True when the file changed."""
    if read_env_file() == values and env_path().exists():
        return False
    text = "# Network settings for the roche systemd service (written by roche).\n"
    text += "".join(f"{k}={_quote(v)}\n" for k, v in sorted(values.items()))
    config.ensure_home()
    config.atomic_write(env_path(), text, mode=0o600)
    return True


def mask(url: str | None) -> str:
    """A proxy URL without its password, for logs."""
    if not url:
        return "direct"
    u = urllib.parse.urlsplit(url)
    host = u.hostname or "?"
    return f"{u.scheme}://{host}" + (f":{u.port}" if u.port else "")


def proxy_for(host: str, scheme: str = "https") -> str | None:
    """The proxy URL to reach ``host`` with, from the environment, or None."""
    proxies = urllib.request.getproxies_environment()
    if urllib.request.proxy_bypass_environment(host, proxies):
        return None
    url = proxies.get(scheme) or proxies.get("all")
    if not url:
        return None
    if "://" not in url:
        url = "http://" + url
    return url


def connect_tunnel(proxy_url: str, host: str, port: int, timeout: float) -> socket.socket:
    """A TCP socket to ``host:port`` through an HTTP proxy (CONNECT).
    Blocking; run it in a thread."""
    u = urllib.parse.urlsplit(proxy_url)
    if u.scheme not in ("http", ""):
        raise ProxyError(f"unsupported proxy scheme {u.scheme!r} (only http:// proxies)")
    sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
    try:
        req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
        if u.username:
            cred = f"{urllib.parse.unquote(u.username)}:{urllib.parse.unquote(u.password or '')}"
            req += "Proxy-Authorization: Basic " + base64.b64encode(cred.encode()).decode() + "\r\n"
        sock.sendall((req + "\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(1)
            if not chunk:
                raise ProxyError("proxy closed the connection during CONNECT")
            head += chunk
            if len(head) > 16384:
                raise ProxyError("proxy sent an oversized CONNECT response")
        status = head.split(b"\r\n", 1)[0].decode("latin-1")
        parts = status.split(" ", 2)
        if len(parts) < 2 or parts[1] != "200":
            raise ProxyError(f"proxy refused CONNECT {host}:{port}: {status}")
        sock.settimeout(None)
        return sock
    except BaseException:
        sock.close()
        raise
