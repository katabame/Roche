"""Network environment: HTTP proxies and CA settings.

The Muse VM may reach the internet only through an HTTP proxy named in
environment variables that its shells and hooks get but a systemd
service does not. Roche keeps a copy of those variables in
``$ROCHE_HOME/env`` (mode 600, read by the systemd unit through
EnvironmentFile) and tunnels the Gateway WebSocket through the proxy with
HTTP CONNECT. urllib (the REST client) reads the same variables itself.
"""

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


# -- choosing proxy credentials that work ------------------------------------------
# On the Muse VM the proxy's credentials differ between the hook and the
# worker's shell, and the hook's change every few seconds and may stop
# working once the hook is gone. So every roche process run from a shell
# or a hook leaves its settings in ``$ROCHE_HOME/proxies.json`` (mode
# 600), one entry per source, and the daemon tries them in turn when it
# connects (``choose``), keeping the one that works.

SOURCES = ("shell", "hook")
FOLLOW = False  # set by the daemon: re-pick settings when the proxy refuses
_start_snapshot: dict = {}
_lock = __import__("threading").Lock()


def sources_path():
    return config.home() / "proxies.json"


def _read_sources() -> dict:
    import json

    try:
        data = json.loads(sources_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def shape(values: dict) -> dict:
    """``values`` without the user and password of proxy URLs: what
    changes when the proxy itself changes, not only its credentials."""
    out = {}
    for k, v in values.items():
        if "PROXY" in k.upper() and not k.upper().startswith("NO_"):
            v = mask(v if "://" in v else "http://" + v)
        out[k] = v
    return out


def remember(source: str, environ=None, now: float | None = None) -> bool:
    """Keep this process's proxy settings as ``source``; True if changed."""
    import json
    import time

    snap = snapshot(environ)
    if not any("PROXY" in k.upper() and not k.upper().startswith("NO_") for k in snap):
        return False
    with _lock:
        data = _read_sources()
        if (data.get(source) or {}).get("vars") == snap:
            return False
        data[source] = {"at": time.time() if now is None else now, "vars": snap}
        config.ensure_home()
        config.atomic_write(sources_path(), json.dumps(data), mode=0o600)
    return True


def mark_good(source: str) -> None:
    import json
    import time

    with _lock:
        data = _read_sources()
        if data.get("good", {}).get("source") == source:
            return
        data["good"] = {"source": source, "at": time.time()}
        config.atomic_write(sources_path(), json.dumps(data), mode=0o600)


def candidates(prefer: str | None = None) -> list[tuple[str, dict]]:
    """[(source, vars)] to try: ``prefer`` first, then the newest; the
    settings the daemon started with and the systemd env file last.
    Identical settings are tried once."""
    data = _read_sources()
    prefer = prefer or (data.get("good") or {}).get("source")
    kept = sorted(((s, e) for s, e in data.items() if s in SOURCES and isinstance(e, dict)),
                  key=lambda se: -se[1].get("at", 0))
    out = [(s, e.get("vars") or {}) for s, e in kept]
    out += [("start", _start_snapshot), ("service", read_env_file())]
    out.sort(key=lambda sv: sv[0] != prefer)  # stable: prefer first
    seen, uniq = [], []
    for s, v in out:
        if v and v not in seen:
            seen.append(v)
            uniq.append((s, v))
    return uniq


def apply(values: dict) -> None:
    for k in VARS:
        os.environ.pop(k, None)
    os.environ.update(values)


def probe(host: str, port: int = 443, timeout: float = 10.0) -> str | None:
    """Can the current settings open a tunnel to ``host``? None if yes
    (or no proxy is set), else why not."""
    proxy = proxy_for(host)
    if not proxy:
        return None
    try:
        connect_tunnel(proxy, host, port, timeout).close()
    except OSError as e:
        return str(e)
    return None


def choose(host: str = "discord.com", prefer: str | None = None, port: int = 443) -> str | None:
    """Put the first settings that can reach ``host`` in os.environ and
    return their source; None (settings left as they were) when none can."""
    import logging

    log = logging.getLogger("roche.netenv")
    before = snapshot()
    for source, values in candidates(prefer):
        apply(values)
        why = probe(host, port)
        if why is None:
            mark_good(source)
            return source
        log.warning("proxy settings from %s refused (%s)", source, why[:120])
    apply(before)
    return None


def start_following() -> None:
    """For the daemon: remember the settings it was started with."""
    global FOLLOW, _start_snapshot
    FOLLOW = True
    _start_snapshot = snapshot()
