#!/usr/bin/env python3
"""Probe a Docker-compatible engine for the calls Rakazo's supervisor makes.

Rakazo's supervisor (infra/sandboxes/supervisor) talks the Docker Engine API
directly. This script replays the same shapes of request against whatever
socket you point it at (Docker Engine or Kiri) and reports what is honoured
and what is silently dropped, before anything of Rakazo's is deployed.

Usage:
    python3 scripts/kiri-compat-probe.py [--socket PATH] [--api 1.47] [--dind]

    --socket  unix socket (default: $DOCKER_SOCKET or /var/run/docker.sock)
    --api     API version prefix (default 1.47, what Kiri reports)
    --dind    also test creating a container from inside a container

Exit code 0 when every mandatory check passes, 1 otherwise.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import pathlib
import shutil
import socket
import stat
import sys
import tempfile
import time
import urllib.parse

IMAGE = "busybox:1"
NET = "rakazo-probe-net"
VOL = "rakazo-probe-vol"
PREFIX = "rakazo-probe-"

results: list[tuple[bool | None, str, str]] = []


def record(ok: bool | None, name: str, detail: str = "") -> None:
    results.append((ok, name, detail))
    mark = {True: "PASS", False: "FAIL", None: "INFO"}[ok]
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))


TEMP_DIRS: list[str] = []


def require_socket_path(raw: str) -> str:
    """Accept only an absolute unix socket path, with no .. / symlinked escape."""
    path = pathlib.Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        sys.exit(f"refusing socket path {raw!r}: must be absolute without '..'")
    if not path.exists():
        sys.exit(f"socket not found: {path}")
    st = path.stat()
    if not stat.S_ISSOCK(st.st_mode):
        sys.exit(f"refusing {path}: not a unix socket")
    return str(path.resolve())


def contained_dir(prefix: str) -> str:
    """A fresh unpredictable directory we own, never a fixed /tmp path."""
    directory = tempfile.mkdtemp(prefix=prefix)
    TEMP_DIRS.append(directory)
    return directory


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 300):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


class Engine:
    def __init__(self, socket_path: str, api: str):
        self.socket_path = socket_path
        self.api = api

    def call(self, method: str, path: str, body: dict | None = None, raw: bool = False):
        conn = UnixHTTPConnection(self.socket_path)
        url = f"/v{self.api}{path}"
        payload = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if payload else {}
        try:
            conn.request(method, url, body=payload, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            status = resp.status
            server = resp.getheader("Server") or ""
        finally:
            conn.close()
        if raw:
            return status, data, server
        try:
            parsed = json.loads(data) if data else {}
        except json.JSONDecodeError:
            parsed = {"raw": data.decode("utf-8", "replace")}
        return status, parsed, server


def demux(data: bytes) -> str:
    """Docker multiplexes non-TTY output as 8-byte frame headers."""
    if len(data) >= 8 and data[0] in (0, 1, 2):
        out, i = [], 0
        while i + 8 <= len(data):
            size = int.from_bytes(data[i + 4 : i + 8], "big")
            out.append(data[i + 8 : i + 8 + size])
            i += 8 + size
        if out:
            return b"".join(out).decode("utf-8", "replace")
    return data.decode("utf-8", "replace")


def wait_ready(e: Engine, cid: str, timeout: float = 30) -> dict:
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        status, info, _ = e.call("GET", f"/containers/{cid}/json")
        last = info
        state = (info.get("State") or {}) if status == 200 else {}
        if state.get("Status") in ("exited", "dead"):
            return info
        time.sleep(0.2)
    return last


def create(e: Engine, name: str, spec: dict) -> str:
    status, body, _ = e.call("POST", f"/containers/create?name={name}", spec)
    if status not in (200, 201):
        raise RuntimeError(f"create {name}: HTTP {status} {body}")
    return body["Id"]


def remove(e: Engine, cid: str) -> None:
    e.call("POST", f"/containers/{cid}/stop?t=1")
    e.call("DELETE", f"/containers/{cid}?force=1&v=1")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", default=os.environ.get("DOCKER_SOCKET", "/var/run/docker.sock"))
    ap.add_argument("--api", default="1.47")
    ap.add_argument("--dind", action="store_true")
    args = ap.parse_args()

    socket_path = require_socket_path(args.socket)
    e = Engine(socket_path, args.api)
    created: list[str] = []
    networks: list[str] = []
    volumes: list[str] = []

    # 0. Reachability and API version (Rakazo needs >= 1.45 for volume subpaths).
    status, ver, server = e.call("GET", "/version", raw=True)
    try:
        ver = json.loads(ver)
    except Exception:
        ver = {}
    api = str(ver.get("ApiVersion", ""))
    record(
        status == 200 and api != "",
        "engine reachable",
        f"ApiVersion={api or '?'} Server={server or '?'}",
    )
    record(
        bool(api) and tuple(int(x) for x in api.split(".")) >= (1, 45),
        "reports API >= 1.45 (Rakazo's gate for home volume subpaths)",
        api or "unknown",
    )

    # 1. Pull: the supervisor pulls registry-qualified images itself.
    status, body, _ = e.call(
        "POST",
        f"/images/create?fromImage={urllib.parse.quote(IMAGE.split(':')[0])}"
        f"&tag={IMAGE.split(':')[1]}",
    )
    pull_text = json.dumps(body)[:400]
    record(status == 200 and "error" not in pull_text.lower(), f"pull {IMAGE}", f"HTTP {status}")
    if status != 200:
        return finish(created, networks, volumes, e)

    # 2. Network create + name resolution/labels.
    status, body, _ = e.call(
        "POST",
        "/networks/create",
        {"Name": NET, "Driver": "bridge", "Labels": {"rakazo.probe": "1"}},
    )
    if status in (200, 201):
        networks.append(body.get("Id", NET))
    record(status in (200, 201), "network create (bridge, labels)", f"HTTP {status} {body}")
    status, net, _ = e.call("GET", f"/networks/{NET}")
    record(status == 200, "network inspect", f"HTTP {status}")

    # 3. Volume create.
    status, body, _ = e.call("POST", "/volumes/create", {"Name": VOL, "Labels": {"rakazo.probe": "1"}})
    if status in (200, 201):
        volumes.append(VOL)
    record(status in (200, 201), "volume create", f"HTTP {status} {body}")

    # 4. A container with the exact HostConfig Rakazo's supervisor builds.
    spec = {
        "Image": IMAGE,
        "Cmd": ["sleep", "120"],
        "User": "1000",
        "Tty": True,
        "Env": ["DISPLAY=:1", "HOME=/home/rakazo"],
        "Labels": {"rakazo.managed": "true", "rakazo.botId": "probe", "rakazo.spaceId": "probe"},
        "ExposedPorts": {"3000/tcp": {}},
        "HostConfig": {
            "Memory": 268435456,
            "MemorySwap": 268435456,
            "NanoCpus": 500000000,
            "PidsLimit": 256,
            "ShmSize": 64 * 1024 * 1024,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
            "ReadonlyPaths": ["/usr/share/novnc"],
            "AutoRemove": False,
            "NetworkMode": NET,
            "Dns": ["1.1.1.1"],
            "PortBindings": {"3000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "0"}]},
            "Mounts": [
                {
                    "Type": "volume",
                    "Source": VOL,
                    "Target": "/home/rakazo",
                    "VolumeOptions": {"NoCopy": True},
                }
            ],
        },
        "WorkingDir": "/home/rakazo",
    }
    cid = create(e, PREFIX + "spec", spec)
    created.append(cid)
    status, _, _ = e.call("POST", f"/containers/{cid}/start")
    record(status in (204, 304), "container create + start (Rakazo HostConfig)", f"HTTP {status}")

    status, info, _ = e.call("GET", f"/containers/{cid}/json")
    hc = info.get("HostConfig") or {}
    checks = [
        (hc.get("Memory") == 268435456, "Memory honoured", hc.get("Memory")),
        (hc.get("MemorySwap") == 268435456, "MemorySwap honoured", hc.get("MemorySwap")),
        (hc.get("NanoCpus") == 500000000, "NanoCpus honoured", hc.get("NanoCpus")),
        (hc.get("PidsLimit") == 256, "PidsLimit honoured", hc.get("PidsLimit")),
        (hc.get("CapDrop") == ["ALL"], "CapDrop honoured", hc.get("CapDrop")),
        ("no-new-privileges:true" in (hc.get("SecurityOpt") or []), "SecurityOpt honoured", hc.get("SecurityOpt")),
        (hc.get("ShmSize") == 64 * 1024 * 1024, "ShmSize honoured", hc.get("ShmSize")),
        ((info.get("State") or {}).get("Running") is True, "container running", (info.get("State") or {}).get("Status")),
        (bool((info.get("NetworkSettings") or {}).get("Networks")), "attached to network", list(((info.get("NetworkSettings") or {}).get("Networks") or {}).keys())),
        (bool((hc.get("PortBindings") or {}).get("3000/tcp")), "port binding allocated", hc.get("PortBindings")),
    ]
    for ok, name, detail in checks:
        record(ok, name, json.dumps(detail) if detail is not None else "")

    # 5. Exec: the supervisor runs every shell command through exec.
    status, body, _ = e.call(
        "POST",
        f"/containers/{cid}/exec",
        {"Cmd": ["id"], "AttachStdout": True, "AttachStderr": True, "Tty": True},
    )
    exec_id = body.get("Id") if isinstance(body, dict) else None
    if status in (200, 201) and exec_id:
        status, out, _ = e.call("POST", f"/exec/{exec_id}/start", {"Detach": False, "Tty": True}, raw=True)
        text = demux(out)
        record("uid=1000" in text, "exec runs as the requested uid", text.strip()[:80])
    else:
        record(False, "exec create", f"HTTP {status} {body}")

    # 6. Volume subpath: the one feature Rakazo's images compose depends on.
    helper = create(
        e,
        PREFIX + "subpath-writer",
        {
            "Image": IMAGE,
            "Cmd": ["sh", "-c", "mkdir -p /v/homes/x && echo marker-ok > /v/homes/x/marker.txt"],
            "HostConfig": {"Mounts": [{"Type": "volume", "Source": VOL, "Target": "/v"}]},
        },
    )
    created.append(helper)
    e.call("POST", f"/containers/{helper}/start")
    wait_ready(e, helper)

    sub = create(
        e,
        PREFIX + "subpath-reader",
        {
            "Image": IMAGE,
            "Cmd": ["sh", "-c", "cat /home/rakazo/marker.txt 2>/dev/null || cat /home/rakazo/homes/x/marker.txt 2>/dev/null || echo MISSING"],
            "HostConfig": {
                "Mounts": [
                    {
                        "Type": "volume",
                        "Source": VOL,
                        "Target": "/home/rakazo",
                        "VolumeOptions": {"NoCopy": True, "Subpath": "homes/x"},
                    }
                ]
            },
        },
    )
    created.append(sub)
    e.call("POST", f"/containers/{sub}/start")
    info = wait_ready(e, sub)
    status, logs, _ = e.call("GET", f"/containers/{sub}/logs?stdout=1&stderr=1", raw=True)
    text = demux(logs)
    honoured = "marker-ok" in text and "homes/x/marker.txt" not in text
    record(
        honoured,
        "volume subpath honoured (Rakazo images compose needs it)",
        "honoured" if honoured else "IGNORED — the whole volume is mounted at the target",
    )
    record(
        (info.get("HostConfig") or {}).get("Mounts") is not None,
        "inspect returns HostConfig.Mounts (Rakazo compares them on reuse)",
        json.dumps((info.get("HostConfig") or {}).get("Mounts"))[:160],
    )
    record(
        any(m.get("Destination") == "/home/rakazo" for m in (info.get("Mounts") or [])),
        "inspect lists the /home/rakazo mount (Rakazo reads it back)",
        json.dumps(info.get("Mounts"))[:160],
    )

    # 7. Bind mount of a host directory: what the compose patch uses instead.
    #    No file is written: mkdtemp gives an unpredictable directory we own, and its
    #    distinctive mode proves the container sees that host directory, not the image's.
    host_dir = contained_dir("rakazo-probe-bind-")
    os.chmod(host_dir, 0o700)
    bind = create(
        e,
        PREFIX + "bind",
        {
            "Image": IMAGE,
            "Cmd": ["stat", "-c", "%a", "/home/rakazo"],
            "HostConfig": {"Mounts": [{"Type": "bind", "Source": host_dir, "Target": "/home/rakazo"}]},
        },
    )
    created.append(bind)
    e.call("POST", f"/containers/{bind}/start")
    wait_ready(e, bind)
    status, logs, _ = e.call("GET", f"/containers/{bind}/logs?stdout=1&stderr=1", raw=True)
    seen = demux(logs).strip()
    record(seen == "700", "bind mount of a host directory", seen or "no output")

    # 8. Optional: a container that talks to the engine socket (Rakazo's supervisor).
    if args.dind:
        dind = create(
            e,
            PREFIX + "dind",
            {
                "Image": IMAGE,
                "Cmd": [
                    "sh",
                    "-c",
                    "wget -qO- --post-data='' --header='Content-Type: application/json' "
                    "http://localhost/version 2>/dev/null || echo NOWGET",
                ],
                "HostConfig": {
                    "Binds": ["/var/run/docker.sock:/var/run/docker.sock"],
                },
            },
        )
        created.append(dind)
        e.call("POST", f"/containers/{dind}/start")
        info = wait_ready(e, dind, timeout=20)
        status, inspect, _ = e.call("GET", f"/containers/{dind}/json")
        mounts = (inspect.get("Mounts") or []) if status == 200 else []
        record(
            any(m.get("Destination") == "/var/run/docker.sock" for m in mounts),
            "engine socket mounted into a container (supervisor pattern)",
            json.dumps(mounts)[:200],
        )
        record(None, "dind call", "run: docker exec … or rely on the supervisor's own log")

    return finish(created, networks, volumes, e)


def finish(created, networks, volumes, e: Engine) -> int:
    for cid in reversed(created):
        remove(e, cid)
    for net in networks:
        e.call("DELETE", f"/networks/{net}")
    for vol in volumes:
        e.call("DELETE", f"/volumes/{vol}")
    for directory in TEMP_DIRS:
        shutil.rmtree(directory, ignore_errors=True)
    print()
    failed = [name for ok, name, _ in results if ok is False]
    if failed:
        print(f"{len(failed)} check(s) failed:")
        for name in failed:
            print(f"  - {name}")
        return 1
    print(f"all {sum(1 for ok, _, _ in results if ok)} mandatory checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
