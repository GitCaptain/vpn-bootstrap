#!/usr/bin/env python3
"""Exercise a generated sing-box outbound against Xray with local test credentials."""

import argparse
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "clients"))
from generate_singbox import build, parse_link


def loopback_ports(count):
    with ExitStack() as sockets:
        ports = []
        for _ in range(count):
            sock = sockets.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            ports.append(sock.getsockname()[1])
        return ports


@contextmanager
def listen(command, port, log):
    with log.open("wb") as output, subprocess.Popen(
        command, stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL
    ) as process:
        try:
            for _ in range(50):
                if process.poll() is not None:
                    break
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        pass
                except OSError:
                    time.sleep(0.1)
                    continue
                break
            else:
                raise RuntimeError(f"{log.stem} did not start listening")
            if process.poll() is not None:
                raise RuntimeError(f"{log.stem} exited during startup")
            yield
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()


def check(xray, sing_box, directory):
    certificate = directory / "cert.pem"
    key = directory / "key.pem"
    subprocess.run([
        "openssl", "req", "-new", "-x509", "-days", "1", "-noenc",
        "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
        "-subj", "/CN=reality.test", "-addext", "subjectAltName=IP:127.0.0.1,DNS:reality.test",
        "-keyout", str(key), "-out", str(certificate),
    ], check=True, capture_output=True, timeout=10)
    key_output = subprocess.check_output([xray, "x25519"], text=True, timeout=10)
    secret, public = re.findall(r"(?m)^(?:PrivateKey|Password \(PublicKey\)|PublicKey): (\S+)$", key_output)
    client_id, short_id = str(uuid.uuid4()), secrets.token_hex(8)
    target_port, xray_port, socks_port = loopback_ports(3)
    server = {
        "inbounds": [{
            "listen": "127.0.0.1", "port": xray_port, "protocol": "vless",
            "settings": {"clients": [{"id": client_id, "flow": "xtls-rprx-vision"}], "decryption": "none"},
            "streamSettings": {
                "network": "tcp", "security": "reality",
                "realitySettings": {
                    "target": f"127.0.0.1:{target_port}", "serverNames": ["reality.test"],
                    "privateKey": secret, "shortIds": [short_id],
                },
            },
        }],
        "outbounds": [{"protocol": "freedom"}],
    }
    link = (f"vless://{client_id}@127.0.0.1:{xray_port}"
            "?security=reality&flow=xtls-rprx-vision&sni=reality.test"
            f"&fp=chrome&pbk={public}&sid={short_id}")
    client = build(parse_link(link), "macos", ipv4_only=True)
    client["inbounds"] = [{"type": "mixed", "tag": "test", "listen": "127.0.0.1", "listen_port": socks_port}]
    client["route"] = {"final": "proxy", "default_domain_resolver": "local-dns"}
    (directory / "xray.json").write_text(json.dumps(server), encoding="utf-8")
    (directory / "sing-box.json").write_text(json.dumps(client), encoding="utf-8")
    target = [
        "openssl", "s_server", "-accept", f"127.0.0.1:{target_port}",
        "-cert", str(certificate), "-key", str(key), "-www",
        "-tls1_3", "-groups", "X25519", "-alpn", "h2,http/1.1",
    ]
    with listen(target, target_port, directory / "tls.log"), \
         listen([xray, "run", "-config", str(directory / "xray.json")],
                xray_port, directory / "xray.log"), \
         listen([sing_box, "run", "-c", str(directory / "sing-box.json")],
                socks_port, directory / "sing-box.log"):
        result = subprocess.run([
            "curl", "--noproxy", "", "--socks5-hostname", f"127.0.0.1:{socks_port}",
            "--cacert", str(certificate), "--http1.1", "--fail", "--silent", "--show-error",
            "--output", "/dev/null", "--write-out", "%{http_code}", "--max-time", "12",
            f"https://127.0.0.1:{target_port}/",
        ], text=True, capture_output=True, timeout=15)
        if result.returncode != 0 or result.stdout != "200":
            sys.exit(f"HTTPS through VLESS Vision/REALITY failed (curl {result.returncode}, HTTP {result.stdout}).")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--xray", default="xray")
    parser.add_argument("--sing-box", default="sing-box")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="vpn-reality-test-") as temp:
        check(args.xray, args.sing_box, Path(temp))
    print("Verified HTTPS through sing-box, VLESS Vision/REALITY and Xray on loopback.")
