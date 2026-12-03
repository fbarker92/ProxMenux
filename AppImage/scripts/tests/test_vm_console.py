"""The consoles of QEMU VMs: where a VM is reached, the one-time sessions,
the RFB bridge and the routes, against a fake cluster file system."""

import json
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import flask_vm_console_routes as routes  # noqa: E402
import jwt_middleware  # noqa: E402
import vm_console  # noqa: E402

AUTH = {"Authorization": "Bearer fixture"}


def fake_cluster(root: Path):
    (root / "nodes" / "pve1" / "qemu-server").mkdir(parents=True)
    (root / "nodes" / "pve2" / "qemu-server").mkdir(parents=True)
    (root / ".vmlist").write_text(json.dumps({"ids": {
        "100": {"node": "pve1", "type": "qemu", "version": 1},
        "101": {"node": "pve2", "type": "qemu", "version": 1},
        "200": {"node": "pve1", "type": "lxc", "version": 1},
        "102": {"node": "pve3", "type": "qemu", "version": 1},
    }}))
    (root / ".members").write_text(json.dumps({"nodename": "pve1", "nodelist": {
        "pve1": {"id": 1, "online": 1, "ip": "192.0.2.11"},
        "pve2": {"id": 2, "online": 1, "ip": "192.0.2.12"},
        "pve3": {"id": 3, "online": 0, "ip": "192.0.2.13"},
    }}))
    (root / "local").symlink_to(root / "nodes" / "pve1")
    (root / "nodes" / "pve1" / "qemu-server" / "100.conf").write_text(
        "name: desktop\nvga: qxl,memory=32\n\n[snap]\nvga: std\n")
    (root / "nodes" / "pve2" / "qemu-server" / "101.conf").write_text("name: server\n")


class Placement(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cfs = Path(directory.name)
        fake_cluster(self.cfs)

    def test_a_vm_is_found_on_its_node(self):
        self.assertEqual(vm_console.guest_node(100, self.cfs), "pve1")
        self.assertEqual(vm_console.guest_node(101, self.cfs), "pve2")

    def test_a_container_or_an_unknown_guest_has_no_vm_console(self):
        with self.assertRaises(vm_console.ConsoleError) as caught:
            vm_console.guest_node(200, self.cfs)
        self.assertEqual((caught.exception.code, caught.exception.status), ("not_a_vm", 400))
        with self.assertRaises(vm_console.ConsoleError) as caught:
            vm_console.guest_node(999, self.cfs)
        self.assertEqual(caught.exception.status, 404)

    def test_the_local_node_and_the_address_of_another(self):
        self.assertEqual(vm_console.local_node(self.cfs), "pve1")
        self.assertEqual(vm_console.node_ip("pve2", self.cfs), "192.0.2.12")
        with self.assertRaises(vm_console.ConsoleError) as caught:
            vm_console.node_ip("pve3", self.cfs)
        self.assertEqual(caught.exception.code, "node_offline")

    def test_a_vm_here_runs_qm_and_elsewhere_runs_it_over_ssh(self):
        self.assertEqual(vm_console.proxy_command(100, "pve1", "pve1"),
                         ["/usr/sbin/qm", "vncproxy", "100"])
        remote = vm_console.proxy_command(101, "pve2", "pve1", "192.0.2.12")
        self.assertEqual(remote[0], "/usr/bin/ssh")
        self.assertIn("SendEnv=LC_PVE_TICKET", remote)
        self.assertIn("HostKeyAlias=pve2", remote)
        self.assertEqual(remote[-4:], ["root@192.0.2.12", "/usr/sbin/qm", "vncproxy", "101"])
        self.assertNotIn("GlobalKnownHostsFile=none", remote)

    def test_a_node_key_in_the_cluster_file_system_is_the_one_trusted(self):
        known = self.cfs / "nodes" / "pve2" / "ssh_known_hosts"
        known.write_text("pve2 ssh-ed25519 AAAA\n")
        remote = vm_console.proxy_command(101, "pve2", "pve1", "192.0.2.12", cfs=self.cfs)
        self.assertIn(f"UserKnownHostsFile={known}", remote)
        self.assertIn("GlobalKnownHostsFile=none", remote)

    def test_the_display_comes_from_the_live_configuration(self):
        self.assertEqual(vm_console.display_of(vm_console.read_config("pve1", 100, self.cfs)), "spice")
        self.assertEqual(vm_console.display_of(vm_console.read_config("pve2", 101, self.cfs)), "vnc")
        self.assertEqual(vm_console.display_of({"vga": "type=serial0"}), "serial")
        self.assertEqual(vm_console.display_of({"vga": "none"}), "none")
        self.assertEqual(vm_console.display_of({"vga": "virtio,memory=64"}), "vnc")


class Sessions(unittest.TestCase):
    def test_a_session_opens_once_for_its_vm_while_fresh(self):
        sid, password = vm_console.open_session(100, "pve1", ["qm"], now=1000)
        self.assertEqual(len(password), 8)
        self.assertIsNone(vm_console.take_session(sid, 101, now=1001))
        sid, _ = vm_console.open_session(100, "pve1", ["qm"], now=1000)
        self.assertEqual(vm_console.take_session(sid, 100, now=1001)["command"], ["qm"])
        self.assertIsNone(vm_console.take_session(sid, 100, now=1001))
        sid, _ = vm_console.open_session(100, "pve1", ["qm"], now=1000)
        self.assertIsNone(vm_console.take_session(sid, 100, now=1000 + vm_console.SESSION_TTL + 1))

    def test_the_password_reaches_qm_in_its_environment(self):
        seen = {}

        def popen(command, **kwargs):
            seen.update(command=command, env=kwargs["env"])
            return "process"

        vm_console.spawn({"command": ["qm"], "password": "abcdefgh"}, popen)
        self.assertEqual(seen["env"]["LC_PVE_TICKET"], "abcdefgh")


class FakeSocket:
    """A WebSocket that sends what it is given and records what comes back."""

    def __init__(self, incoming):
        self.incoming = queue.Queue()
        for item in incoming:
            self.incoming.put(item)
        self.sent = []
        self.connected = True

    def receive(self, timeout=None):
        try:
            return self.incoming.get(timeout=timeout)
        except queue.Empty:
            return None

    def send(self, data):
        self.sent.append(data)
        if b"".join(self.sent).endswith(b"bye"):
            self.connected = False
            self.incoming.put(None)


class Bridge(unittest.TestCase):
    def test_bytes_cross_both_ways_until_the_client_leaves(self):
        proc = subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        ws = FakeSocket([b"RFB 003.008\n", "bye"])
        self.assertEqual(vm_console.bridge(ws, proc), "")
        self.assertEqual(b"".join(ws.sent), b"RFB 003.008\nbye")
        self.assertIsNotNone(proc.poll())

    def test_what_the_proxy_says_when_it_fails_becomes_the_reason(self):
        proc = subprocess.Popen(["sh", "-c", "echo 'VM 100 not running' >&2; exit 2"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        ws = FakeSocket([])
        self.assertEqual(vm_console.bridge(ws, proc), "VM 100 not running")

    def test_a_large_frame_arrives_whole_when_the_socket_takes_part_of_each_send(self):
        from wsproto.connection import Connection, ConnectionType
        from wsproto.events import BytesMessage

        class HalfSocket:
            """A socket whose buffer takes half of each send(), as a busy one may."""
            def __init__(self):
                self.wire = b""

            def send(self, data):
                taken = data[:max(1, len(data) // 2)]
                self.wire += taken
                return len(taken)

            def sendall(self, data):
                self.wire += data

        class Server:
            connected = True

            def __init__(self):
                self.ws = Connection(ConnectionType.SERVER)
                self.sock = HalfSocket()

        payload = bytes(range(256)) * 256   # a 64 KiB framebuffer update
        server = Server()
        vm_console.binary_sender(server)(payload)
        client = Connection(ConnectionType.CLIENT)
        client.receive_data(server.sock.wire)
        received = b"".join(e.data for e in client.events() if isinstance(e, BytesMessage))
        self.assertEqual(received, payload)

    def test_a_close_reason_fits_a_close_frame(self):
        self.assertLessEqual(len(vm_console.close_reason("é" * 200).encode()), 123)


class SpiceFile(unittest.TestCase):
    def test_the_file_keeps_proxmox_escapes_and_breaks_no_line(self):
        text = vm_console.spice_file({"type": "spice", "ca": "-----BEGIN\\nX", "title": "a\nb",
                                      "delete-this-file": True, "bad key": "x"})
        self.assertEqual(text, "[virt-viewer]\ntype=spice\nca=-----BEGIN\\nX\ntitle=a\\nb\n"
                               "delete-this-file=1\n")

    def test_the_proxy_is_a_host_name_or_an_address(self):
        self.assertEqual(vm_console.normalise_proxy("pve.example.lan"), "pve.example.lan")
        self.assertEqual(vm_console.normalise_proxy("[fd00::1]"), "fd00::1")
        for bad in ("", "-oProxyCommand=x", "host name", None, "a/b"):
            with self.assertRaises(vm_console.ConsoleError):
                vm_console.normalise_proxy(bad)


class Routes(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cfs = Path(directory.name)
        fake_cluster(self.cfs)
        self.status = {"status": "running", "spice": 1}
        self.profile_name = "admin"
        self.pvesh = []
        for name in ("guest_node", "local_node", "node_ip", "read_config"):
            original = getattr(vm_console, name)
            self.enterContext(patch.object(vm_console, name,
                                           side_effect=lambda *a, _f=original: _f(*a, cfs=self.cfs)))
        self.enterContext(patch.object(vm_console, "vm_status", side_effect=lambda *_: self.status))
        self.enterContext(patch.object(vm_console, "spice_config", side_effect=self.spice))
        self.enterContext(patch.object(routes, "is_pbs_host", return_value=False))
        self.enterContext(patch.object(jwt_middleware, "load_auth_config", return_value={}))
        self.enterContext(patch.object(jwt_middleware, "access_mode", return_value="password"))
        self.enterContext(patch.object(jwt_middleware, "verify_token_full",
                                       side_effect=lambda token: (token, "full_admin") if token == "fixture" else (None, None)))
        self.enterContext(patch.object(jwt_middleware, "profile_for", side_effect=lambda *_: self.profile_name))
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(routes.vm_console_bp)
        self.client = app.test_client()

    def spice(self, node, vmid, proxy):
        self.pvesh.append((node, vmid, proxy))
        return {"type": "spice", "proxy": f"http://{proxy}:3128"}

    def test_a_running_vm_gets_a_session_and_its_display(self):
        response = self.client.post("/api/vms/100/console/vnc", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual((body["node"], body["display"], body["spice"]), ("pve1", "spice", True))
        session = vm_console.take_session(body["session"], 100)
        self.assertEqual(session["command"], ["/usr/sbin/qm", "vncproxy", "100"])
        self.assertEqual(session["password"], body["password"])

    def test_a_vm_on_another_node_is_reached_over_ssh(self):
        self.status = {"status": "running"}
        body = self.client.post("/api/vms/101/console/vnc", headers=AUTH).get_json()
        self.assertFalse(body["spice"])
        self.assertEqual(vm_console.take_session(body["session"], 101)["command"][0], "/usr/bin/ssh")

    def test_a_stopped_vm_or_a_container_has_no_console(self):
        self.status = {"status": "stopped"}
        response = self.client.post("/api/vms/100/console/vnc", headers=AUTH)
        self.assertEqual((response.status_code, response.get_json()["error"]), (409, "not_running"))
        response = self.client.post("/api/vms/200/console/vnc", headers=AUTH)
        self.assertEqual(response.status_code, 400)

    def test_a_profile_without_terminals_is_refused(self):
        self.profile_name = "operator_no_terminal"
        self.assertEqual(self.client.post("/api/vms/100/console/vnc", headers=AUTH).status_code, 403)
        self.assertEqual(self.client.post("/api/vms/100/console/spice", headers=AUTH,
                                          json={"proxy": "pve1"}).status_code, 403)

    def test_the_spice_file_points_virt_viewer_at_the_host_the_browser_used(self):
        response = self.client.post("/api/vms/100/console/spice", headers=AUTH, json={"proxy": "pve.lan"})
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["filename"], "pve-spice-100.vv")
        self.assertEqual(body["file"], "[virt-viewer]\ntype=spice\nproxy=http://pve.lan:3128\n")
        self.assertEqual(self.pvesh, [("pve1", 100, "pve.lan")])
        bad = self.client.post("/api/vms/100/console/spice", headers=AUTH, json={"proxy": "-o x"})
        self.assertEqual(bad.status_code, 400)


if __name__ == "__main__":
    unittest.main()
