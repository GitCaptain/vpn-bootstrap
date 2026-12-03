#!/usr/bin/env python3
"""Filter VPN destination IPs inside the Xray and AmneziaWG network namespaces."""

import argparse
from contextlib import ExitStack
from dataclasses import dataclass
import fcntl
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen


SOURCE = "https://raw.githubusercontent.com/MetaCubeX/meta-rules-dat/sing/geo/geoip/ru.json"
TABLE = "vpn_bootstrap_ru"
DATA_DIR = Path("/var/lib/vpn-ru-egress")
CACHE = DATA_DIR / "geoip-ru.json"
PROGRAM = Path("/usr/local/libexec/vpn-ru-egress")
SYSTEMD = Path("/etc/systemd/system")
RECONCILE_TIMER = "vpn-ru-egress.timer"
UPDATE_TIMER = "vpn-ru-egress-refresh.timer"
MAX_DOWNLOAD = 3_000_000


def run(*args, input_text=None):
    return subprocess.run(args, input=input_text, capture_output=True, text=True, timeout=25)


def checked(result):
    if result.returncode:
        message = result.stderr.splitlines()
        raise RuntimeError(message[0][:400] if message else "Command failed: " + str(result.args[0]))
    return result.stdout


def load_ranges(raw):
    document = json.loads(raw)
    families = {4: [], 6: []}
    for rule in document["rules"]:
        if set(rule) != {"ip_cidr"} or not isinstance(rule["ip_cidr"], list):
            raise ValueError("Unexpected GeoIP rule")
        for item in rule["ip_cidr"]:
            network = ipaddress.ip_network(item)
            if (not network.network_address.is_global or not network.broadcast_address.is_global
                    or network.is_multicast or network.prefixlen < 8):
                raise ValueError("GeoIP contains a non-public or overly broad network")
            families[network.version].append(network)
    for version, networks in families.items():
        merged = list(ipaddress.collapse_addresses(networks))
        if len(merged) < 100 or sum(net.num_addresses for net in merged) > (1 << merged[0].max_prefixlen) // 40:
            raise ValueError(f"Suspicious IPv{version} GeoIP coverage")
        families[version] = [str(net) for net in merged]
    return families


def download_ranges():
    with urlopen(SOURCE, timeout=15) as response:
        raw = response.read(MAX_DOWNLOAD + 1)
    if len(raw) > MAX_DOWNLOAD:
        raise ValueError("GeoIP download exceeds size limit")
    return raw, load_ranges(raw)


def atomic_write(path, data, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            temp.write(data)
            temp.flush()
            os.fchmod(temp.fileno(), mode)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class Target:
    name: str
    namespace: str
    hook: str
    selector: str

    def nft(self, *args, rules=None):
        return run("nsenter", f"--net={self.namespace}", "--", "nft", *args, input_text=rules)


def targets(stack):
    if not shutil.which("docker"):
        return []
    listed = run("docker", "ps", "--format", "{{.Names}}")
    if listed.returncode and not Path("/run/docker.sock").exists():
        return []  # The official Amnezia app may install Docker later.
    result = []
    seen = {os.stat("/proc/self/ns/net").st_ino, os.stat("/proc/1/ns/net").st_ino}
    for name in checked(listed).splitlines():
        if name != "xray-reality" and not re.fullmatch(r"amnezia-awg[0-9-]*", name):
            continue
        pid = checked(run("docker", "inspect", "-f", "{{.State.Pid}}", name)).strip()
        if not pid.isdigit() or int(pid) <= 1:
            raise RuntimeError(f"Cannot identify the network namespace for {name}")
        fd = os.open(f"/proc/{pid}/ns/net", os.O_RDONLY)
        stack.callback(os.close, fd)
        inode = os.fstat(fd).st_ino
        if inode in seen:
            raise RuntimeError(f"{name} does not have a separate network namespace")
        seen.add(inode)
        if checked(run("docker", "inspect", "-f", "{{.State.Pid}}", name)).strip() != pid:
            raise RuntimeError(f"{name} restarted during namespace discovery")
        namespace = f"/proc/{os.getpid()}/fd/{fd}"
        if name == "xray-reality":
            result.append(Target(name, namespace, "output", 'oifname != "lo" ct direction original'))
        else:
            result.append(Target(name, namespace, "forward", 'iifname { "awg*", "wg*" }'))
    return result


def render(target, families):
    body = []
    for version, address_type in ((4, "ipv4_addr"), (6, "ipv6_addr")):
        body.append(f"set ru{version} {{ type {address_type}; flags interval; "
                    f"elements = {{ {', '.join(families[version])} }}; }}")
    digest = sha256(json.dumps([body, target.hook, target.selector]).encode()).hexdigest()
    body.append(f"chain filter {{ type filter hook {target.hook} priority -5; policy accept;")
    for version, family in ((4, "ip"), (6, "ip6")):
        body.append(f'{target.selector} {family} daddr @ru{version} counter '
                    f'reject with icmpx type admin-prohibited comment "{digest}";')
    body.append("}")
    # add+delete also works when the table does not exist. The batch installs
    # the replacement atomically and never flushes any other firewall table.
    return (f"add table inet {TABLE}\ndelete table inet {TABLE}\n"
            f"table inet {TABLE} {{\n" + "\n".join(body) + "\n}\n", digest)


def reconcile(families, check_only=False):
    with ExitStack() as stack:
        pending = []
        for target in targets(stack):
            rules, digest = render(target, families)
            chain = target.nft("list", "chain", "inet", TABLE, "filter")
            if not check_only and chain.returncode == 0 and chain.stdout.count(digest) == 2:
                continue
            checked(target.nft("--check", "-f", "-", rules=rules))
            pending.append((target, rules))
        if check_only:
            print(f"Validated IPv4/IPv6 egress rules in {len(pending)} VPN namespaces.")
            return
        for target, rules in pending:
            checked(target.nft("-f", "-", rules=rules))
            print(f"RU egress policy active for {target.name}.")


def remove_rules():
    with ExitStack() as stack:
        for target in targets(stack):
            # The add followed by delete makes removal idempotent.
            checked(target.nft("-f", "-", rules=f"add table inet {TABLE}\ndelete table inet {TABLE}\n"))


def systemctl(*args):
    return checked(run("systemctl", *args))


def install(raw):
    PROGRAM.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(PROGRAM, Path(__file__).read_bytes(), 0o755)
    atomic_write(CACHE, raw)
    for service, action, timer in (
        ("vpn-ru-egress", "reconcile", "OnBootSec=5s\nOnUnitActiveSec=15s\nAccuracySec=1s"),
        ("vpn-ru-egress-refresh", "refresh", "OnCalendar=daily\nPersistent=true"),
    ):
        atomic_write(SYSTEMD / f"{service}.service", (
            "[Unit]\nDescription=VPN Russian IP egress policy\nAfter=docker.service\n"
            "[Service]\nType=oneshot\nUMask=0077\n"
            f"ExecStart={PROGRAM} {action}\n"
        ).encode(), 0o644)
        atomic_write(SYSTEMD / f"{service}.timer", (
            "[Unit]\nDescription=Maintain VPN Russian IP egress policy\n"
            f"[Timer]\n{timer}\n[Install]\nWantedBy=timers.target\n"
        ).encode(), 0o644)
    systemctl("daemon-reload")
    systemctl("enable", "--now", RECONCILE_TIMER, UPDATE_TIMER)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "trial", "clear-trial", "install", "reconcile", "refresh", "disable"))
    action = parser.parse_args().action
    if os.geteuid() != 0 or not shutil.which("nft") or not shutil.which("nsenter"):
        parser.error("root, nftables and util-linux are required")
    if action in {"check", "trial"}:
        if action == "trial" and PROGRAM.exists():
            parser.error("the persistent egress filter is already installed")
        _, families = download_ranges()
        reconcile(families, check_only=action == "check")
        return
    if action == "clear-trial":
        if not PROGRAM.exists():
            remove_rules()
        return
    if action == "disable":
        systemctl("disable", "--now", RECONCILE_TIMER, UPDATE_TIMER)
        systemctl("stop", "vpn-ru-egress.service", "vpn-ru-egress-refresh.service")
    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (DATA_DIR / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if action == "disable":
            remove_rules()
            return
        if action == "reconcile":
            reconcile(load_ranges(CACHE.read_bytes()))
            return
        raw, families = download_ranges()
        if action == "install":
            first_install = not PROGRAM.exists()
            try:
                reconcile(families)
                install(raw)
            except Exception:
                if first_install:
                    run("systemctl", "disable", "--now", RECONCILE_TIMER, UPDATE_TIMER)
                    run("systemctl", "stop", "vpn-ru-egress.service", "vpn-ru-egress-refresh.service")
                    remove_rules()
                    PROGRAM.unlink(missing_ok=True)
                raise
        else:
            reconcile(families)
            atomic_write(CACHE, raw)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError) as error:
        sys.exit(f"VPN RU egress: {error}")
