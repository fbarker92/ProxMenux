"""Creating a VM from the Monitor, against a fake Proxmox node."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from flask import Flask

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import flask_vm_create_routes as routes  # noqa: E402
import jwt_middleware  # noqa: E402

NODE = "pve1"
UPID_CREATE = "UPID:pve1:0000A1B2:0001C3D4:6750F00D:qmcreate:120:root@pam:"
UPID_START = "UPID:pve1:0000A1B3:0001C3D5:6750F00E:qmstart:120:root@pam:"
STORAGES = [
    {"storage": "local", "type": "dir", "content": "iso,vztmpl,backup,images", "active": 1, "enabled": 1,
     "avail": 50 << 30},
    {"storage": "local-lvm", "type": "lvmthin", "content": "rootdir,images", "active": 1, "enabled": 1,
     "avail": 200 << 30},
    {"storage": "nas", "type": "nfs", "content": "iso", "active": 1, "enabled": 1},
    {"storage": "offline", "type": "dir", "content": "images", "active": 0, "enabled": 1},
]
ISOS = {
    "local": [{"volid": "local:iso/debian-12.iso"}, {"volid": "local:iso/virtio-win.iso"},
              {"volid": "other:iso/foreign.iso"}],
    "nas": [{"volid": "nas:iso/Win11_24H2.iso"}],
}
NETWORK = [
    {"iface": "vmbr0", "type": "bridge", "active": 1, "bridge_ports": "eno1"},
    {"iface": "vmbr1", "type": "bridge", "active": 1, "bridge_ports": "none"},
    {"iface": "vmbr2", "type": "bridge", "active": 1, "bridge_vlan_aware": 1},
    {"iface": "vmbr9", "type": "bridge", "active": 0},
    {"iface": "eno1", "type": "eth", "active": 1},
    {"iface": "vmbr2.30", "type": "vlan", "active": 1},
    {"iface": "eno2.40", "type": "vlan", "active": 1},
]
ANY_BRIDGE = NETWORK + [
    {"iface": "lab", "type": "vnet", "active": 1},
    {"iface": "trunk", "type": "vnet", "active": 1},
]
VNETS = [{"vnet": "lab", "zone": "home", "tag": 20, "alias": "Lab"}, {"vnet": "trunk", "zone": "home", "vlanaware": 1}]


class VmCreateRoutes(unittest.TestCase):
    def setUp(self):
        self.mode = "password"
        self.users = {"admin-fixture": "admin", "other-fixture": "admin", "observer-fixture": "observer"}
        self.enterContext(patch.object(jwt_middleware, "load_auth_config", return_value={}))
        self.enterContext(patch.object(jwt_middleware, "access_mode", side_effect=lambda _: self.mode))
        self.enterContext(patch.object(jwt_middleware, "verify_token_full", side_effect=self.token))
        self.enterContext(patch.object(jwt_middleware, "profile_for", side_effect=self.profile))
        self.pbs = False
        self.enterContext(patch.object(routes, "is_pbs_host", side_effect=lambda: self.pbs))
        self.enterContext(patch.object(routes, "_node", return_value=NODE))
        self.enterContext(patch.object(routes, "_run", side_effect=self.pvesh))
        self.enterContext(patch.dict(routes._operations, clear=True))
        # The background worker runs at once, so a test reads its outcome.
        self.enterContext(patch.object(routes, "_background", side_effect=lambda target, *args: target(*args)))
        self.calls = []
        self.used = {100, 101}
        self.exit = {"create": "OK", "start": "OK"}
        self.refuse_create = None
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(routes.vm_create_bp)
        self.client = app.test_client()
        self.spec = {"vmid": 120, "name": "deb12", "iso": "local:iso/debian-12.iso",
                     "disk": {"storage": "local-lvm", "size_gib": 32}, "network": {"bridge": "vmbr0"}}

    def profile(self, mode, username=None, _scope=None):
        if mode == "open":
            return "admin"
        if mode == "read_only":
            return "observer"
        return self.users.get(username)

    def token(self, token):
        return (token, "full_admin") if token in self.users else (None, None)

    def pvesh(self, command, timeout=None):
        self.calls.append(command)
        verb, path = command[1], command[2]
        params = dict(zip(command[3::2], command[4::2]))

        def ok(value):
            return 0, json.dumps(value), ""
        if verb == "get":
            if path == f"/nodes/{NODE}/status":
                return ok({"cpuinfo": {"cpus": 8}, "memory": {"total": 32 << 30}})
            if path == "/cluster/nextid":
                if "--vmid" in params:
                    vmid = int(params["--vmid"])
                    return (1, "", f"VM {vmid} already exists") if vmid in self.used else ok(str(vmid))
                return ok("102")
            if path == f"/nodes/{NODE}/storage":
                return ok(STORAGES)
            if path == f"/nodes/{NODE}/network":
                return ok(ANY_BRIDGE if params.get("--type") == "any_bridge" else NETWORK)
            if path == "/cluster/sdn/vnets":
                return ok(VNETS)
            if path.startswith(f"/nodes/{NODE}/storage/") and path.endswith("/content"):
                return ok(ISOS.get(path.split("/")[4], []))
            if path.startswith(f"/nodes/{NODE}/tasks/") and path.endswith("/status"):
                phase = "create" if "qmcreate" in path else "start"
                return ok({"status": "stopped", "exitstatus": self.exit[phase]})
            if path.endswith("/log"):
                return ok([{"n": 1, "t": "starting"}, {"n": 2, "t": "kvm: failed to start"}])
        if verb == "create":
            if path == f"/nodes/{NODE}/qemu":
                if self.refuse_create:
                    return 255, "", self.refuse_create
                self.used.add(int(params["--vmid"]))
                return ok(UPID_CREATE)
            if path.endswith("/status/start"):
                return ok(UPID_START)
        return 1, "", "unexpected call"

    def request(self, endpoint, data=None, token="admin-fixture"):
        headers = {"Authorization": "Bearer " + token} if token else {}
        return self.client.open("/api/vm-create/v1/" + endpoint, method="GET" if data is None else "POST",
                                json=data, headers=headers)

    def create(self, **changes):
        return self.request("create", {"spec": {**self.spec, **changes}, "confirmed": True})

    def created(self):
        return [call for call in self.calls if call[1] == "create" and call[2] == f"/nodes/{NODE}/qemu"]

    # ── access ──

    def test_only_admins_reach_the_routes_and_never_pvesh_before(self):
        routes_ = [("context", None), ("create", {"spec": self.spec, "confirmed": True}), ("status/abc", None)]
        for mode, token, expected in [("read_only", None, 403), ("password", None, 401),
                                      ("password", "observer-fixture", 403)]:
            self.mode = mode
            for endpoint, data in routes_:
                with self.subTest(mode=mode, token=token, endpoint=endpoint):
                    self.assertEqual(self.request(endpoint, data, token).status_code, expected)
        self.pbs, self.mode = True, "password"
        for endpoint, data in routes_:
            self.assertEqual(self.request(endpoint, data).status_code, 404)
        self.assertEqual(self.calls, [])

    def test_an_open_monitor_creates(self):
        self.mode = "open"
        self.assertEqual(self.request("context", token=None).status_code, 200)
        response = self.request("create", {"spec": self.spec, "confirmed": True}, token=None)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.request("status/" + response.json["id"], token=None).json["status"], "succeeded")

    # ── context ──

    def test_the_context_lists_what_a_new_vm_can_use_on_this_node(self):
        response = self.request("context")
        self.assertEqual(response.status_code, 200, response.json)
        context = response.json
        self.assertEqual((context["node"], context["next_vmid"]), (NODE, 102))
        self.assertEqual(context["limits"], {"cores": 8, "memory_mib": 32768})
        self.assertEqual(context["isos"], ["local:iso/debian-12.iso", "local:iso/virtio-win.iso",
                                           "nas:iso/Win11_24H2.iso"])
        self.assertEqual(sorted(context["storages"]), ["local", "local-lvm"])
        self.assertEqual(context["storages"]["local-lvm"], {"type": "lvmthin", "available_bytes": 200 << 30})
        bridges = context["bridges"]
        self.assertEqual(sorted(bridges), ["lab", "trunk", "vmbr0", "vmbr1", "vmbr2"])
        self.assertTrue(bridges["vmbr0"]["vlan_supported"])
        self.assertFalse(bridges["vmbr1"]["vlan_supported"])
        self.assertTrue(bridges["vmbr2"]["vlan_supported"])
        self.assertEqual(bridges["lab"], {"type": "vnet", "vlan_supported": False, "zone": "home", "tag": 20,
                                          "alias": "Lab"})
        self.assertTrue(bridges["trunk"]["vlan_supported"])
        self.assertEqual(context["vlans"], {"vmbr2.30": {"vlan_id": 30, "bridge": "vmbr2", "tagged": True}})

    def test_a_node_that_does_not_answer_gives_no_context(self):
        with patch.object(routes, "_run", return_value=(1, "", "ipcc_send_rec failed")):
            self.assertEqual(self.request("context").status_code, 503)

    # ── the spec ──

    def test_the_spec_is_checked_against_the_node(self):
        context = routes._context()
        for change, code, field in [
            ({"name": "bad name"}, "invalid_field", "name"),
            ({"vmid": 99}, "invalid_field", "vmid"),
            ({"vmid": "120"}, "invalid_field", "vmid"),
            ({"cores": 9}, "invalid_field", "cores"),
            ({"memory_mib": 32769}, "invalid_field", "memory_mib"),
            ({"ostype": "macos"}, "invalid_field", "ostype"),
            ({"cpu": "max; reboot"}, "invalid_field", "cpu"),
            ({"iso": "local:iso/missing.iso"}, "iso_unavailable", "iso"),
            ({"virtio_iso": "local:iso/virtio-win.iso"}, "invalid_field", "virtio_iso"),
            ({"disk": {"storage": "offline"}}, "storage_unavailable", "disk.storage"),
            ({"disk": {"storage": "local-lvm", "size_gib": 0}}, "invalid_field", "disk.size_gib"),
            ({"disk": {"storage": "local-lvm", "cache": "unsafe"}}, "invalid_field", "disk"),
            ({"network": {"bridge": "vmbr9"}}, "bridge_unavailable", "network.bridge"),
            ({"network": {"bridge": "vmbr1", "vlan_tag": 20}}, "invalid_field", "network.vlan_tag"),
            ({"network": {"bridge": "lab", "vlan_tag": 20}}, "invalid_field", "network.vlan_tag"),
            ({"extra": 1}, "invalid_field", None),
        ]:
            with self.subTest(change=change):
                with self.assertRaises(routes.VmCreateError) as caught:
                    routes.validate({**self.spec, **change}, context)
                self.assertEqual((caught.exception.code, caught.exception.field), (code, field))

    def test_a_linux_vm_on_thin_lvm(self):
        context = routes._context()
        command = routes.arguments(routes.validate({**self.spec, "start": True}, context), context)
        self.assertEqual(command, [
            "pvesh", "create", f"/nodes/{NODE}/qemu", "--vmid", "120", "--name", "deb12", "--ostype", "l26",
            "--machine", "q35", "--bios", "seabios", "--cpu", "x86-64-v2-AES", "--sockets", "1", "--cores", "2",
            "--memory", "2048", "--scsihw", "virtio-scsi-single",
            "--scsi0", "local-lvm:32,iothread=1,discard=on,ssd=1",
            "--agent", "1", "--onboot", "0", "--ide2", "local:iso/debian-12.iso,media=cdrom",
            "--net0", "virtio,bridge=vmbr0,firewall=1", "--boot", "order=scsi0;ide2;net0", "--output-format", "json",
        ])

    def test_a_windows_11_vm_on_a_directory_storage(self):
        context = routes._context()
        spec = routes.validate({
            "vmid": 121, "name": "win11", "ostype": "win11", "iso": "nas:iso/Win11_24H2.iso",
            "virtio_iso": "local:iso/virtio-win.iso", "cores": 4,
            "disk": {"storage": "local", "size_gib": 64, "bus": "sata", "discard": False},
            "network": {"bridge": "trunk", "vlan_tag": 30, "model": "e1000e", "firewall": False},
        }, context)
        self.assertEqual((spec["bios"], spec["tpm"], spec["memory_mib"]), ("ovmf", True, 4096))
        command = routes.arguments(spec, context)
        options = dict(zip(command[3::2], command[4::2]))
        self.assertEqual(options["--sata0"], "local:64,format=qcow2,ssd=1")
        self.assertEqual(options["--efidisk0"], "local:1,efitype=4m,pre-enrolled-keys=1,format=raw")
        self.assertEqual(options["--tpmstate0"], "local:1,version=v2.0,format=raw")
        self.assertEqual(options["--ide2"], "nas:iso/Win11_24H2.iso,media=cdrom")
        self.assertEqual(options["--ide0"], "local:iso/virtio-win.iso,media=cdrom")
        self.assertEqual(options["--net0"], "e1000e,bridge=trunk,tag=30")
        self.assertEqual(options["--boot"], "order=sata0;ide2;net0")
        self.assertEqual(options["--tablet"], "1")

    def test_a_vm_without_iso_or_network_boots_its_disk(self):
        context = routes._context()
        spec = routes.validate({**self.spec, "iso": "", "network": None, "bios": "ovmf",
                                "disk": {"storage": "local-lvm", "bus": "virtio"}}, context)
        command = routes.arguments(spec, context)
        options = dict(zip(command[3::2], command[4::2]))
        self.assertEqual(options["--virtio0"], "local-lvm:32,iothread=1,discard=on")
        self.assertEqual(options["--efidisk0"], "local-lvm:1,efitype=4m,pre-enrolled-keys=0")
        self.assertEqual(options["--boot"], "order=virtio0")
        self.assertNotIn("--ide2", options)
        self.assertNotIn("--net0", options)

    # ── creating ──

    def test_create_needs_confirmation(self):
        for body in ({"spec": self.spec}, {"spec": self.spec, "confirmed": "yes"}, {}):
            self.assertEqual(self.request("create", body).status_code, 422)
        self.assertEqual(self.created(), [])

    def test_create_refuses_an_id_in_use_or_a_bad_spec(self):
        response = self.create(vmid=101)
        self.assertEqual((response.status_code, response.json), (409, {"error": "vmid_in_use", "field": "vmid"}))
        response = self.create(name="-x")
        self.assertEqual((response.status_code, response.json["field"]), (422, "name"))
        self.assertEqual(self.created(), [])

    def test_create_then_start(self):
        response = self.create(start=True)
        self.assertEqual(response.status_code, 202, response.json)
        status = self.request("status/" + response.json["id"]).json
        self.assertEqual((status["status"], status["steps"], status["phase"]),
                         ("succeeded", ["create", "start"], "start"))
        self.assertEqual(len(self.created()), 1)
        self.assertIn(["pvesh", "create", f"/nodes/{NODE}/qemu/120/status/start", "--output-format", "json"],
                      self.calls)
        # The ID is taken now.
        self.assertEqual(self.create().status_code, 409)

    def test_a_start_that_fails_leaves_the_vm_created(self):
        self.exit["start"] = "kvm: failed to start"
        response = self.create(start=True)
        status = self.request("status/" + response.json["id"]).json
        self.assertEqual((status["status"], status["reason"]), ("partial", "start_failed"))
        self.assertEqual(status["log"]["start"], ["starting", "kvm: failed to start"])

    def test_a_create_that_proxmox_refuses_reports_why(self):
        self.refuse_create = "400 Parameter verification failed.\nstorage 'local-lvm' is full\n"
        response = self.create()
        status = self.request("status/" + response.json["id"]).json
        self.assertEqual((status["status"], status["reason"]), ("failed", "create_failed"))
        self.assertEqual(status["log"]["create"], ["storage 'local-lvm' is full"])

    def test_a_task_with_warnings_succeeds_and_says_so(self):
        self.exit["create"] = "WARNINGS: 1"
        status = self.request("status/" + self.create().json["id"]).json
        self.assertEqual((status["status"], status["warned"]), ("succeeded", ["create"]))

    def test_an_operation_belongs_to_whoever_started_it(self):
        response = self.create()
        self.assertEqual(self.request("status/" + response.json["id"], token="other-fixture").status_code, 404)
        self.assertEqual(self.request("status/unknown").status_code, 404)


if __name__ == "__main__":
    unittest.main()
