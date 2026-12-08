"""Create a QEMU VM from the Monitor: a blank VM that boots an installer ISO.

* GET  /context reads what this node offers a new VM: the next free VMID,
  its CPU and memory, the ISO images, the storages that hold disks, and the
  networks a NIC can join (bridges, SDN VNets and host VLAN interfaces);
* POST /create checks a spec against a fresh reading of the node, then asks
  Proxmox to create the VM (one task) and, when asked, to start it (a second
  task), in the background;
* GET  /status/<id> says where that stands, with the end of the task log of
  a step that failed or warned.

The VM is made on this node, as the LXC wizard makes containers: its ISO
images, storages and bridges are the ones read here. Every value is checked
against that reading and passed to pvesh as one argument, never a shell.
Operations live in memory: after a restart of the Monitor the VM is still
there, only its progress view is gone.
"""

from concurrent.futures import ThreadPoolExecutor
from functools import wraps
import json
import re
import socket
import subprocess
import sys
import threading
import time
from uuid import uuid4

from flask import Blueprint, g, jsonify, request

from jwt_middleware import require_admin_scope
from pbs_manager import is_pbs_host


vm_create_bp = Blueprint("vm_create", __name__, url_prefix="/api/vm-create/v1")

STORAGE = r"[A-Za-z][A-Za-z0-9._-]{0,99}"
BRIDGE = r"[A-Za-z0-9][A-Za-z0-9._-]{0,14}"
NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,61}[A-Za-z0-9])?")
ISO = re.compile(STORAGE + r":iso/[^/\x00-\x1f,;=]{1,255}")
UPID = re.compile(r"UPID:([A-Za-z0-9.-]+):[0-9A-Fa-f]+:[0-9A-Fa-f]+:[0-9A-Fa-f]+:([a-z]+):([0-9]*):[\w.@!-]+:")

OSTYPES = ("l26", "win11", "win10", "other")
WINDOWS = ("win11", "win10")
CPU_TYPES = ("x86-64-v2-AES", "x86-64-v3", "host", "kvm64")
MACHINES = ("q35", "pc")
BIOSES = ("seabios", "ovmf")
BUSES = ("scsi", "virtio", "sata")
NIC_MODELS = ("virtio", "e1000e")
# Storages that keep disks as files; there a disk is qcow2 and the EFI and
# TPM state are raw, as the Proxmox GUI makes them.
FILE_STORAGES = ("dir", "nfs", "cifs", "glusterfs")
SPEC_FIELDS = {
    "vmid", "name", "ostype", "iso", "virtio_iso", "machine", "bios", "tpm", "cpu", "cores",
    "memory_mib", "disk", "network", "agent", "onboot", "start",
}
DISK_FIELDS = {"storage", "size_gib", "bus", "discard", "ssd"}
NETWORK_FIELDS = {"bridge", "vlan_tag", "model", "firewall"}

READ_TIMEOUT = 20
TASK_TIMEOUT = {"create": 900, "start": 180}
LOG_TAIL = 30
OPERATION_AGE = 24 * 3600

_operations = {}
_lock = threading.Lock()


class VmCreateError(Exception):
    def __init__(self, code, field=None):
        super().__init__(code)
        self.code = code
        self.field = field


def _error(code, status, field=None):
    return jsonify(error=code, field=field), status


def _admin(view):
    # An operation belongs to the account that started it; an open Monitor
    # has no account, so its requests share one owner.
    @wraps(view)
    def protected(*args, **kwargs):
        identity = getattr(g, "identity", None)
        if not identity or "admin" not in identity["permissions"]:
            return _error("admin_required", 403)
        if is_pbs_host():
            return _error("pve_required", 404)
        return view(identity["username"], *args, **kwargs)
    return protected


@vm_create_bp.after_request
def _no_store(response):
    response.headers["Cache-Control"] = "no-store"
    return response


# ── Proxmox access ───────────────────────────────────────────────────────────

def _run(command, timeout=READ_TIMEOUT):
    """(returncode, stdout, stderr) of a command, never through a shell."""
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return 1, "", str(error)
    return result.returncode, result.stdout or "", result.stderr or ""


def _read(path, **params):
    command = ["pvesh", "get", path, "--output-format", "json"]
    for key, value in params.items():
        command += [f"--{key}", str(value)]
    code, out, _err = _run(command)
    if code != 0:
        raise VmCreateError("pve_unavailable")
    try:
        return json.loads(out) if out.strip() else None
    except ValueError:
        raise VmCreateError("pve_unavailable") from None


def _optional(path, **params):
    """A reading that only adds to the context (SDN, ISO lists): None when it fails."""
    try:
        return _read(path, **params)
    except VmCreateError:
        return None


def _message(*texts):
    """The last useful line Proxmox printed, bounded."""
    for text in texts:
        lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
        if lines:
            return lines[-1][:500]
    return ""


def _node():
    try:
        import pve_mirror
        node = pve_mirror.local_node()
        if node:
            return node
    except Exception:
        pass
    # PVE names a node by its short host name.
    return socket.gethostname().split(".")[0]


def _invalidate_guest_cache():
    """The VMs tab caches the guests of the cluster; a new VM changes them."""
    server = sys.modules.get("flask_server")
    try:
        server._pvesh_cache["cluster_resources_vm_time"] = 0
    except Exception:
        pass


# ── What this node offers ────────────────────────────────────────────────────

def _rows(value):
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _number(value, default=0):
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return default


def _flag(value):
    return value in (1, "1", True)


def _content(row):
    content = row.get("content")
    if isinstance(content, str):
        return {item.strip() for item in content.split(",") if item.strip()}
    return set()


def _bridges(network, any_bridge, vnets):
    """The bridges a NIC can join, by name, with whether a guest tag works.

    A Linux bridge takes a tag when it is VLAN-aware, or through the helper
    bridge Proxmox adds when it has an uplink; an OVS bridge always does. A
    VNet carries its own tag: a guest tag only on a VLAN-aware VNet.
    """
    bridges = {}
    for row in _rows(network):
        kind, name = row.get("type"), row.get("iface")
        if kind not in ("bridge", "OVSBridge") or not _flag(row.get("active")):
            continue
        if not isinstance(name, str) or not re.fullmatch(BRIDGE, name):
            continue
        ports = row.get("bridge_ports")
        uplink = isinstance(ports, str) and ports.strip() not in ("", "none")
        bridges[name] = {"type": kind,
                         "vlan_supported": kind == "OVSBridge" or _flag(row.get("bridge_vlan_aware")) or uplink}
    details = {row.get("vnet"): row for row in _rows(vnets) if isinstance(row.get("vnet"), str)}
    for row in _rows(any_bridge):
        name = row.get("iface")
        if (row.get("type") != "vnet" or row.get("active", 1) in (0, "0", False) or not isinstance(name, str)
                or not re.fullmatch(BRIDGE, name) or name in bridges):
            continue
        detail = details.get(name, {})
        vnet = {"type": "vnet", "vlan_supported": _flag(row.get("vlanaware")) or _flag(detail.get("vlanaware"))}
        zone, tag, alias = detail.get("zone", row.get("zone")), detail.get("tag", row.get("tag")), detail.get("alias")
        if isinstance(zone, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,7}", zone):
            vnet["zone"] = zone
        if isinstance(tag, str) and re.fullmatch(r"[0-9]{1,8}", tag):
            tag = int(tag)
        if isinstance(tag, int) and 1 <= tag <= 16777215:
            vnet["tag"] = tag
        if isinstance(alias, str) and alias.isprintable() and 0 < len(alias) <= 256:
            vnet["alias"] = alias
        bridges[name] = vnet
    return bridges


def _vlan_identity(row):
    """(name, raw device, VLAN ID) of one Linux VLAN interface, or None."""
    name = row.get("iface")
    if not isinstance(name, str) or not re.fullmatch(BRIDGE, name):
        return None
    raw, tag = row.get("vlan-raw-device"), row.get("vlan-id")
    dotted = re.fullmatch(r"(.+)\.([0-9]{1,4})", name)
    bare = re.fullmatch(r"vlan([0-9]{1,4})", name)
    if dotted:
        raw, tag = raw or dotted[1], tag if tag is not None else dotted[2]
    elif bare and tag is None:
        tag = bare[1]
    if isinstance(tag, str) and re.fullmatch(r"[0-9]{1,4}", tag):
        tag = int(tag)
    if not isinstance(tag, int) or not 1 <= tag <= 4094 or not isinstance(raw, str) or not re.fullmatch(BRIDGE, raw):
        return None
    return name, raw, tag


def _vlans(network, bridges):
    """Host VLAN interfaces a NIC can reach, as the LXC wizard offers them:
    a port of a bridge is that bridge untagged; one on top of a bridge that
    takes tags is that bridge with the tag."""
    ports = {}
    for row in _rows(network):
        members = row.get("bridge_ports")
        if row.get("type") == "bridge" and row.get("iface") in bridges and isinstance(members, str):
            for port in members.split():
                ports.setdefault(port, row["iface"])
    vlans = {}
    for row in _rows(network):
        if row.get("type") != "vlan" or not _flag(row.get("active")):
            continue
        identity = _vlan_identity(row)
        if identity is None:
            continue
        name, raw, tag = identity
        if ports.get(name) in bridges:
            vlans[name] = {"vlan_id": tag, "bridge": ports[name], "tagged": False}
        elif raw in bridges and bridges[raw]["vlan_supported"] and bridges[raw]["type"] != "vnet":
            vlans[name] = {"vlan_id": tag, "bridge": raw, "tagged": True}
    return vlans


def _context():
    node = _node()
    prefix = f"/nodes/{node}"
    with ThreadPoolExecutor(max_workers=6) as pool:
        status = pool.submit(_read, f"{prefix}/status")
        nextid = pool.submit(_read, "/cluster/nextid")
        storage = pool.submit(_read, f"{prefix}/storage", enabled=1)
        network = pool.submit(_read, f"{prefix}/network")
        any_bridge = pool.submit(_optional, f"{prefix}/network", type="any_bridge")
        vnets = pool.submit(_optional, "/cluster/sdn/vnets", running=1)
        status, nextid, storage, network = status.result(), nextid.result(), storage.result(), network.result()
        any_bridge, vnets = any_bridge.result(), vnets.result()
    if not isinstance(status, dict):
        raise VmCreateError("pve_unavailable")
    storages, iso_storages = {}, []
    for row in _rows(storage):
        name = row.get("storage")
        if not isinstance(name, str) or not re.fullmatch(STORAGE, name):
            continue
        if not _flag(row.get("active", 1)) or not _flag(row.get("enabled", 1)):
            continue
        content = _content(row)
        if "images" in content:
            storages[name] = {"type": str(row.get("type") or ""), "available_bytes": _number(row.get("avail"))}
        if "iso" in content:
            iso_storages.append(name)
    isos = []
    if iso_storages:
        with ThreadPoolExecutor(max_workers=min(6, len(iso_storages))) as pool:
            listings = list(pool.map(lambda name: _optional(f"{prefix}/storage/{name}/content", content="iso"),
                                     iso_storages))
        for name, listing in zip(iso_storages, listings):
            for row in _rows(listing):
                volume = row.get("volid")
                if isinstance(volume, str) and volume.startswith(f"{name}:iso/") and ISO.fullmatch(volume):
                    isos.append(volume)
    bridges = _bridges(network, any_bridge, vnets)
    try:
        next_vmid = int(nextid)
    except (TypeError, ValueError):
        raise VmCreateError("pve_unavailable") from None
    return {
        "node": node,
        "next_vmid": next_vmid,
        "limits": {"cores": max(1, _number((status.get("cpuinfo") or {}).get("cpus"), 1)),
                   "memory_mib": max(64, _number((status.get("memory") or {}).get("total")) // (1 << 20))},
        "isos": sorted(set(isos), key=str.lower),
        "storages": dict(sorted(storages.items())),
        "bridges": dict(sorted(bridges.items())),
        "vlans": dict(sorted(_vlans(network, bridges).items())),
    }


# ── The spec ─────────────────────────────────────────────────────────────────

def _integer(value, low, high, field):
    if type(value) is not int or not low <= value <= high:
        raise VmCreateError("invalid_field", field)
    return value


def _choice(value, options, field):
    if value not in options:
        raise VmCreateError("invalid_field", field)
    return value


def _boolean(value, field):
    if type(value) is not bool:
        raise VmCreateError("invalid_field", field)
    return value


def validate(spec, context):
    """The spec as Proxmox will receive it, or VmCreateError(code, field)."""
    if type(spec) is not dict or not spec.keys() <= SPEC_FIELDS or not {"vmid", "name", "disk"} <= spec.keys():
        raise VmCreateError("invalid_field")
    ostype = _choice(spec.get("ostype", "l26"), OSTYPES, "ostype")
    windows = ostype in WINDOWS
    name = spec["name"]
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise VmCreateError("invalid_field", "name")
    result = {
        "vmid": _integer(spec["vmid"], 100, 999999999, "vmid"),
        "name": name,
        "ostype": ostype,
        "machine": _choice(spec.get("machine", "q35"), MACHINES, "machine"),
        "bios": _choice(spec.get("bios", "ovmf" if windows else "seabios"), BIOSES, "bios"),
        "tpm": _boolean(spec.get("tpm", ostype == "win11"), "tpm"),
        "cpu": _choice(spec.get("cpu", "x86-64-v2-AES"), CPU_TYPES, "cpu"),
        "cores": _integer(spec.get("cores", 2), 1, context["limits"]["cores"], "cores"),
        "memory_mib": _integer(spec.get("memory_mib", 4096 if windows else 2048), 64,
                               context["limits"]["memory_mib"], "memory_mib"),
        "agent": _boolean(spec.get("agent", True), "agent"),
        "onboot": _boolean(spec.get("onboot", False), "onboot"),
        "start": _boolean(spec.get("start", False), "start"),
    }
    for key in ("iso", "virtio_iso"):
        volume = spec.get(key) or None
        if volume is not None and volume not in context["isos"]:
            raise VmCreateError("iso_unavailable", key)
        result[key] = volume
    if result["virtio_iso"] and not windows:
        raise VmCreateError("invalid_field", "virtio_iso")

    disk = spec["disk"]
    if type(disk) is not dict or not disk.keys() <= DISK_FIELDS or "storage" not in disk:
        raise VmCreateError("invalid_field", "disk")
    if disk["storage"] not in context["storages"]:
        raise VmCreateError("storage_unavailable", "disk.storage")
    bus = _choice(disk.get("bus", "scsi"), BUSES, "disk.bus")
    result["disk"] = {
        "storage": disk["storage"],
        "size_gib": _integer(disk.get("size_gib", 32), 1, 65536, "disk.size_gib"),
        "bus": bus,
        "discard": _boolean(disk.get("discard", True), "disk.discard"),
        # virtio-blk has no SSD emulation.
        "ssd": _boolean(disk.get("ssd", bus != "virtio"), "disk.ssd") and bus != "virtio",
    }

    network = spec.get("network")
    if network is None:
        result["network"] = None
    else:
        if type(network) is not dict or not network.keys() <= NETWORK_FIELDS or "bridge" not in network:
            raise VmCreateError("invalid_field", "network")
        bridge = context["bridges"].get(network["bridge"])
        if bridge is None:
            raise VmCreateError("bridge_unavailable", "network.bridge")
        tag = network.get("vlan_tag")
        if tag is not None:
            _integer(tag, 1, 4094, "network.vlan_tag")
            if not bridge["vlan_supported"]:
                raise VmCreateError("invalid_field", "network.vlan_tag")
        result["network"] = {
            "bridge": network["bridge"], "vlan_tag": tag,
            "model": _choice(network.get("model", "virtio"), NIC_MODELS, "network.model"),
            "firewall": _boolean(network.get("firewall", True), "network.firewall"),
        }
    return result


def arguments(spec, context):
    """The pvesh arguments that create the VM of a checked spec."""
    disk, network = spec["disk"], spec["network"]
    storage = disk["storage"]
    on_files = context["storages"][storage]["type"] in FILE_STORAGES
    bus = disk["bus"]
    slot = f"{bus}0"
    options = [f"{storage}:{disk['size_gib']}"]
    if on_files:
        options.append("format=qcow2")
    if bus in ("scsi", "virtio"):
        options.append("iothread=1")
    if disk["discard"]:
        options.append("discard=on")
    if disk["ssd"]:
        options.append("ssd=1")
    command = [
        "pvesh", "create", f"/nodes/{context['node']}/qemu",
        "--vmid", str(spec["vmid"]), "--name", spec["name"], "--ostype", spec["ostype"],
        "--machine", spec["machine"], "--bios", spec["bios"], "--cpu", spec["cpu"],
        "--sockets", "1", "--cores", str(spec["cores"]), "--memory", str(spec["memory_mib"]),
        "--scsihw", "virtio-scsi-single", f"--{slot}", ",".join(options),
        "--agent", "1" if spec["agent"] else "0", "--onboot", "1" if spec["onboot"] else "0",
    ]
    raw = ",format=raw" if on_files else ""
    if spec["bios"] == "ovmf":
        # Windows boots with the Microsoft keys enrolled; most installers of
        # other systems are not signed for them.
        keys = "1" if spec["ostype"] in WINDOWS else "0"
        command += ["--efidisk0", f"{storage}:1,efitype=4m,pre-enrolled-keys={keys}{raw}"]
    if spec["tpm"]:
        command += ["--tpmstate0", f"{storage}:1,version=v2.0{raw}"]
    order = [slot]
    if spec["iso"]:
        command += ["--ide2", f"{spec['iso']},media=cdrom"]
        order.append("ide2")
    if spec["virtio_iso"]:
        command += ["--ide0", f"{spec['virtio_iso']},media=cdrom"]
    if network:
        nic = [network["model"], f"bridge={network['bridge']}"]
        if network["firewall"]:
            nic.append("firewall=1")
        if network["vlan_tag"] is not None:
            nic.append(f"tag={network['vlan_tag']}")
        command += ["--net0", ",".join(nic)]
        order.append("net0")
    command += ["--boot", "order=" + ";".join(order)]
    if spec["ostype"] in WINDOWS:
        command += ["--tablet", "1"]
    return command + ["--output-format", "json"]


def _vmid_free(vmid):
    """Proxmox answers /cluster/nextid with the ID asked for only when it is free."""
    code, out, _err = _run(["pvesh", "get", "/cluster/nextid", "--vmid", str(vmid), "--output-format", "json"])
    try:
        return code == 0 and int(json.loads(out)) == vmid
    except (TypeError, ValueError):
        return False


# ── Operations ───────────────────────────────────────────────────────────────

def _public(operation):
    return {key: operation[key] for key in
            ("id", "node", "vmid", "name", "steps", "phase", "status", "reason", "warned", "log")}


def _prune(now):
    for key in [key for key, item in _operations.items()
                if item["status"] != "running" and now - item["created"] > OPERATION_AGE]:
        del _operations[key]


def _update(operation, **changes):
    with _lock:
        operation.update(changes)


def _submit(command):
    """The UPID of the task a pvesh call started, or VmCreateError with the
    reason Proxmox gave."""
    code, out, err = _run(command, timeout=60)
    if code != 0:
        raise VmCreateError(_message(err, out) or "refused")
    task = next((line.strip().strip('"') for line in reversed(out.splitlines()) if line.strip()), "")
    if not UPID.fullmatch(task):
        raise VmCreateError("unconfirmed")
    return task


def _wait(node, upid, timeout, sleep=time.sleep, clock=time.monotonic):
    """The exit status of a task, or None when it did not end in time."""
    deadline = clock() + timeout
    while clock() < deadline:
        try:
            status = _read(f"/nodes/{node}/tasks/{upid}/status")
        except VmCreateError:
            status = None
        if isinstance(status, dict) and status.get("status") == "stopped":
            return str(status.get("exitstatus") or "")
        sleep(1)
    return None


def _log_tail(node, upid):
    try:
        rows = _read(f"/nodes/{node}/tasks/{upid}/log", limit=1000)
    except VmCreateError:
        return []
    lines = [str(row.get("t") or "") for row in _rows(rows)]
    return [line[:300] for line in lines if line and line != "TASK OK"][-LOG_TAIL:]


def _run_step(operation, phase, command):
    """Run one Proxmox task of an operation; True when it ended well."""
    _update(operation, phase=phase)
    node = operation["node"]
    try:
        upid = _submit(command)
    except VmCreateError as error:
        _update(operation, log={**operation["log"], phase: [error.code]})
        return False
    exitstatus = _wait(node, upid, TASK_TIMEOUT[phase])
    if exitstatus is None:
        _update(operation, reason=f"{phase}_timeout")
        return False
    warned = bool(re.fullmatch(r"WARNINGS: \d+", exitstatus))
    ok = exitstatus == "OK" or warned
    if warned or not ok:
        changes = {"log": {**operation["log"], phase: _log_tail(node, upid) or [exitstatus]}}
        if warned:
            changes["warned"] = [*operation["warned"], phase]
        _update(operation, **changes)
    return ok


def _background(target, *args):
    threading.Thread(target=target, args=args, name="vm-create", daemon=True).start()


def _execute(operation, command):
    node, vmid = operation["node"], operation["vmid"]
    try:
        if not _run_step(operation, "create", command):
            _update(operation, status="failed", reason=operation["reason"] or "create_failed")
            return
        _invalidate_guest_cache()
        if "start" in operation["steps"]:
            started = _run_step(operation, "start", ["pvesh", "create", f"/nodes/{node}/qemu/{vmid}/status/start",
                                                     "--output-format", "json"])
            if not started:
                _update(operation, status="partial", reason=operation["reason"] or "start_failed")
                return
        _update(operation, status="succeeded")
    except Exception:
        _update(operation, status="failed", reason="create_failed")
    finally:
        _invalidate_guest_cache()


# ── Routes ───────────────────────────────────────────────────────────────────

@vm_create_bp.get("/context")
@require_admin_scope
@_admin
def context(_actor):
    try:
        return jsonify(_context())
    except VmCreateError as error:
        return _error(error.code, 503)


@vm_create_bp.post("/create")
@require_admin_scope
@_admin
def create(actor):
    body = request.get_json(silent=True)
    if type(body) is not dict or set(body) != {"spec", "confirmed"} or body["confirmed"] is not True:
        return _error("confirmation_required", 422)
    try:
        current = _context()
    except VmCreateError as error:
        return _error(error.code, 503)
    try:
        spec = validate(body["spec"], current)
    except VmCreateError as error:
        return _error(error.code, 422, error.field)
    with _lock:
        if any(item["status"] == "running" and item["vmid"] == spec["vmid"] for item in _operations.values()):
            return _error("vmid_in_use", 409, "vmid")
    if not _vmid_free(spec["vmid"]):
        return _error("vmid_in_use", 409, "vmid")
    now = time.time()
    operation = {
        "id": uuid4().hex, "actor": actor, "node": current["node"], "vmid": spec["vmid"], "name": spec["name"],
        "steps": ["create", "start"] if spec["start"] else ["create"], "phase": "create",
        "status": "running", "reason": None, "warned": [], "log": {}, "created": now,
    }
    with _lock:
        _prune(now)
        _operations[operation["id"]] = operation
    _background(_execute, operation, arguments(spec, current))
    with _lock:
        return jsonify(_public(operation)), 202


@vm_create_bp.get("/status/<op_id>")
@require_admin_scope
@_admin
def status(actor, op_id):
    with _lock:
        operation = _operations.get(op_id)
        if operation is None or operation["actor"] != actor:
            return _error("operation_unknown", 404)
        return jsonify(_public(operation))
