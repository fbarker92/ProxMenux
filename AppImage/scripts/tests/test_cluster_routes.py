"""The Cluster tab's routes, against a fake three-node cluster."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import console_snapshot  # noqa: E402
import flask_cluster_routes as routes  # noqa: E402
import jwt_middleware  # noqa: E402

AUTH = {"Authorization": "Bearer fixture"}
UPID_MIGRATE = "UPID:pve1:0000A1B2:0001C3D4:6750F00D:qmigrate:100:root@pam:"
UPID_CT = "UPID:pve2:0000A1B2:0001C3D4:6750F00D:vzmigrate:200:root@pam:"
UPID_HA = "UPID:pve1:0000A1B2:0001C3D4:6750F00D:hamigrate:101:root@pam:"

NODES = [
    {"type": "node", "node": "pve1", "status": "online", "cpu": 0.1, "maxcpu": 8,
     "mem": 4 << 30, "maxmem": 32 << 30, "disk": 1, "maxdisk": 2, "uptime": 100},
    {"type": "node", "node": "pve2", "status": "online", "cpu": 0.2, "maxcpu": 8,
     "mem": 8 << 30, "maxmem": 32 << 30, "disk": 1, "maxdisk": 2, "uptime": 200},
    {"type": "node", "node": "pve3", "status": "offline", "maxcpu": 8, "maxmem": 32 << 30},
]
GUESTS = [
    {"type": "qemu", "vmid": 100, "name": "web", "node": "pve1", "status": "running",
     "cpu": 0.5, "maxcpu": 2, "mem": 1 << 30, "maxmem": 2 << 30, "tags": "prod;web"},
    {"type": "qemu", "vmid": 101, "name": "db", "node": "pve1", "status": "running",
     "cpu": 0.1, "maxcpu": 2, "mem": 1 << 30, "maxmem": 4 << 30},
    {"type": "lxc", "vmid": 200, "name": "dns", "node": "pve2", "status": "stopped",
     "maxcpu": 1, "maxmem": 512 << 20},
    {"type": "qemu", "vmid": 9000, "name": "tmpl", "node": "pve2", "status": "stopped",
     "template": 1},
]
STATUS = [
    {"type": "cluster", "id": "cluster", "name": "lab", "nodes": 3, "quorate": 1, "version": 7},
    {"type": "node", "name": "pve1", "nodeid": 1, "ip": "10.0.0.1", "online": 1, "local": 1},
    {"type": "node", "name": "pve2", "nodeid": 2, "ip": "10.0.0.2", "online": 1, "local": 0},
    {"type": "node", "name": "pve3", "nodeid": 3, "ip": "10.0.0.3", "online": 0, "local": 0},
]
MANAGER_STATUS = {
    "manager_status": {
        "master_node": "pve2",
        "node_status": {"pve1": "online", "pve2": "online", "pve3": "unknown"},
        "node_request": {"pve1": {}, "pve2": {"maintenance": 1}, "pve3": {}},
        "service_status": {"vm:101": {"node": "pve1", "state": "started", "running": 1}},
    },
    "lrm_status": {"pve1": {"mode": "active", "state": "active"},
                   "pve2": {"mode": "maintenance", "state": "maintenance"}},
}
HA_RESOURCES = [{"sid": "vm:101", "state": "started", "type": "vm"}]


class ClusterRoutes(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ha_dir = self.root / "ha"
        self.ha_dir.mkdir()
        (self.ha_dir / "manager_status").write_text("{}")
        self.status = [dict(row) for row in STATUS]
        self.guests = [dict(row) for row in GUESTS]
        self.commands = []
        self.answers = {}
        self.pbs = False
        self.profile = "admin"
        self.enterContext(patch.object(routes, "HA_DIR", str(self.ha_dir)))
        self.enterContext(patch.object(routes, "_run", side_effect=self.fake_run))
        self.enterContext(patch.object(routes, "is_pbs_host", side_effect=lambda: self.pbs))
        self.enterContext(patch.object(console_snapshot, "mirror_resources",
                                       side_effect=lambda: NODES + self.guests))
        self.enterContext(patch.object(console_snapshot, "mirror_cluster_status",
                                       side_effect=lambda: self.status))
        self.enterContext(patch.object(jwt_middleware, "load_auth_config", return_value={}))
        self.enterContext(patch.object(jwt_middleware, "access_mode", return_value="password"))
        self.enterContext(patch.object(jwt_middleware, "verify_token_full",
                                       return_value={"username": "admin", "token_version": 0}))
        self.enterContext(patch.object(jwt_middleware, "profile_for", side_effect=lambda *_: self.profile))
        routes._forget_ha()
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(routes.cluster_bp)
        self.client = app.test_client()

    def fake_run(self, command, timeout=15):
        self.commands.append(command)
        key = " ".join(command[:3])
        if key in self.answers:
            return self.answers[key]
        if command[:2] == ["pvesh", "get"]:
            path = command[2]
            if path == "/cluster/ha/status/manager_status":
                return 0, json.dumps(MANAGER_STATUS), ""
            if path == "/cluster/ha/resources":
                return 0, json.dumps(HA_RESOURCES), ""
            if path == "/nodes/pve1/qemu/100/migrate":
                return 0, json.dumps({
                    "running": 1, "allowed_nodes": ["pve2"],
                    "not_allowed_nodes": {"pve4": {"unavailable_storages": ["local-zfs"]}},
                    "local_disks": [{"volid": "local-lvm:vm-100-disk-0", "size": 1 << 30}],
                    "local_resources": []}), ""
            if "/tasks/" in path and path.endswith("/status"):
                return 0, json.dumps({"status": "stopped", "exitstatus": "migration aborted"}), ""
            if path.endswith("/log"):
                return 0, json.dumps([{"n": 1, "t": "start"}, {"n": 2, "t": "ERROR: no space"}]), ""
            return 1, "", "Method not implemented"
        if command[:2] == ["pvesh", "create"] and command[2].endswith("/migrate"):
            _, _, node, kind, vmid, _ = command[2].split("/")
            task = "vzmigrate" if kind == "lxc" else "qmigrate"
            return 0, f"UPID:{node}:0000A1B2:0001C3D4:6750F00D:{task}:{vmid}:root@pam:\n", ""
        return 0, "", ""

    def get(self, url):
        return self.client.get(url, headers=AUTH)

    def post(self, url, body):
        return self.client.post(url, headers=AUTH, json=body)

    def creates(self):
        return [c for c in self.commands if c[:2] == ["pvesh", "create"]]

    # ── reading ──

    def test_status_says_whether_this_host_is_in_a_cluster(self):
        body = self.get("/api/cluster/status").get_json()
        self.assertEqual(body, {"is_cluster": True, "name": "lab", "quorate": True,
                                "nodes_total": 3, "nodes_online": 2, "local_node": "pve1"})
        self.status = [{"type": "node", "name": "solo", "nodeid": 0, "online": 1, "local": 1}]
        self.assertFalse(self.get("/api/cluster/status").get_json()["is_cluster"])
        self.pbs = True
        self.assertEqual(self.get("/api/cluster/status").get_json(), {"is_cluster": False})

    def test_overview_shows_every_node_and_guest(self):
        response = self.get("/api/cluster/overview")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual([n["name"] for n in body["nodes"]], ["pve1", "pve2", "pve3"])
        pve1, pve2, pve3 = body["nodes"]
        self.assertTrue(pve1["local"])
        self.assertFalse(pve2["local"])
        self.assertEqual(pve1["ip"], "10.0.0.1")
        self.assertEqual(pve1["guests"], {"total": 2, "running": 2, "vms": 2, "cts": 0})
        # The template is listed but not counted.
        self.assertEqual(pve2["guests"], {"total": 1, "running": 0, "vms": 0, "cts": 1})
        self.assertEqual(pve3["status"], "offline")
        self.assertEqual([g["vmid"] for g in body["guests"]], [100, 101, 200, 9000])
        self.assertEqual(body["guests"][0]["tags"], ["prod", "web"])
        self.assertTrue(body["guests"][3]["template"])
        self.assertEqual(body["ha"], {"configured": True, "error": None, "master": "pve2"})

    def test_overview_carries_ha_of_nodes_and_guests(self):
        body = self.get("/api/cluster/overview").get_json()
        by_vmid = {g["vmid"]: g for g in body["guests"]}
        self.assertIsNone(by_vmid[100]["ha"])
        self.assertEqual(by_vmid[101]["ha"], {"sid": "vm:101", "requested": "started", "state": "started",
                                              "node": "pve1", "group": None})
        pve1, pve2, _pve3 = body["nodes"]
        self.assertFalse(pve1["ha"]["maintenance"])
        self.assertTrue(pve2["ha"]["maintenance"])
        self.assertTrue(pve2["ha"]["maintenance_requested"])

    def test_ha_is_cached_and_never_asked_without_configuration(self):
        self.get("/api/cluster/overview")
        self.get("/api/cluster/overview")
        ha_reads = [c for c in self.commands if c[2].startswith("/cluster/ha/")]
        self.assertEqual(len(ha_reads), 2)  # manager status and resources, once
        (self.ha_dir / "manager_status").unlink()
        routes._forget_ha()
        self.commands.clear()
        body = self.get("/api/cluster/overview").get_json()
        self.assertEqual(self.commands, [])
        self.assertFalse(body["ha"]["configured"])

    def test_pvesh_is_the_fallback_of_the_status_files(self):
        self.answers["pvesh get /cluster/resources"] = (0, json.dumps(NODES + GUESTS), "")
        self.answers["pvesh get /cluster/status"] = (0, json.dumps(STATUS), "")
        with patch.object(console_snapshot, "mirror_resources", side_effect=OSError), \
             patch.object(console_snapshot, "mirror_cluster_status", side_effect=OSError):
            body = self.get("/api/cluster/overview").get_json()
        self.assertEqual(len(body["guests"]), 4)
        self.assertEqual(body["cluster"]["name"], "lab")

    def test_a_backup_server_has_no_cluster(self):
        self.pbs = True
        self.assertEqual(self.get("/api/cluster/overview").status_code, 404)
        self.assertEqual(self.post("/api/cluster/guests/100/migrate", {"target": "pve2"}).status_code, 404)

    # ── migration ──

    def test_precheck_combines_proxmox_and_the_online_members(self):
        body = self.get("/api/cluster/guests/100/migrate").get_json()
        self.assertEqual(body["source"], "proxmox")
        self.assertTrue(body["live"])
        self.assertFalse(body["restart"])
        # pve3 is offline; pve4 is refused but not a member.
        self.assertEqual(body["targets"], [{"node": "pve2", "allowed": True, "reasons": []}])
        self.assertEqual(body["local_disks"][0]["volid"], "local-lvm:vm-100-disk-0")

    def test_precheck_of_a_container_without_preconditions_lists_the_members(self):
        self.guests[2]["status"] = "running"
        body = self.get("/api/cluster/guests/200/migrate").get_json()
        self.assertEqual(body["source"], "members")
        self.assertTrue(body["restart"])
        self.assertEqual(body["targets"], [{"node": "pve1", "allowed": True, "reasons": []}])

    def test_precheck_reads_the_hyphenated_answer_of_containers(self):
        self.answers["pvesh get /nodes/pve2/lxc/200/migrate"] = (0, json.dumps({
            "running": 0, "allowed-nodes": [],
            "not-allowed-nodes": {"pve1": {"unavailable-storages": ["tank"]}}}), "")
        body = self.get("/api/cluster/guests/200/migrate").get_json()
        self.assertEqual(body["targets"], [{"node": "pve1", "allowed": False,
                                            "reasons": [{"kind": "unavailable-storages", "items": ["tank"]}]}])

    def test_a_running_vm_migrates_live(self):
        response = self.post("/api/cluster/guests/100/migrate", {"target": "pve2", "with_local_disks": True})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()["task"], UPID_MIGRATE)
        self.assertFalse(response.get_json()["ha"])
        self.assertEqual(self.commands[-1], ["pvesh", "create", "/nodes/pve1/qemu/100/migrate",
                                             "--target", "pve2", "--online", "1", "--with-local-disks", "1"])

    def test_a_running_container_restarts_and_a_stopped_one_does_not(self):
        self.post("/api/cluster/guests/200/migrate", {"target": "pve1"})
        self.assertEqual(self.commands[-1], ["pvesh", "create", "/nodes/pve2/lxc/200/migrate", "--target", "pve1"])
        self.guests[2]["status"] = "running"
        self.post("/api/cluster/guests/200/migrate", {"target": "pve1"})
        self.assertEqual(self.commands[-1][-2:], ["--restart", "1"])

    def test_migration_targets_only_another_online_member(self):
        for target in ("pve1", "pve3", "ghost", "pve2;reboot", "", None):
            with self.subTest(target=target):
                response = self.post("/api/cluster/guests/100/migrate", {"target": target})
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.creates(), [])
        self.assertEqual(self.post("/api/cluster/guests/9000/migrate", {"target": "pve1"}).status_code, 400)
        self.assertEqual(self.post("/api/cluster/guests/555/migrate", {"target": "pve2"}).status_code, 404)

    def test_nothing_migrates_without_quorum(self):
        self.status[0]["quorate"] = 0
        self.assertEqual(self.post("/api/cluster/guests/100/migrate", {"target": "pve2"}).status_code, 409)
        self.assertEqual(self.creates(), [])

    def test_a_refusal_carries_the_message_of_proxmox(self):
        self.answers["pvesh create /nodes/pve1/qemu/100/migrate"] = (
            255, "", "can't migrate local disk 'local:100/vm-100-disk-0.qcow2'\n")
        response = self.post("/api/cluster/guests/100/migrate", {"target": "pve2"})
        self.assertEqual(response.status_code, 502)
        self.assertIn("can't migrate local disk", response.get_json()["error"])

    def test_an_unconfirmed_task_is_not_accepted(self):
        self.answers["pvesh create /nodes/pve1/qemu/100/migrate"] = (0, "OK\n", "")
        self.assertEqual(self.post("/api/cluster/guests/100/migrate", {"target": "pve2"}).status_code, 502)
        self.answers["pvesh create /nodes/pve1/qemu/100/migrate"] = (
            0, UPID_MIGRATE.replace(":100:", ":101:") + "\n", "")
        self.assertEqual(self.post("/api/cluster/guests/100/migrate", {"target": "pve2"}).status_code, 502)

    def test_a_local_container_busy_with_a_job_is_not_moved(self):
        self.guests[2]["node"] = "pve1"
        fake = type(sys)("lxc_check_job")

        def busy(vmid):
            raise BlockingIOError()
        fake.acquire = busy
        with patch.dict(sys.modules, {"lxc_check_job": fake}):
            response = self.post("/api/cluster/guests/200/migrate", {"target": "pve2"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.creates(), [])

    # ── tasks ──

    def test_a_failed_task_brings_the_end_of_its_log(self):
        body = self.get(f"/api/cluster/tasks/{UPID_CT}").get_json()
        self.assertEqual(body["status"], "stopped")
        self.assertFalse(body["ok"])
        self.assertEqual(body["log"], ["start", "ERROR: no space"])

    def test_a_finished_task_is_ok(self):
        self.answers[f"pvesh get /nodes/pve1/tasks/{UPID_HA}/status"] = (
            0, json.dumps({"status": "stopped", "exitstatus": "OK"}), "")
        body = self.get(f"/api/cluster/tasks/{UPID_HA}").get_json()
        self.assertEqual(body, {"status": "stopped", "exitstatus": "OK", "ok": True})

    def test_only_migration_tasks_of_members_are_read(self):
        for upid in ("UPID:pve1:0000A1B2:0001C3D4:6750F00D:vzdump:100:root@pam:",
                     UPID_MIGRATE.replace("pve1", "evil"), "not-a-task"):
            with self.subTest(upid=upid):
                self.assertEqual(self.get(f"/api/cluster/tasks/{upid}").status_code, 400)

    # ── HA ──

    def test_adding_to_ha_keeps_the_state_of_the_guest(self):
        self.post("/api/cluster/guests/100/ha", {"managed": True})
        self.assertEqual(self.commands[-1], ["pvesh", "create", "/cluster/ha/resources",
                                             "--sid", "vm:100", "--state", "started"])
        self.post("/api/cluster/guests/200/ha", {"managed": True})
        self.assertEqual(self.commands[-1][-4:], ["--sid", "ct:200", "--state", "stopped"])
        self.post("/api/cluster/guests/101/ha", {"managed": False})
        self.assertEqual(self.commands[-1], ["pvesh", "delete", "/cluster/ha/resources/vm:101"])
        self.assertEqual(self.post("/api/cluster/guests/101/ha", {"managed": "yes"}).status_code, 400)

    def test_maintenance_mode_of_a_member(self):
        response = self.post("/api/cluster/nodes/pve2/maintenance", {"enabled": True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.commands[-1], ["ha-manager", "crm-command", "node-maintenance", "enable", "pve2"])
        self.post("/api/cluster/nodes/pve2/maintenance", {"enabled": False})
        self.assertEqual(self.commands[-1][-2:], ["disable", "pve2"])
        self.assertEqual(self.post("/api/cluster/nodes/ghost/maintenance", {"enabled": True}).status_code, 404)
        self.assertEqual(self.post("/api/cluster/nodes/pve2/maintenance", {"enabled": 1}).status_code, 400)

    # ── permissions ──

    def test_what_each_profile_may_do(self):
        self.profile = "observer"
        self.assertEqual(self.get("/api/cluster/overview").status_code, 200)
        self.assertEqual(self.post("/api/cluster/guests/100/migrate", {"target": "pve2"}).status_code, 403)
        self.assertEqual(self.post("/api/cluster/guests/100/ha", {"managed": True}).status_code, 403)
        self.profile = "operator"
        self.assertEqual(self.post("/api/cluster/guests/100/migrate", {"target": "pve2"}).status_code, 200)
        self.assertEqual(self.post("/api/cluster/nodes/pve2/maintenance", {"enabled": True}).status_code, 403)
        self.profile = "custom:general:guests"
        self.assertEqual(self.get("/api/cluster/overview").status_code, 403)
        self.assertFalse(any(c[0] == "ha-manager" for c in self.commands))


if __name__ == "__main__":
    unittest.main()
