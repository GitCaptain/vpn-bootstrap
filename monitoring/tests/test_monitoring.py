import io
import ipaddress
import json
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import common
import home
import server


def ping_url():
    return f"https://hc-ping.com/{uuid4()}"


def watchcat_ping_url():
    return f"https://watchcat.io/p/cron/{uuid4().hex}"


class MonitoringTests(unittest.TestCase):
    def test_only_base_https_healthchecks_urls_are_valid(self):
        url = ping_url()
        self.assertEqual(common.ping_urls({"xray": url}, server.NAMES), {"xray": url})
        for invalid in (url + "/fail", url + "?rid=secret", url.replace("https:", "http:"),
                        url.replace("hc-ping.com", "hc-ping.com.example.org")):
            with self.assertRaises(common.ProbeError):
                common.ping_urls({"xray": invalid}, server.NAMES)
        with self.assertRaises(common.ProbeError):
            common.ping_urls({"xray": url, "vps": url}, server.NAMES)

    def test_watchcat_and_healthchecks_urls_can_share_a_configuration(self):
        watchcat = watchcat_ping_url()
        urls = {"xray": watchcat, "vps": "https://hc-ping.com/project-key/vpn-vps"}
        self.assertEqual(common.ping_urls(urls, server.NAMES), urls)

        for invalid in (
            watchcat + "/start",
            watchcat + "/fail",
            watchcat + "?token=other",
            watchcat + "#fragment",
            watchcat.replace("https:", "http:"),
            watchcat.replace("watchcat.io", "watchcat.io.example.org"),
            watchcat.replace("watchcat.io", "user@watchcat.io"),
            watchcat.replace("watchcat.io", "watchcat.io:443"),
        ):
            with self.assertRaises(common.ProbeError):
                common.ping_urls({"xray": invalid}, server.NAMES)
        with self.assertRaises(common.ProbeError):
            common.ping_urls({"xray": watchcat, "vps": watchcat}, server.NAMES)

    def test_heartbeat_has_empty_payload_and_redacts_connection_errors(self):
        url = ping_url()
        with mock.patch.object(common, "build_opener") as builder:
            response = builder.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b"OK"
            common.heartbeat(url)
            request = builder.return_value.open.call_args.args[0]
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.data, b"")
            self.assertEqual(request.get_header("User-agent"), "vpn-bootstrap-monitor/1")
            builder.return_value.open.side_effect = OSError(url)
            with self.assertRaises(common.ProbeError) as caught:
                common.heartbeat(url)
            self.assertNotIn(url, str(caught.exception))

    def test_watchcat_heartbeat_uses_get_and_accepts_empty_success(self):
        url = watchcat_ping_url()
        with mock.patch.object(common, "build_opener") as builder:
            response = builder.return_value.open.return_value.__enter__.return_value
            response.status = 204
            common.heartbeat(url)
            request = builder.return_value.open.call_args.args[0]
            self.assertEqual(request.get_method(), "GET")
            self.assertIsNone(request.data)
            response.read.assert_not_called()

            response.status = 302
            with self.assertRaises(common.ProbeError) as caught:
                common.heartbeat(url)
            self.assertNotIn(url, str(caught.exception))

    def test_failed_probe_sends_no_heartbeat_and_leaves_other_checks_running(self):
        failing = mock.Mock(side_effect=common.ProbeError("unhealthy"))
        healthy = mock.Mock()
        urls = {"xray": ping_url(), "vps": watchcat_ping_url()}
        with mock.patch.object(common, "heartbeat") as heartbeat, redirect_stdout(io.StringIO()) as log:
            self.assertEqual(common.run_checks({"xray": failing, "vps": healthy}, urls), 1)
        heartbeat.assert_called_once_with(urls["vps"])
        self.assertIn("xray: unhealthy", log.getvalue())
        self.assertFalse(any(url in log.getvalue() for url in urls.values()))

    def test_server_installs_private_config_and_timer_without_urls_in_unit(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(io.StringIO()):
            root = Path(temporary)
            urls = {"vps": ping_url()}
            systemd = root / "systemd"
            systemd.mkdir()
            settings = root / "etc" / "healthchecks.json"
            with mock.patch.multiple(server, INSTALL_DIR=root / "program", CONFIG_DIR=settings.parent,
                                     SYSTEMD_DIR=systemd, CONFIG=settings), \
                    mock.patch.object(server.os, "geteuid", return_value=0), \
                    mock.patch.object(server, "output") as systemctl:
                server.install(urls)
            self.assertEqual(json.loads(settings.read_text()), urls)
            self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(urls["vps"], (systemd / "vpn-monitor.service").read_text())
            systemctl.assert_called_with("systemctl", "enable", "--now", "vpn-monitor.timer")

    def test_server_dry_run_never_sends_pings(self):
        with mock.patch.object(server, "check_disk") as probe, \
                mock.patch.object(common, "heartbeat") as heartbeat, redirect_stdout(io.StringIO()):
            self.assertEqual(server.perform({"vps": ping_url()}, send=False), 0)
        probe.assert_called_once()
        heartbeat.assert_not_called()

    def test_server_can_run_checks_without_ping_urls(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(io.StringIO()):
            settings = Path(temporary) / "checks.json"
            common.write_file(settings, b'{"vps": null}')
            checks = server.get_checks(settings)
            with mock.patch.object(server, "STATE", settings.with_name("container-state.json")), \
                    mock.patch.object(server, "check_disk") as probe, \
                    mock.patch.object(common, "heartbeat") as heartbeat:
                self.assertEqual(server.perform(checks, send=True), 0)
            probe.assert_called_once()
            heartbeat.assert_not_called()

    def test_home_awg_routes_only_inside_the_temporary_network(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "test.conf"
            common.write_file(profile, b"[Interface]\nAddress=10.4.0.2/32, fd00::2/128\n[Peer]\n")
            expected = ipaddress.IPv4Address("203.0.113.10")
            keeper = mock.MagicMock()
            keeper.__enter__.return_value = keeper
            keeper.stdout.readline.return_value = b"ready\n"
            keeper.pid = 42
            with mock.patch.object(home.sys, "platform", "linux"), \
                    mock.patch.object(home.os, "geteuid", return_value=0), \
                    mock.patch.object(home.subprocess, "Popen", return_value=keeper), \
                    mock.patch.object(home.select, "select", return_value=([keeper.stdout], [], [])), \
                    mock.patch.object(home, "command", return_value=subprocess.CompletedProcess([], 0)), \
                    mock.patch.object(home, "output", return_value=b"[Interface]\n") as call, \
                    mock.patch.object(home, "expect_exit") as probe, mock.patch.object(home, "stop"):
                home.probe_awg(profile, expected)
        routes = [item.args for item in call.call_args_list if "route" in item.args]
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0][:5], ("nsenter", "--target", "42", "--net", "--"))
        probe.assert_called_once_with(expected, prefix=routes[0][:5])


if __name__ == "__main__":
    unittest.main()
