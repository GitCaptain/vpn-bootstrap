"""Private monitoring configuration and empty Healthchecks.io pings."""

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request
from uuid import UUID


class ProbeError(Exception):
    pass


def private_file(path):
    path = Path(path).expanduser()
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise ProbeError("configuration and profile files must be private regular files (0600)")
    return path


def read_config(path):
    data = json.loads(private_file(path).read_bytes())
    if not isinstance(data, dict):
        raise ProbeError("expected a JSON object")
    return data


def write_file(path, data, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)


def ping_urls(data, names):
    if not isinstance(data, dict) or set(data) - set(names):
        raise ProbeError("invalid Healthchecks check names")
    checked = {}
    for name, value in data.items():
        if not isinstance(value, str):
            raise ProbeError(f"{name}: expected a Healthchecks Ping URL")
        url = urlsplit(value)
        if (url.scheme != "https" or url.netloc != "hc-ping.com" or url.query or url.fragment
                or not re.fullmatch(r"/[A-Za-z0-9_-]{1,128}(?:/[a-z0-9_-]{1,100})?", url.path)):
            raise ProbeError(f"{name}: expected a base HTTPS Ping URL on hc-ping.com")
        parts = url.path[1:].split("/")
        try:
            identifier = UUID(parts[0])
        except ValueError:
            identifier = None
        if (len(parts) == 1 and (identifier is None or str(identifier) != parts[0])) or (
                len(parts) == 2 and identifier is not None):
            raise ProbeError(f"{name}: use a base UUID or project/slug Ping URL")
        checked[name] = "https://hc-ping.com" + url.path
    if len(set(checked.values())) != len(checked):
        raise ProbeError("use a different Ping URL for each check")
    return checked


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def heartbeat(url):
    # Keep the request empty, skip environment proxies and reject redirects so
    # that the private Ping URL goes only to the configured endpoint.
    request = Request(url, method="POST", data=b"", headers={"User-Agent": "vpn-bootstrap-monitor/1"})
    try:
        opener = build_opener(ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=5) as response:
            if response.status != 200 or response.read(16).strip() != b"OK":
                raise ProbeError("Healthchecks did not acknowledge the signal")
    except OSError:
        raise ProbeError("Healthchecks signal could not be delivered") from None


def command(*args, timeout=8):
    try:
        return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        raise ProbeError(f"could not run {Path(args[0]).name}") from None


def output(*args, timeout=8):
    result = command(*args, timeout=timeout)
    if result.returncode:
        raise ProbeError(f"{Path(args[0]).name} failed")
    return result.stdout


def run_checks(checks, urls):
    healthy = True
    for name, probe in checks.items():
        try:
            probe()
            if name in urls:
                heartbeat(urls[name])
        except ProbeError as error:
            print(f"{name}: {error}", flush=True)
            healthy = False
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            print(f"{name}: check could not be completed", flush=True)
            healthy = False
        else:
            print(f"{name}: OK", flush=True)
    return 0 if healthy else 1
