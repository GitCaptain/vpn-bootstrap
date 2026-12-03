#!/usr/bin/env python3
"""Check VPN services on the VPS and send optional monitoring heartbeats."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sys
import time

from common import ProbeError, command, output, ping_urls, read_config, run_checks, write_file


INSTALL_DIR = Path("/usr/local/libexec/vpn-monitor")
CONFIG_DIR = Path("/etc/vpn-monitor")
SYSTEMD_DIR = Path("/etc/systemd/system")
CONFIG = CONFIG_DIR / "healthchecks.json"
STATE = Path("/run/vpn-monitor/containers.json")
NAMES = ("vps", "xray", "amnezia", "ru_egress")
XRAY = "xray-reality"
AWG = re.compile(r"amnezia-awg[0-9-]*")


def get_checks(config):
    settings = read_config(config)
    if not settings:
        raise ProbeError("configure at least one server check")
    if set(settings) - set(NAMES):
        raise ProbeError("invalid server check names")
    urls = ping_urls({name: url for name, url in settings.items() if url is not None}, NAMES)
    return {name: urls.get(name) for name in settings}


def containers():
    names = output("docker", "ps", "-a", "--format", "{{.Names}}").decode().splitlines()
    selected = [name for name in names if name == XRAY or AWG.fullmatch(name)]
    if not selected:
        return {}
    return {entry["Name"].lstrip("/"): entry for entry in json.loads(output("docker", "inspect", *selected))}


def check_disk():
    for path in (Path("/"), Path("/var/lib/docker")):
        if path.exists():
            capacity = shutil.disk_usage(path)
            if capacity.free * 100 < capacity.total * 15:
                raise ProbeError(f"less than 15% disk space at {path}")


def check_container(container, previous):
    state = container["State"]
    if not state["Running"] or state.get("Restarting") or state.get("Health", {}).get("Status") == "unhealthy":
        raise ProbeError("container is stopped, restarting or unhealthy")
    old_count = previous.get(container["Id"])
    if old_count is not None and container["RestartCount"] > old_count:
        raise ProbeError("container restarted since the previous check")


def check_xray(snapshot, previous):
    if XRAY not in snapshot:
        raise ProbeError("Xray container is missing")
    check_container(snapshot[XRAY], previous)
    settings = json.loads(Path("/opt/vpn-stack/state.json").read_bytes())
    try:
        with socket.create_connection(("127.0.0.1", int(settings["xray_port"])), timeout=2):
            pass
    except OSError:
        raise ProbeError("Xray local TCP port is unavailable") from None


def namespace_output(container, *args):
    pid = int(container["State"]["Pid"])
    if pid <= 1:
        raise ProbeError("container network namespace is unavailable")
    return output("nsenter", "--target", str(pid), "--net", "--", *args)


def check_awg(snapshot, previous):
    members = [entry for name, entry in snapshot.items() if AWG.fullmatch(name)]
    if not members:
        raise ProbeError("AmneziaWG container is missing")
    for entry in members:
        check_container(entry, previous)
        links = json.loads(namespace_output(entry, "ip", "-json", "link", "show"))
        if not any(re.fullmatch(r"(?:awg|wg)[A-Za-z0-9_-]*", link["ifname"]) and "UP" in link["flags"]
                   for link in links):
            raise ProbeError("AmneziaWG interface is not up")
        if not any(port.endswith("/udp") and binding
                   for port, binding in entry["NetworkSettings"]["Ports"].items()):
            raise ProbeError("AmneziaWG UDP port is not published")


def check_ru(snapshot):
    for name in ("vpn-ru-egress.timer", "vpn-ru-egress-refresh.timer"):
        if command("systemctl", "is-active", "--quiet", name).returncode:
            raise ProbeError(f"{name} is inactive")
    cache = Path("/var/lib/vpn-ru-egress/geoip-ru.json")
    if time.time() - cache.stat().st_mtime > 48 * 3600:
        raise ProbeError("RU GeoIP data is older than 48 hours")
    running = [entry for entry in snapshot.values() if entry["State"]["Running"]]
    if not running:
        raise ProbeError("no VPN namespaces to check")
    for entry in running:
        chain = namespace_output(entry, "nft", "list", "chain", "inet", "vpn_bootstrap_ru", "filter")
        if b"ip daddr @ru4" not in chain or b"ip6 daddr @ru6" not in chain:
            raise ProbeError("a VPN namespace is missing IPv4 or IPv6 RU rules")


def perform(configured, send):
    snapshot = {}
    failure = None
    if set(configured) - {"vps"}:
        try:
            snapshot = containers()
        except (ProbeError, OSError, ValueError, KeyError, TypeError):
            failure = ProbeError("Docker VPN status is unavailable")
    previous = {}
    if send and STATE.exists():
        previous = json.loads(STATE.read_bytes())

    def with_snapshot(probe, *args):
        if failure is not None:
            raise failure
        probe(snapshot, *args)

    checks = {
        "vps": check_disk,
        "xray": lambda: with_snapshot(check_xray, previous),
        "amnezia": lambda: with_snapshot(check_awg, previous),
        "ru_egress": lambda: with_snapshot(check_ru),
    }
    urls = {name: url for name, url in configured.items() if url is not None} if send else {}
    code = run_checks({name: checks[name] for name in configured}, urls)
    if send and snapshot:
        latest = {entry["Id"]: entry["RestartCount"] for entry in snapshot.values()}
        write_file(STATE, json.dumps(latest).encode())
    return code


def install(checks):
    if os.geteuid() != 0:
        raise ProbeError("run the installer as root")
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("server.py", "common.py"):
        write_file(INSTALL_DIR / name, Path(__file__).with_name(name).read_bytes(), 0o644)
    write_file(CONFIG, json.dumps(checks, indent=2).encode() + b"\n")
    units = {
        "service": """[Unit]
Description=Check VPS and VPN health
After=network-online.target docker.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 /usr/local/libexec/vpn-monitor/server.py run
TimeoutStartSec=90
RuntimeDirectory=vpn-monitor
RuntimeDirectoryMode=0700
RuntimeDirectoryPreserve=yes
UMask=0077
NoNewPrivileges=yes
""",
        "timer": """[Unit]
Description=Check VPS and VPN health every minute

[Timer]
OnBootSec=15s
OnUnitActiveSec=1min
AccuracySec=1s

[Install]
WantedBy=timers.target
""",
    }
    for kind, body in units.items():
        write_file(SYSTEMD_DIR / f"vpn-monitor.{kind}", body.encode(), 0o644)
    output("systemctl", "daemon-reload")
    output("systemctl", "enable", "--now", "vpn-monitor.timer")
    print("VPN monitoring timer enabled.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("validate", "install", "check", "run"))
    parser.add_argument("--config", default=CONFIG)
    args = parser.parse_args()
    checks = get_checks(args.config)
    if args.action == "validate":
        return 0
    if args.action == "install":
        install(checks)
        return 0
    return perform(checks, send=args.action == "run")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ProbeError as error:
        sys.exit(f"VPN monitoring: {error}")
    except (OSError, ValueError, TypeError, KeyError):
        sys.exit("VPN monitoring: could not read or set up configuration")
