"""Proxies: the env file for systemd, CONNECT tunnelling, route fallback."""
from __future__ import annotations

import asyncio
import os
import socket
import unittest
from pathlib import Path
from unittest import mock

from fakes import BOT_ID, TOKEN, RocheTestCase, start_connect_proxy, start_gateway
from test_autostart import FakeSystem
from test_gateway import wait_for

from roche import autostart, config, daemon, gateway, hook, netenv, rest
from roche.store import Store
from roche.wsclient import WebSocket


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class EnvTest(RocheTestCase):
    def test_env_file_round_trip_is_private(self):
        values = {"HTTPS_PROXY": 'http://u:p"a\\ss@proxy:3128', "NO_PROXY": "localhost"}
        self.assertTrue(netenv.write_env_file(values))
        self.assertFalse(netenv.write_env_file(values))  # unchanged
        self.assertEqual(netenv.read_env_file(), values)
        self.assertEqual(os.stat(netenv.env_path()).st_mode & 0o777, 0o600)

    def test_snapshot_and_proxy_choice(self):
        env = {"HTTPS_PROXY": "http://proxy:3128", "NO_PROXY": "internal.example",
               "PATH": "/bin", "SSL_CERT_FILE": "/etc/ca.pem"}
        self.assertEqual(netenv.snapshot(env), {k: env[k] for k in
                                                ("HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE")})
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "proxy:3128",
                                          "NO_PROXY": "internal.example"}, clear=False):
            self.assertEqual(netenv.proxy_for("gateway.discord.gg"), "http://proxy:3128")
            self.assertIsNone(netenv.proxy_for("internal.example"))

    def test_mask_hides_credentials(self):
        self.assertEqual(netenv.mask("http://user:secret@proxy:3128"), "http://proxy:3128")
        self.assertEqual(netenv.mask(None), "direct")


class TunnelTest(unittest.TestCase):
    def test_websocket_through_connect_proxy_with_auth(self):
        heads = []

        async def main():
            async def handler(conn, path):
                await conn.send({"op": 10, "d": {"heartbeat_interval": 1}})
                await asyncio.sleep(0.5)

            gw, url = await start_gateway(handler)
            proxy, purl = await start_connect_proxy(heads)
            purl = purl.replace("http://", "http://alice:s%40cret@")
            ws = await WebSocket.connect(url + "/?v=10", proxy=purl)
            hello = await ws.recv()
            await ws.close()
            gw.close()
            proxy.close()
            return hello

        self.assertIn('"op": 10', asyncio.run(main()))
        self.assertTrue(heads[0].startswith("CONNECT 127.0.0.1:"))
        self.assertIn("Proxy-Authorization: Basic YWxpY2U6c0BjcmV0", heads[0])  # alice:s@cret

    def test_refused_connect_is_an_error(self):
        async def main():
            proxy, purl = await start_connect_proxy([], refuse=True)
            try:
                await WebSocket.connect("ws://127.0.0.1:9/", proxy=purl)
            finally:
                proxy.close()

        with self.assertRaises(netenv.ProxyError):
            asyncio.run(main())


class RouteFallbackTest(RocheTestCase):
    def run_gw(self, env):
        heads = []

        async def main():
            async def handler(conn, path):
                await conn.send({"op": 10, "d": {"heartbeat_interval": 45000}})
                await conn.recv()
                await conn.send({"op": 0, "s": 1, "t": "READY", "d": {
                    "session_id": "s", "user": {"id": BOT_ID, "username": "roche"}}})
                await wait_for(lambda: gw.session_id)
                gw.stop()
                await asyncio.sleep(0.5)

            server, url = await start_gateway(handler)
            proxy, purl = await start_connect_proxy(heads)
            values = {k: v.replace("$PROXY", purl) for k, v in env.items()}
            with mock.patch.dict(os.environ, values):
                gw = gateway.Gateway(config.load(), rest.Client(rest.TokenFileAuth(TOKEN)),
                                     Store(), TOKEN, gateway_url=url)
                code = await asyncio.wait_for(gw.run_forever(), 15)
            server.close()
            proxy.close()
            return code, gw

        code, gw = asyncio.run(main())
        return code, gw, heads

    def test_uses_the_proxy(self):
        code, gw, heads = self.run_gw({"HTTPS_PROXY": "$PROXY", "NO_PROXY": ""})
        self.assertEqual(code, 0)
        self.assertEqual(len(heads), 1)
        self.assertTrue(gw.route.startswith("http://127.0.0.1:"))

    def test_falls_back_to_direct_when_the_proxy_is_dead(self):
        dead = f"http://127.0.0.1:{free_port()}"
        code, gw, heads = self.run_gw({"HTTPS_PROXY": dead, "NO_PROXY": ""})
        self.assertEqual(code, 0)
        self.assertIsNone(gw.route)  # the dead proxy was skipped for a direct connection

    def test_gateway_url_fallback_when_rest_is_unreachable(self):
        gw = gateway.Gateway(config.load(), rest.Client(rest.TokenFileAuth(TOKEN),
                                                        base="http://127.0.0.1:9/api/v10"),
                             Store(), TOKEN)
        with mock.patch.dict(os.environ, {"ROCHE_GATEWAY_URL": ""}):
            gw.gateway_url = None
            url = asyncio.run(gw._url(False))
        self.assertEqual(url, gateway.DEFAULT_GATEWAY + "/?v=10&encoding=json")


class AutostartEnvTest(RocheTestCase):
    extra_config = {"autostart": True}

    def test_unit_reads_env_file_and_install_saves_it(self):
        self.assertIn(f"EnvironmentFile=-{netenv.env_path()}", autostart.unit_text())
        fake = FakeSystem()
        with mock.patch.object(autostart, "_run", fake), \
                mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy:3128"}):
            autostart.install()
        self.assertEqual(netenv.read_env_file()["HTTPS_PROXY"], "http://proxy:3128")

    def test_hook_updates_env_and_restarts_a_disconnected_service(self):
        fake = FakeSystem()
        with mock.patch.object(autostart, "_run", fake):
            autostart.install()
        gateway.write_status(state="reconnecting", pid=4242)
        with mock.patch.object(autostart, "_run", fake), \
                mock.patch.object(daemon, "alive_pid", return_value=4242), \
                mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy:3128"}):
            hook.tick(wait=0)
            self.assertTrue(fake.ran("systemctl", "restart", autostart.SERVICE))
            n = len(fake.ran("systemctl", "restart"))
            hook.tick(wait=0)  # env unchanged: no second restart
            self.assertEqual(len(fake.ran("systemctl", "restart")), n)

    def test_hook_reinstalls_an_outdated_unit(self):
        fake = FakeSystem()
        with mock.patch.object(autostart, "_run", fake):
            autostart.install()
        autostart.unit_path().write_text("# old unit without EnvironmentFile\n")
        with mock.patch.object(autostart, "_run", fake), \
                mock.patch.object(daemon, "alive_pid", return_value=4242):
            gateway.write_status(state="ready", pid=4242)
            hook.tick(wait=0)
        self.assertEqual(autostart.unit_path().read_text(), autostart.unit_text())
