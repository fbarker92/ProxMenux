"""In-page consoles of QEMU VMs.

The browser runs noVNC; the Monitor carries its RFB stream to
`qm vncproxy <vmid>` on the VM's node, which is what Proxmox's own vncproxy
worker runs. `qm` sets the VNC password it finds in LC_PVE_TICKET on the VM
and expires it 30 seconds later, so each console gets a password of its own
that is good for one handshake. A VM on another node of the cluster is
reached over the cluster's root SSH, as Proxmox reaches it.

`pvesh create .../vncproxy` is not used: from the command line its worker
runs in the foreground, so the port and ticket would only be printed once
the proxy had already timed out waiting for a client.

A SPICE display is opened in virt-viewer with the file Proxmox's spiceproxy
endpoint describes, as the Proxmox web interface does.
"""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import select
import socket
import subprocess
import threading
import time

CFS = Path("/etc/pve")
NODE_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")
# A host name or an IP address, as the browser reached the Monitor.
PROXY_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.:-]{0,251}[A-Za-z0-9])?$")
SESSION_TTL = 20      # seconds between asking for a console and opening it
_MAX_SESSIONS = 64
_READ_SIZE = 65536

_SESSIONS: dict[str, dict] = {}
_LOCK = threading.Lock()


class ConsoleError(Exception):
    """A console that cannot be opened: `code` for the interface, `status`
    for HTTP, `detail` from Proxmox when it said why."""

    def __init__(self, code: str, status: int = 409, detail: str = ""):
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail


def _read_json(path: Path):
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise ConsoleError("cluster_state_unavailable", 503) from exc


def guest_node(vmid: int, cfs: Path = CFS) -> str:
    """The node a QEMU VM lives on, from the cluster's own list of guests."""
    ids = _read_json(cfs / ".vmlist").get("ids")
    entry = ids.get(str(int(vmid))) if isinstance(ids, dict) else None
    if not isinstance(entry, dict):
        raise ConsoleError("not_found", 404)
    if entry.get("type") != "qemu":
        raise ConsoleError("not_a_vm", 400)
    node = entry.get("node")
    if not isinstance(node, str) or not NODE_RE.fullmatch(node):
        raise ConsoleError("cluster_state_unavailable", 503)
    return node


def local_node(cfs: Path = CFS) -> str:
    try:
        name = os.path.basename(os.readlink(cfs / "local"))
    except OSError:
        name = socket.gethostname().split(".", 1)[0]
    if not NODE_RE.fullmatch(name):
        raise ConsoleError("cluster_state_unavailable", 503)
    return name


def node_ip(node: str, cfs: Path = CFS) -> str:
    """The address the cluster knows another node by."""
    nodelist = _read_json(cfs / ".members").get("nodelist")
    info = nodelist.get(node) if isinstance(nodelist, dict) else None
    if not isinstance(info, dict):
        raise ConsoleError("node_unreachable", 503)
    if not info.get("online"):
        raise ConsoleError("node_offline", 503)
    try:
        return str(ipaddress.ip_address(str(info.get("ip", ""))))
    except ValueError as exc:
        raise ConsoleError("node_unreachable", 503) from exc


def read_config(node: str, vmid: int, cfs: Path = CFS) -> dict:
    """The live section of the VM's configuration; empty when unreadable."""
    path = cfs / "nodes" / node / "qemu-server" / f"{int(vmid)}.conf"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    config = {}
    for line in text.splitlines():
        if line.startswith("[") and line.endswith("]"):
            break
        if line.startswith("#") or ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        config[key] = value
    return config


def display_of(config: dict) -> str:
    """What the VM shows its screen on: `vnc` (a graphics card, the default),
    `spice` (QXL), `serial` (a serial terminal) or `none`."""
    kind = ""
    for part in str(config.get("vga") or "").split(","):
        part = part.strip()
        if part.startswith("type="):
            kind = part[len("type="):]
            break
        if part and "=" not in part:
            kind = part
            break
    kind = kind.lower()
    if kind.startswith("qxl"):
        return "spice"
    if kind.startswith("serial"):
        return "serial"
    if kind == "none":
        return "none"
    return "vnc"


def _pvesh_json(args: list[str], run=subprocess.run, timeout: int = 15):
    try:
        result = run(["pvesh", *args, "--output-format", "json"],
                     capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConsoleError("proxmox_unavailable", 503) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        raise ConsoleError("proxmox_refused", 502, detail[-1][:300] if detail else "")
    try:
        return json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise ConsoleError("proxmox_unavailable", 503) from exc


def vm_status(node: str, vmid: int, run=subprocess.run) -> dict:
    status = _pvesh_json(["get", f"/nodes/{node}/qemu/{int(vmid)}/status/current"], run)
    if not isinstance(status, dict):
        raise ConsoleError("proxmox_unavailable", 503)
    return status


def proxy_command(vmid: int, node: str, local: str, ip: str | None = None,
                  cfs: Path = CFS) -> list[str]:
    """`qm vncproxy` on the VM's node: here, or over the cluster's SSH as
    Proxmox runs it. Debian passes LC_* variables over SSH; SendEnv asks for
    this one explicitly. Proxmox VE 8.1 and later keep each node's host key
    in the cluster file system; older clusters use the system known_hosts."""
    qm = ["/usr/sbin/qm", "vncproxy", str(int(vmid))]
    if node == local:
        return qm
    if not ip:
        raise ConsoleError("node_unreachable", 503)
    ssh = ["/usr/bin/ssh", "-e", "none", "-T",
           "-o", "BatchMode=yes",
           "-o", f"HostKeyAlias={node}",
           "-o", "SendEnv=LC_PVE_TICKET"]
    known_hosts = cfs / "nodes" / node / "ssh_known_hosts"
    if known_hosts.is_file():
        ssh += ["-o", f"UserKnownHostsFile={known_hosts}", "-o", "GlobalKnownHostsFile=none"]
    return [*ssh, f"root@{ip}", *qm]


def open_session(vmid: int, node: str, command: list[str], now: float | None = None):
    """Keep what the WebSocket needs to open this console; return its id and
    the VNC password. VNC authentication reads 8 characters of a password,
    so the password is 8 random ones."""
    now = time.time() if now is None else now
    sid = secrets.token_urlsafe(24)
    password = secrets.token_urlsafe(6)
    with _LOCK:
        for key in [k for k, v in _SESSIONS.items() if now - v["created"] > SESSION_TTL]:
            _SESSIONS.pop(key, None)
        while len(_SESSIONS) >= _MAX_SESSIONS:
            _SESSIONS.pop(next(iter(_SESSIONS)), None)
        _SESSIONS[sid] = {"vmid": int(vmid), "node": node, "command": list(command),
                          "password": password, "created": now}
    return sid, password


def take_session(sid: str, vmid: int, now: float | None = None) -> dict | None:
    """Use a session once: None when unknown, expired or for another VM."""
    now = time.time() if now is None else now
    if not isinstance(sid, str):
        return None
    with _LOCK:
        session = _SESSIONS.pop(sid, None)
    if session is None or session["vmid"] != int(vmid) or now - session["created"] > SESSION_TTL:
        return None
    return session


def spawn(session: dict, popen=subprocess.Popen):
    env = os.environ.copy()
    env["LC_PVE_TICKET"] = session["password"]
    return popen(session["command"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                 stderr=subprocess.PIPE, env=env, start_new_session=True)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def binary_sender(ws):
    """A send for whole binary frames. simple_websocket's own send() writes a
    frame with one socket.send(), which may take only part of it: a terminal's
    small messages always fit, but a 64 KiB framebuffer update loses its tail
    and the browser reads the next frame's header as pixels. Here the frame
    is built the same way and written with sendall(). Only this bridge sends
    data on the socket; simple_websocket's thread sends only control frames."""
    conn, sock = getattr(ws, "ws", None), getattr(ws, "sock", None)
    if conn is None or sock is None:
        return ws.send
    from wsproto.events import Message

    def send(data: bytes) -> None:
        if not getattr(ws, "connected", True):
            raise ConnectionError("WebSocket closed")
        sock.sendall(conn.send(Message(data=data)))

    return send


def bridge(ws, proc) -> str:
    """Carry the RFB stream between the WebSocket and the proxy until either
    side ends. Return what the proxy said on stderr, for the close reason."""
    stop = threading.Event()
    send = binary_sender(ws)
    out_fd = proc.stdout.fileno()
    os.set_blocking(out_fd, False)

    def forward():
        try:
            while not stop.is_set():
                ready, _, _ = select.select([out_fd], [], [], 0.5)
                if not ready:
                    if proc.poll() is not None:
                        break
                    continue
                try:
                    data = os.read(out_fd, _READ_SIZE)
                except BlockingIOError:
                    continue
                if not data:
                    break
                send(data)
        except Exception:
            pass
        finally:
            stop.set()

    reader = threading.Thread(target=forward, daemon=True)
    reader.start()
    in_fd = proc.stdin.fileno()
    try:
        while not stop.is_set():
            data = ws.receive(timeout=0.5)
            if data is None:
                if getattr(ws, "connected", True) is False:
                    break
                continue
            if isinstance(data, str):
                data = data.encode("latin-1", errors="ignore")
            _write_all(in_fd, data)
    except Exception:
        pass
    finally:
        stop.set()
        stop_process(proc)
        reader.join(timeout=2)
    try:
        detail = proc.stderr.read() or b""
    except Exception:
        detail = b""
    for stream in (proc.stdout, proc.stderr):
        try:
            stream.close()
        except Exception:
            pass
    lines = [line.strip() for line in detail.decode("utf-8", errors="replace").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def stop_process(proc) -> None:
    try:
        proc.stdin.close()
    except Exception:
        pass
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def close_reason(detail: str) -> str:
    """A WebSocket close reason carries at most 123 bytes."""
    return detail.encode("utf-8")[:120].decode("utf-8", errors="ignore")


def normalise_proxy(value) -> str:
    """The host the browser reached the Monitor at, for virt-viewer to reach
    the spiceproxy of the same host (port 3128 on every node)."""
    if not isinstance(value, str):
        raise ConsoleError("invalid_proxy", 400)
    host = value.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not PROXY_RE.fullmatch(host):
        raise ConsoleError("invalid_proxy", 400)
    return host


def spice_config(node: str, vmid: int, proxy: str, run=subprocess.run) -> dict:
    data = _pvesh_json(["create", f"/nodes/{node}/qemu/{int(vmid)}/spiceproxy", "--proxy", proxy], run)
    if not isinstance(data, dict) or not data:
        raise ConsoleError("proxmox_unavailable", 503)
    return data


def spice_file(config: dict) -> str:
    """The .vv file virt-viewer opens. Proxmox escapes the newlines of the CA
    already; any other line break would start a key of its own."""
    lines = ["[virt-viewer]"]
    for key, value in config.items():
        key = str(key)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            continue
        if isinstance(value, bool):
            value = int(value)
        value = str(value).replace("\r", "").replace("\n", "\\n")
        lines.append(f"{key}={value}")
    return "\n".join(lines) + "\n"
