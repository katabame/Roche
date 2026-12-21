"""Proxies: the env file for systemd, CONNECT tunnelling, route fallback."""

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


# -- proxy credentials that change (the Muse VM since 2026-12) ------------------------------
class CredentialChoiceTest(RocheTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, netenv, "FOLLOW", False)
        self.addCleanup(setattr, netenv, "_start_snapshot", {})
        saved = {k: os.environ[k] for k in netenv.VARS if k in os.environ}
        self.addCleanup(netenv.apply, saved)

    def proxy_env(self, purl, password):
        return {"HTTPS_PROXY": purl.replace("http://", f"http://muse:{password}@"), "NO_PROXY": ""}

    def test_remember_keeps_one_private_entry_per_source(self):
        self.assertFalse(netenv.remember("shell", {"PATH": "/bin"}))  # no proxy: nothing kept
        self.assertTrue(netenv.remember("shell", {"HTTPS_PROXY": "http://a:1@p:3128"}, now=10))
        self.assertFalse(netenv.remember("shell", {"HTTPS_PROXY": "http://a:1@p:3128"}, now=20))
        self.assertTrue(netenv.remember("hook", {"HTTPS_PROXY": "http://a:2@p:3128"}, now=30))
        self.assertEqual(os.stat(netenv.sources_path()).st_mode & 0o777, 0o600)
        self.assertEqual([s for s, _ in netenv.candidates()], ["hook", "shell"])  # newest first
        self.assertEqual([s for s, _ in netenv.candidates("shell")], ["shell", "hook"])
        self.assertEqual(netenv.shape({"HTTPS_PROXY": "http://a:1@p:3128"}),
                         netenv.shape({"HTTPS_PROXY": "http://b:9@p:3128"}))

    def test_choose_skips_settings_the_proxy_refuses(self):
        heads = []
        src = chosen = again = None

        def probe(host, port_=443, timeout=10.0):
            proxy = netenv.proxy_for(host)
            try:
                netenv.connect_tunnel(proxy, host, self.port, timeout).close()
            except OSError as e:
                return str(e)
            return None

        async def run():
            nonlocal src, chosen, again
            proxy, purl = await start_connect_proxy(heads, password="good")
            target = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
            self.port = target.sockets[0].getsockname()[1]
            netenv.remember("shell", self.proxy_env(purl, "good"), now=1)
            netenv.remember("hook", self.proxy_env(purl, "stale"), now=2)
            with mock.patch.object(netenv, "probe", probe):
                src = await asyncio.to_thread(netenv.choose, "127.0.0.1")
            chosen = os.environ.get("HTTPS_PROXY", "")
            again = netenv.candidates()[0][0]
            proxy.close()
            target.close()

        asyncio.run(run())
        self.assertEqual(src, "shell")
        self.assertIn(":good@", chosen)
        self.assertEqual(again, "shell")  # remembered as the one that works
        self.assertEqual(sum("CONNECT" in h for h in heads), 2)  # stale tried once, then good

    def test_gateway_reconnects_with_fresh_credentials(self):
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
            proxy, purl = await start_connect_proxy(heads, password="good")
            # started (by systemd) with stale credentials; the shell's work
            netenv.remember("shell", self.proxy_env(purl, "good"))
            with mock.patch.dict(os.environ, self.proxy_env(purl, "stale")):
                netenv.start_following()
                gw = gateway.Gateway(config.load(), rest.Client(rest.TokenFileAuth(TOKEN)),
                                     Store(), TOKEN, gateway_url=url)
                code = await asyncio.wait_for(gw.run_forever(), 15)
            server.close()
            proxy.close()
            return code, gw

        code, gw = asyncio.run(main())
        self.assertEqual(code, 0)
        self.assertEqual(gw.net_source, "shell")
        self.assertIn(":good@", gw.route)
        self.assertEqual(gateway.daemon_status().get("proxy_source"), "shell")

    def test_cli_remembers_the_shell_but_not_spawned_or_daemon_runs(self):
        from roche import cli

        env = {"HTTPS_PROXY": "http://w:shellpw@p:3128"}
        with mock.patch.dict(os.environ, {**env, "ROCHE_SPAWNED": "1"}):
            cli._remember_shell_proxy(["status"])
        self.assertEqual(netenv.candidates(), [])
        with mock.patch.dict(os.environ, env):
            os.environ.pop("ROCHE_SPAWNED", None)
            cli._remember_shell_proxy(["run-gateway"])
            self.assertEqual(netenv.candidates(), [])
            cli._remember_shell_proxy(["status"])
        self.assertEqual(netenv.candidates()[0], ("shell", env))


class HookEnvChurnTest(RocheTestCase):
    extra_config = {"autostart": True}

    def test_changing_credentials_do_not_restart_the_daemon(self):
        fake = FakeSystem()
        with mock.patch.object(autostart, "_run", fake), \
                mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://h:1@proxy:3128"}):
            autostart.install()
        gateway.write_status(state="starting", pid=4242)
        with mock.patch.object(autostart, "_run", fake), \
                mock.patch.object(daemon, "alive_pid", return_value=4242):
            for i in range(2, 6):  # a new password every tick
                with mock.patch.dict(os.environ, {"HTTPS_PROXY": f"http://h:{i}@proxy:3128"}):
                    hook.tick(wait=0)
        self.assertEqual(fake.ran("systemctl", "restart"), [])
        self.assertEqual(netenv.read_env_file()["HTTPS_PROXY"], "http://h:1@proxy:3128")
        self.assertEqual(netenv.candidates()[0], ("hook", {"HTTPS_PROXY": "http://h:5@proxy:3128"}))

    def test_a_new_proxy_restarts_at_most_once_in_ten_minutes(self):
        fake = FakeSystem()
        with mock.patch.object(autostart, "_run", fake), \
                mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy:3128"}):
            autostart.install()
        gateway.write_status(state="reconnecting", pid=4242)
        with mock.patch.object(autostart, "_run", fake), \
                mock.patch.object(daemon, "alive_pid", return_value=4242):
            for host in ("proxy2", "proxy3"):
                with mock.patch.dict(os.environ, {"HTTPS_PROXY": f"http://{host}:3128"}):
                    hook.tick(wait=0)
        self.assertEqual(len(fake.ran("systemctl", "restart")), 1)
