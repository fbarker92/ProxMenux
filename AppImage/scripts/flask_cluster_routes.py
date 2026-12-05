"""The cluster as a whole: every node and guest, HA, migration and maintenance.

The per-node tabs show this host. This module serves the Cluster tab, which
shows every member at once and acts on any of them:

* nodes, guests and quorum come from Proxmox's own status files in /etc/pve
  (console_snapshot reads them without a Perl process), with pvesh as the
  fallback;
* HA comes from `pvesh /cluster/ha/...`, cached for a few seconds, and is
  not read at all on a cluster that never configured HA;
* power control of a guest stays on /api/vms/<vmid>/control, which already
  runs on the node of the guest; this module adds migration, HA membership
  of a guest and the HA maintenance mode of a node.

Every action is checked against the cluster as this host sees it: a target
or a node has to be a member, a task has to be one of the kinds started here.
"""

import json
import os
import re
import subprocess
import sys
import threading
import time

from flask import Blueprint, jsonify, request

import console_snapshot
from jwt_middleware import require_auth
from pbs_manager import is_pbs_host

cluster_bp = Blueprint("cluster", __name__)

HA_DIR = "/etc/pve/ha"
HA_CACHE_TTL_S = 10
NODE_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,61}[A-Za-z0-9])?")
UPID = re.compile(r"UPID:([A-Za-z0-9](?:[A-Za-z0-9.-]{0,61}[A-Za-z0-9])?):[0-9A-Fa-f]+:[0-9A-Fa-f]+:"
                  r"[0-9A-Fa-f]+:([a-z]+):([0-9]*):[\w.@!-]+:")
MIGRATION_TASKS = frozenset({"qmigrate", "vzmigrate", "hamigrate", "harelocate"})
LOG_TAIL = 20

_ha_lock = threading.Lock()
_ha_cache = {"value": None, "time": 0.0}


class ClusterError(Exception):
    def __init__(self, message, status=502, code="cluster_unavailable"):
        super().__init__(message)
        self.status = status
        self.code = code


# ── Proxmox access ───────────────────────────────────────────────────────────

def _run(command, timeout=15):
    """(returncode, stdout, stderr) of a command, never through a shell."""
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return 1, "", str(error)
    return result.returncode, result.stdout or "", result.stderr or ""


def _pvesh_json(args, timeout=15):
    code, out, err = _run(["pvesh", *args, "--output-format", "json"], timeout)
    if code != 0:
        raise ClusterError(_message(err, out) or "pvesh failed")
    try:
        return json.loads(out) if out.strip() else None
    except ValueError:
        raise ClusterError("pvesh returned no JSON") from None


def _message(*texts):
    """The last useful line Proxmox printed, bounded."""
    for text in texts:
        lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
        if lines:
            return lines[-1][:500]
    return ""


def _resources():
    try:
        raw = console_snapshot.mirror_resources()
    except Exception:
        raw = _pvesh_json(["get", "/cluster/resources"])
    return console_snapshot.normalize_resources(raw)


def _status():
    try:
        raw = console_snapshot.mirror_cluster_status()
    except Exception:
        raw = _pvesh_json(["get", "/cluster/status"])
    return console_snapshot.normalize_cluster_status(raw)


def _local_node(status):
    local = next((m["name"] for m in status["members"] if m.get("local")), None)
    if local:
        return local
    try:
        import pve_mirror
        return pve_mirror.local_node()
    except Exception:
        return None


def _invalidate_guest_cache():
    """The VMs tab caches the resources of the cluster; a move changes them."""
    server = sys.modules.get("flask_server")
    try:
        server._pvesh_cache["cluster_resources_vm_time"] = 0
    except Exception:
        pass


# ── HA ───────────────────────────────────────────────────────────────────────

def _ha_configured():
    return any(os.path.exists(os.path.join(HA_DIR, name))
               for name in ("manager_status", "resources.cfg"))


def _dict(value):
    return value if isinstance(value, dict) else {}


def _text(value):
    return value if isinstance(value, str) else None


def _ha_read():
    if not _ha_configured():
        return {"configured": False, "error": None, "master": None, "nodes": {}, "resources": {}}
    try:
        status = _dict(_pvesh_json(["get", "/cluster/ha/status/manager_status"]))
        rows = _pvesh_json(["get", "/cluster/ha/resources"]) or []
    except ClusterError as error:
        return {"configured": True, "error": str(error), "master": None, "nodes": {}, "resources": {}}
    manager = _dict(status.get("manager_status"))
    lrm = _dict(status.get("lrm_status"))
    node_status = _dict(manager.get("node_status"))
    node_request = _dict(manager.get("node_request"))
    services = _dict(manager.get("service_status"))

    nodes = {}
    for name in set(node_status) | set(node_request) | set(lrm):
        own = _dict(lrm.get(name))
        state = _text(node_status.get(name))
        nodes[name] = {
            "status": state,
            "lrm_mode": _text(own.get("mode")),
            "lrm_state": _text(own.get("state")),
            "maintenance": state == "maintenance" or own.get("mode") == "maintenance",
            "maintenance_requested": bool(_dict(node_request.get(name)).get("maintenance")),
        }

    resources = {}
    for row in rows if isinstance(rows, list) else []:
        sid = _text(_dict(row).get("sid"))
        if sid is None:
            continue
        service = _dict(services.get(sid))
        resources[sid] = {
            "sid": sid,
            "requested": _text(row.get("state")) or "started",
            "state": _text(service.get("state")),
            "node": _text(service.get("node")),
            "group": _text(row.get("group")),
        }
    return {"configured": True, "error": None, "master": _text(manager.get("master_node")),
            "nodes": nodes, "resources": resources}


def _ha():
    with _ha_lock:
        now = time.monotonic()
        if _ha_cache["value"] is None or now - _ha_cache["time"] >= HA_CACHE_TTL_S:
            _ha_cache["value"] = _ha_read()
            _ha_cache["time"] = now
        return _ha_cache["value"]


def _forget_ha():
    with _ha_lock:
        _ha_cache["value"] = None


def _sid(guest):
    return f"{'ct' if guest['type'] == 'lxc' else 'vm'}:{guest['vmid']}"


# ── Views ────────────────────────────────────────────────────────────────────

def _summary(status, local):
    return {"is_cluster": status["is_cluster"], "name": status["name"], "quorate": status["quorate"],
            "nodes_total": status["nodes_total"], "nodes_online": status["nodes_online"],
            "local_node": local}


def _overview():
    status = _status()
    resources = _resources()
    local = _local_node(status)
    ha = _ha()
    members = {m["name"]: m for m in status["members"] if isinstance(m.get("name"), str)}

    guests = []
    counts = {}
    for row in resources["guests"]:
        guest = {key: row.get(key) for key in (
            "vmid", "name", "node", "type", "status", "cpu", "maxcpu", "mem", "maxmem",
            "disk", "maxdisk", "uptime", "tags", "template", "lock")}
        guest["template"] = bool(guest["template"])
        guest["ha"] = ha["resources"].get(_sid(guest))
        guests.append(guest)
        if not guest["template"]:
            count = counts.setdefault(guest["node"], {"total": 0, "running": 0, "vms": 0, "cts": 0})
            count["total"] += 1
            count["running"] += guest["status"] == "running"
            count["vms" if guest["type"] == "qemu" else "cts"] += 1
    guests.sort(key=lambda guest: (guest["vmid"] is None, guest["vmid"] or 0))

    nodes = []
    by_name = {node["name"]: node for node in resources["nodes"] if isinstance(node.get("name"), str)}
    for name in sorted(set(by_name) | set(members)):
        row = by_name.get(name, {})
        online = members.get(name, {}).get("online")
        state = row.get("status") or ("online" if online else "offline" if online is False else "unknown")
        nodes.append({
            "name": name, "status": state, "local": name == local,
            "ip": members.get(name, {}).get("ip"), "nodeid": members.get(name, {}).get("nodeid"),
            **{key: row.get(key) for key in ("cpu", "maxcpu", "mem", "maxmem", "disk", "maxdisk", "uptime")},
            "guests": counts.get(name, {"total": 0, "running": 0, "vms": 0, "cts": 0}),
            "ha": ha["nodes"].get(name),
        })

    return {
        "cluster": _summary(status, local),
        "nodes": nodes,
        "guests": guests,
        "truncated": resources["truncated"],
        "ha": {"configured": ha["configured"], "error": ha["error"], "master": ha["master"]},
        "observed_at": int(time.time()),
    }


def _guest(vmid):
    """The guest with this id anywhere in the cluster, the online members and
    the cluster status."""
    resources = _resources()
    guest = next((g for g in resources["guests"] if g.get("vmid") == vmid), None)
    if guest is None:
        raise ClusterError("Guest not found", 404, "guest_not_found")
    status = _status()
    online = sorted(m["name"] for m in status["members"]
                    if m.get("online") and isinstance(m.get("name"), str)) if status["is_cluster"] else []
    return guest, online, status


def _reasons(details):
    """Why Proxmox refuses a target, as (kind, items) without nested data."""
    out = []
    for kind, value in _dict(details).items():
        if isinstance(value, list):
            items = [v if isinstance(v, str) else json.dumps(v, sort_keys=True)[:200] for v in value]
        elif isinstance(value, dict):
            items = sorted(str(key) for key in value)
        else:
            items = [str(value)[:200]]
        out.append({"kind": str(kind), "items": items[:20]})
    return out


def _precheck(guest, online):
    node, kind, vmid = guest["node"], guest["type"], guest["vmid"]
    result = {"vmid": vmid, "name": guest.get("name"), "node": node, "type": kind,
              "running": guest.get("status") == "running", "source": "members",
              "local_disks": [], "local_resources": [], "targets": []}
    try:
        data = _pvesh_json(["get", f"/nodes/{node}/{kind}/{vmid}/migrate"])
    except ClusterError:
        data = None  # containers before PVE 9 have no preconditions to ask
    allowed, refused = None, {}
    if isinstance(data, dict):
        # QEMU answers with underscores, containers (PVE 9) with hyphens.
        result["source"] = "proxmox"
        if "running" in data:
            result["running"] = bool(data["running"])
        listed = data.get("allowed_nodes", data.get("allowed-nodes"))
        allowed = set(listed) if isinstance(listed, list) else None
        refused = _dict(data.get("not_allowed_nodes", data.get("not-allowed-nodes")))
        disks = data.get("local_disks", data.get("local-disks"))
        for disk in disks if isinstance(disks, list) else []:
            if isinstance(disk, dict) and isinstance(disk.get("volid"), str):
                result["local_disks"].append({"volid": disk["volid"], "size": disk.get("size"),
                                              "cdrom": bool(disk.get("cdrom"))})
        local = data.get("local_resources", data.get("local-resources"))
        result["local_resources"] = [str(item)[:100] for item in local] if isinstance(local, list) else []
    for name in (name for name in online if name != node):
        reasons = _reasons(refused.get(name))
        ok = not reasons and (allowed is None or name in allowed)
        result["targets"].append({"node": name, "allowed": ok, "reasons": reasons})
    result["live"] = kind == "qemu" and result["running"]
    result["restart"] = kind == "lxc" and result["running"]
    return result


# ── Routes ───────────────────────────────────────────────────────────────────

def _error(error):
    return jsonify({"error": str(error), "code": error.code}), error.status


def _fail(message, code, status):
    return jsonify({"error": message, "code": code}), status


def _not_pve():
    return _fail("Proxmox Backup Server has no cluster", "not_pve", 404)


@cluster_bp.route("/api/cluster/status", methods=["GET"])
@require_auth
def cluster_status():
    if is_pbs_host():
        return jsonify({"is_cluster": False})
    try:
        status = _status()
        return jsonify(_summary(status, _local_node(status)))
    except (ClusterError, ValueError) as error:
        return jsonify({"is_cluster": False, "error": str(error)})


@cluster_bp.route("/api/cluster/overview", methods=["GET"])
@require_auth
def cluster_overview():
    if is_pbs_host():
        return _not_pve()
    try:
        return jsonify(_overview())
    except ClusterError as error:
        return _error(error)
    except ValueError as error:
        return _fail(str(error), "cluster_unavailable", 502)


@cluster_bp.route("/api/cluster/guests/<int:vmid>/migrate", methods=["GET"])
@require_auth
def migrate_precheck(vmid):
    if is_pbs_host():
        return _not_pve()
    try:
        guest, online, _cluster = _guest(vmid)
        return jsonify(_precheck(guest, online))
    except ClusterError as error:
        return _error(error)
    except ValueError as error:
        return _fail(str(error), "cluster_unavailable", 502)


@cluster_bp.route("/api/cluster/guests/<int:vmid>/migrate", methods=["POST"])
@require_auth
def migrate(vmid):
    if is_pbs_host():
        return _not_pve()
    body = request.get_json(silent=True) or {}
    target = body.get("target")
    if not isinstance(target, str) or not NODE_NAME.fullmatch(target):
        return _fail("Invalid target node", "invalid_target", 400)
    try:
        guest, online, status = _guest(vmid)
    except ClusterError as error:
        return _error(error)
    except ValueError as error:
        return _fail(str(error), "cluster_unavailable", 502)
    if status["quorate"] is False:
        return _fail("The cluster is not quorate", "not_quorate", 409)
    if target == guest["node"] or target not in online:
        return _fail("The target is not another online node", "invalid_target", 400)
    if guest.get("template"):
        return _fail("Templates are not migrated from here", "template", 400)

    kind, node = guest["type"], guest["node"]
    running = guest.get("status") == "running"
    command = ["pvesh", "create", f"/nodes/{node}/{kind}/{vmid}/migrate", "--target", target]
    if kind == "qemu":
        if running:
            command += ["--online", "1"]
        if body.get("with_local_disks") is True:
            command += ["--with-local-disks", "1"]
    elif running:
        command += ["--restart", "1"]

    lock = None
    if kind == "lxc" and node == _local_node(status):
        # A check or update job of the Monitor runs inside a local CT; it
        # must not lose its container half-way.
        try:
            import lxc_check_job
            lock = lxc_check_job.acquire(vmid)
        except BlockingIOError:
            return _fail("Another container operation is running", "busy", 409)
        except Exception:
            lock = None
    try:
        code, out, err = _run(command, timeout=60)
    finally:
        if lock is not None:
            lock.close()
    if code != 0:
        return _fail(_message(err, out) or "Migration was refused", "refused", 502)
    task = next((line.strip().strip('"') for line in reversed(out.splitlines()) if line.strip()), "")
    match = UPID.fullmatch(task)
    if not match or match.group(2) not in MIGRATION_TASKS or match.group(3) not in ("", str(vmid)):
        return _fail("Proxmox did not confirm a migration task", "unconfirmed", 502)
    _invalidate_guest_cache()
    _forget_ha()
    return jsonify({"task": task, "ha": match.group(2).startswith("ha"),
                    "node": node, "target": target, "vmid": vmid})


@cluster_bp.route("/api/cluster/tasks/<path:upid>", methods=["GET"])
@require_auth
def task_status(upid):
    match = UPID.fullmatch(upid)
    if not match or match.group(2) not in MIGRATION_TASKS:
        return _fail("Invalid task", "invalid_task", 400)
    node = match.group(1)
    try:
        if node not in {m["name"] for m in _status()["members"]}:
            return _fail("The task is not on a cluster node", "invalid_task", 400)
        status = _pvesh_json(["get", f"/nodes/{node}/tasks/{upid}/status"], timeout=10)
    except (ClusterError, ValueError) as error:
        return _fail(str(error), "cluster_unavailable", 502)
    if not isinstance(status, dict) or status.get("status") not in ("running", "stopped"):
        return _fail("Invalid task status", "cluster_unavailable", 502)
    exitstatus = status.get("exitstatus")
    finished = status["status"] == "stopped"
    ok = finished and (exitstatus == "OK" or bool(re.fullmatch(r"WARNINGS: \d+", str(exitstatus or ""))))
    payload = {"status": status["status"], "exitstatus": exitstatus, "ok": ok}
    if finished:
        _invalidate_guest_cache()
        _forget_ha()
    if finished and not ok:
        try:
            log = _pvesh_json(["get", f"/nodes/{node}/tasks/{upid}/log", "--limit", "1000"], timeout=10)
        except ClusterError:
            log = []
        lines = [str(row.get("t") or "") for row in log if isinstance(row, dict)] if isinstance(log, list) else []
        payload["log"] = [line[:300] for line in lines if line][-LOG_TAIL:]
    return jsonify(payload)


@cluster_bp.route("/api/cluster/guests/<int:vmid>/ha", methods=["POST"])
@require_auth
def guest_ha(vmid):
    """Put a guest under HA, or take it out. A new resource asks for the
    state the guest is in, so adding it never starts or stops it."""
    if is_pbs_host():
        return _not_pve()
    managed = (request.get_json(silent=True) or {}).get("managed")
    if not isinstance(managed, bool):
        return _fail("managed must be true or false", "invalid_request", 400)
    try:
        guest, _online, status = _guest(vmid)
    except ClusterError as error:
        return _error(error)
    except ValueError as error:
        return _fail(str(error), "cluster_unavailable", 502)
    if not status["is_cluster"]:
        return _fail("HA needs a cluster", "not_cluster", 409)
    if guest.get("template"):
        return _fail("Templates cannot be HA resources", "template", 400)
    sid = _sid(guest)
    if managed:
        state = "started" if guest.get("status") == "running" else "stopped"
        command = ["pvesh", "create", "/cluster/ha/resources", "--sid", sid, "--state", state]
    else:
        command = ["pvesh", "delete", f"/cluster/ha/resources/{sid}"]
    code, out, err = _run(command, timeout=30)
    _forget_ha()
    if code != 0:
        return _fail(_message(err, out) or "HA change was refused", "refused", 502)
    return jsonify({"sid": sid, "managed": managed})


@cluster_bp.route("/api/cluster/nodes/<node>/maintenance", methods=["POST"])
@require_auth
def node_maintenance(node):
    """HA maintenance mode: the HA guests of the node move to the others and
    stay away until it is turned off again."""
    if is_pbs_host():
        return _not_pve()
    enabled = (request.get_json(silent=True) or {}).get("enabled")
    if not isinstance(enabled, bool) or not NODE_NAME.fullmatch(node or ""):
        return _fail("Invalid request", "invalid_request", 400)
    try:
        status = _status()
    except (ClusterError, ValueError) as error:
        return _fail(str(error), "cluster_unavailable", 502)
    if not status["is_cluster"]:
        return _fail("Maintenance mode needs a cluster", "not_cluster", 409)
    if node not in {m["name"] for m in status["members"]}:
        return _fail("Not a cluster node", "invalid_node", 404)
    if status["quorate"] is False:
        return _fail("The cluster is not quorate", "not_quorate", 409)
    code, out, err = _run(["ha-manager", "crm-command", "node-maintenance",
                           "enable" if enabled else "disable", node], timeout=30)
    _forget_ha()
    if code != 0:
        return _fail(_message(err, out) or "Maintenance change was refused", "refused", 502)
    return jsonify({"node": node, "enabled": enabled})
