#!/usr/bin/env python3
"""Probe Xray and AmneziaWG from outside the VPN server."""

import argparse
import ipaddress
import json
import os
from pathlib import Path
import secrets
import select
import socket
import subprocess
import sys
import tempfile
import time

from common import ProbeError, command, output, ping_urls, private_file, read_config, run_checks, write_file


TRACE = "https://1.0.0.1/cdn-cgi/trace"
PROFILES = {"xray": "xray_profile", "amnezia": "amnezia_profile"}


def exit_ipv4(prefix=(), proxy=None):
    options = ("--noproxy", "*",) if proxy is None else ("--noproxy", "", "--proxy", proxy)
    result = command(*prefix, "curl", "--disable", "--fail", "--silent", "--max-time", "10",
                     "--ipv4", *options, TRACE, timeout=12)
    if result.returncode:
        raise ProbeError("HTTPS through the selected route failed")
    for line in result.stdout.splitlines():
        if line.startswith(b"ip="):
            try:
                return ipaddress.IPv4Address(line[3:].decode())
            except ValueError:
                break
    raise ProbeError("the HTTPS probe did not return an IPv4 exit address")


def expect_exit(expected, **route):
    if exit_ipv4(**route) != expected:
        raise ProbeError("exit IPv4 does not match the VPS")


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def probe_xray(path, expected):
    source = read_config(path)
    nodes = [node for node in source["outbounds"] if node.get("type") == "vless"]
    if len(nodes) != 1 or not nodes[0].get("tls", {}).get("reality", {}).get("enabled"):
        raise ProbeError("expected one VLESS REALITY outbound in the Xray profile")
    node = {**nodes[0], "tag": "probe", "domain_resolver": "local"}
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    configuration = {
        "log": {"disabled": True},
        "dns": {"servers": [{"type": "local", "tag": "local"}], "final": "local"},
        "inbounds": [{"type": "mixed", "listen": "127.0.0.1", "listen_port": port}],
        "outbounds": [node],
        "route": {"final": "probe"},
    }
    with tempfile.TemporaryDirectory(prefix="vpn-monitor-xray-") as temporary:
        config = Path(temporary) / "probe.json"
        write_file(config, json.dumps(configuration).encode())
        with subprocess.Popen(["sing-box", "run", "-c", str(config)], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as process:
            try:
                for attempt in range(40):
                    if process.poll() is not None:
                        raise ProbeError("sing-box could not start the temporary proxy")
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=.1):
                            break
                    except OSError:
                        time.sleep(.05)
                else:
                    raise ProbeError("temporary sing-box proxy is unavailable")
                expect_exit(expected, proxy=f"socks5h://127.0.0.1:{port}")
            finally:
                stop(process)


def awg_addresses(profile):
    interface = False
    addresses = []
    for line in profile.splitlines():
        line = line.partition("#")[0].strip()
        if line.startswith("["):
            interface = line.lower() == "[interface]"
        if interface:
            key, _, value = line.partition("=")
            if key.strip().lower() == "address":
                addresses += [ipaddress.ip_interface(item.strip()) for item in value.split(",")]
    ipv4 = [str(address) for address in addresses if address.version == 4]
    if not ipv4:
        raise ProbeError("the AmneziaWG peer profile needs an IPv4 Address")
    return ipv4


def probe_awg(path, expected):
    if sys.platform != "linux" or os.geteuid() != 0:
        raise ProbeError("the isolated AmneziaWG probe requires Linux and root")
    profile = private_file(path).read_text()
    addresses = awg_addresses(profile)
    name = "vmon" + secrets.token_hex(4)
    with tempfile.TemporaryDirectory(prefix="vpn-monitor-awg-") as temporary:
        original = Path(temporary) / "probe.conf"
        stripped = Path(temporary) / "peer.conf"
        write_file(original, profile.encode())
        write_file(stripped, output("awg-quick", "strip", str(original)))
        # A short-lived process owns the unnamed namespace. Even if the
        # monitor is killed, it goes away when this process exits.
        with subprocess.Popen(["unshare", "--net", "--", "sh", "-c", "echo ready; exec sleep 45"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as keeper:
            created = moved = False
            try:
                if not select.select([keeper.stdout], [], [], 4)[0] or keeper.stdout.readline() != b"ready\n":
                    raise ProbeError("could not create the isolated AmneziaWG network")
                if command("ip", "link", "add", "dev", name, "type", "amneziawg").returncode:
                    raise ProbeError("the Linux AmneziaWG kernel interface is unavailable")
                created = True
                # Resolve and configure the peer in the outer namespace. Its
                # encrypted UDP socket retains the outer network when moved.
                output("awg", "setconf", name, str(stripped))
                output("awg", "set", name, "listen-port", "0", "fwmark", "0")
                output("ip", "link", "set", "dev", name, "netns", str(keeper.pid))
                moved = True
                inside = ("nsenter", "--target", str(keeper.pid), "--net", "--")
                for address in addresses:
                    output(*inside, "ip", "-4", "address", "add", address, "dev", name)
                output(*inside, "ip", "link", "set", "dev", name, "up")
                output(*inside, "ip", "-4", "route", "add", "default", "dev", name)
                expect_exit(expected, prefix=inside)
            finally:
                if created and not moved:
                    command("ip", "link", "delete", "dev", name)
                stop(keeper)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    config = read_config(args.config)
    if set(config) - {"expected_ipv4", "healthchecks", *PROFILES.values()}:
        raise ProbeError("unknown home monitor setting")
    expected = ipaddress.IPv4Address(config["expected_ipv4"])
    selected = {name: config[key] for name, key in PROFILES.items() if key in config}
    if not selected:
        raise ProbeError("configure at least one test profile")
    urls = ping_urls(config.get("healthchecks", {}), selected)
    try:
        direct = exit_ipv4()
    except ProbeError:
        direct = None
    if direct == expected:
        raise ProbeError("the monitor is already using the VPS for internet access")
    probes = {"xray": probe_xray, "amnezia": probe_awg}
    return run_checks({name: lambda call=probes[name], path=path: call(path, expected)
                       for name, path in selected.items()}, urls)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ProbeError as error:
        sys.exit(f"Home VPN monitoring: {error}")
    except (OSError, ValueError, TypeError, KeyError):
        sys.exit("Home VPN monitoring: invalid or unavailable configuration")
