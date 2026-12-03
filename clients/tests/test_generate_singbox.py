from contextlib import redirect_stderr
from io import StringIO
import os
import sys
from pathlib import Path
import tempfile
import json
import unittest
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from generate_singbox import (
    build, domain_suffixes, load_iplist_rule_set, parse_link, secure_write,
    warn_about_cidr_coverage,
)

LINK = ('vless://5f3877a8-19a2-4e7d-a90f-fc4af125c70b@203.0.113.10:443'
        '?encryption=none&flow=xtls-rprx-vision&security=reality&sni=www.example.com'
        '&fp=chrome&pbk=AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8&sid=abcd1234&type=tcp#test')

class ClientConfigTests(unittest.TestCase):
    def test_direct_by_default_on_every_platform(self):
        for platform in ("android", "ios", "macos", "windows", "linux"):
            with self.subTest(platform=platform):
                conf = build(parse_link(LINK), platform)
                self.assertEqual(conf["route"]["final"], "direct")
                self.assertEqual(conf["dns"]["final"], "local-dns")

    def test_selected_domains_use_proxy(self):
        conf = build(parse_link(LINK), "ios", proxy_domains=["openai.com"])
        self.assertIn({"domain_suffix": ["openai.com"], "action": "route",
                       "outbound": "proxy"}, conf["route"]["rules"])
        self.assertIn({"domain_suffix": ["openai.com"], "action": "route",
                       "server": "remote-dns"}, conf["dns"]["rules"])

    def test_process_rule_on_macos(self):
        conf = build(parse_link(LINK), "macos", proxy_processes=["Telegram"])
        self.assertIn({"process_name": ["Telegram"], "action": "route",
                       "outbound": "proxy"}, conf["route"]["rules"])

    def test_android_tun_protects_outbound_sockets_without_new_dns_fields(self):
        conf = build(parse_link(LINK), "android")
        self.assertTrue(conf["route"]["auto_detect_interface"])
        self.assertEqual(conf["inbounds"][0]["stack"], "gvisor")
        self.assertTrue(conf["inbounds"][0]["auto_route"])
        self.assertNotIn("dns_mode", conf["inbounds"][0])
        self.assertIn({"protocol": "dns", "action": "hijack-dns"},
                      conf["route"]["rules"])

    def test_ipv4_only_profile_keeps_selective_dns_and_routing(self):
        conn = parse_link(LINK)
        dual_stack = build(conn, "macos")
        ipv4 = build(conn, "macos", proxy_domains=["openai.com"], ipv4_only=True)
        self.assertEqual(len(dual_stack["inbounds"][0]["address"]), 2)
        self.assertEqual(dual_stack["dns"]["strategy"], "prefer_ipv4")
        self.assertEqual(ipv4["inbounds"][0]["address"], ["172.19.0.1/30"])
        self.assertEqual(ipv4["dns"]["strategy"], "ipv4_only")
        self.assertEqual(ipv4["dns"]["rules"][-1]["server"], "remote-dns")
        self.assertEqual(ipv4["dns"]["final"], "local-dns")
        self.assertEqual(ipv4["route"]["final"], "direct")

    def test_suffixes_include_apex(self):
        # sing-box 1.9+: a suffix WITHOUT leading dot matches apex and subdomains.
        self.assertEqual(domain_suffixes(["openai.com", "*.openai.com"]), ["openai.com"])

    def test_iplist_selected_rules_route_proxy_and_dns(self):
        sample = {
            "version": 1,
            "rules": [
                {"domain": ["youtube.com", "chatgpt.com"],
                 "domain_suffix": [".youtube.com", ".chatgpt.com"]},
                {"ip_cidr": ["203.0.113.0/24"]}
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ip-list.json"
            path.write_text(json.dumps(sample), encoding="utf-8")
            selected = load_iplist_rule_set(path)
        for platform in ("android", "ios", "macos", "windows", "linux"):
            with self.subTest(platform=platform):
                conf = build(parse_link(LINK), platform, iplist_rules=selected)
                self.assertEqual(conf["route"]["final"], "direct")
                self.assertIn({
                    "type": "logical", "mode": "or",
                    "rules": [
                        {"domain": ["youtube.com", "chatgpt.com"]},
                        {"domain_suffix": [".youtube.com", ".chatgpt.com"]}
                    ],
                    "action": "route", "outbound": "proxy"
                }, conf["route"]["rules"])
                self.assertIn({
                    "ip_cidr": ["203.0.113.0/24"],
                    "action": "route", "outbound": "proxy"
                }, conf["route"]["rules"])
                self.assertIn({
                    "type": "logical", "mode": "or",
                    "rules": [
                        {"domain": ["youtube.com", "chatgpt.com"]},
                        {"domain_suffix": [".youtube.com", ".chatgpt.com"]}
                    ],
                    "action": "route", "server": "remote-dns"
                }, conf["dns"]["rules"])

    def test_iplist_rejects_wrong_and_empty_formats(self):
        for sample in (
            {"hostname": "youtube.com", "ip": ""},  # Amnezia export
            {"version": 1, "rules": []},
            {"version": 1, "rules": [{"outbound": "direct"}]},
            {"version": 5, "rules": [{"ip_cidr": ["203.0.113.0/33"]}]},
        ):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "bad.json"
                path.write_text(json.dumps(sample), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_iplist_rule_set(path)

    def test_broad_cidr_warning_counts_overlaps_once(self):
        stderr = StringIO()
        with redirect_stderr(stderr):
            warn_about_cidr_coverage([
                {"ip_cidr": ["2.0.0.0/7", "2.0.0.0/8"]},
                {"ip_cidr": ["4.0.0.0/8", "2001:db8::/32"]},
            ])
        self.assertIn("1.17% of IPv4 space", stderr.getvalue())
        self.assertNotIn("IPv6", stderr.getvalue())

    def test_secure_write_preserves_concurrently_created_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "profile.json"
            link = os.link

            def publish_after_other_writer(source, destination):
                output.write_text("other profile", encoding="utf-8")
                link(source, destination)

            with mock.patch("generate_singbox.os.link", publish_after_other_writer):
                with self.assertRaises(FileExistsError):
                    secure_write(output, "new profile")
            self.assertEqual(output.read_text(encoding="utf-8"), "other profile")
            self.assertEqual(list(Path(tmp).iterdir()), [output])

    def test_secure_write_updates_the_same_path_when_requested(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "profile.json"
            secure_write(output, "old profile")
            secure_write(output, "updated profile", overwrite=True)
            self.assertEqual(output.read_text(encoding="utf-8"), "updated profile")
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(Path(tmp).iterdir()), [output])

    def test_no_app_rule_on_ios(self):
        with self.assertRaises(ValueError):
            build(parse_link(LINK), "ios", proxy_apps=["org.telegram.messenger"])

    def test_idna(self):
        self.assertEqual(domain_suffixes(["пример.рф"]), ["xn--e1afmkfd.xn--p1ai"])

if __name__ == "__main__":
    unittest.main()
