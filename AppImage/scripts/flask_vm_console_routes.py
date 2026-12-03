"""In-page consoles of QEMU VMs: noVNC over a WebSocket, and the virt-viewer
file of a SPICE display. See vm_console.py for how a console reaches a VM.

Opening a console takes two steps, as a terminal does. A POST, which needs
the `terminal` permission, checks the VM and returns a session id with the
one-time VNC password noVNC answers with. The WebSocket then needs a
terminal ticket as well as that session id, which it uses once.
"""

from __future__ import annotations

from flask import Blueprint, jsonify, request

from flask_terminal_routes import _ws_auth_check, sock
from jwt_middleware import require_admin_scope
from pbs_manager import is_pbs_host
import vm_console

vm_console_bp = Blueprint("vm_console", __name__)


def _error(exc: vm_console.ConsoleError):
    body = {"error": exc.code}
    if exc.detail:
        body["detail"] = exc.detail
    return jsonify(body), exc.status


@vm_console_bp.route("/api/vms/<int:vmid>/console/vnc", methods=["POST"])
@require_admin_scope
def open_vnc_console(vmid):
    if is_pbs_host():
        return jsonify(error="pve_required"), 404
    try:
        node = vm_console.guest_node(vmid)
        status = vm_console.vm_status(node, vmid)
        if status.get("status") != "running":
            raise vm_console.ConsoleError("not_running", 409)
        display = vm_console.display_of(vm_console.read_config(node, vmid))
        local = vm_console.local_node()
        ip = None if node == local else vm_console.node_ip(node)
        command = vm_console.proxy_command(vmid, node, local, ip)
        session, password = vm_console.open_session(vmid, node, command)
    except vm_console.ConsoleError as exc:
        return _error(exc)
    response = jsonify({
        "session": session,
        "password": password,
        "node": node,
        "display": display,
        "spice": bool(status.get("spice")) or display == "spice",
    })
    response.headers["Cache-Control"] = "no-store"
    return response


@vm_console_bp.route("/api/vms/<int:vmid>/console/spice", methods=["POST"])
@require_admin_scope
def spice_console_file(vmid):
    if is_pbs_host():
        return jsonify(error="pve_required"), 404
    data = request.get_json(silent=True) or {}
    try:
        proxy = vm_console.normalise_proxy(data.get("proxy"))
        node = vm_console.guest_node(vmid)
        config = vm_console.spice_config(node, vmid, proxy)
    except vm_console.ConsoleError as exc:
        return _error(exc)
    response = jsonify({"file": vm_console.spice_file(config),
                        "filename": f"pve-spice-{int(vmid)}.vv"})
    response.headers["Cache-Control"] = "no-store"
    return response


@sock.route("/ws/vnc/<int:vmid>")
def vnc_console_websocket(ws, vmid):
    """Carry noVNC's RFB stream to `qm vncproxy` for one console session."""
    if not _ws_auth_check("terminal"):
        ws.close(reason=1008, message="Authentication required")
        return
    session = vm_console.take_session(request.args.get("session", ""), vmid)
    if session is None:
        ws.close(reason=1008, message="Console session expired")
        return
    try:
        proc = vm_console.spawn(session)
    except OSError as exc:
        ws.close(reason=1011, message=vm_console.close_reason(str(exc)))
        return
    detail = vm_console.bridge(ws, proc)
    try:
        ws.close(reason=1000 if not detail else 1011, message=vm_console.close_reason(detail))
    except Exception:
        pass
