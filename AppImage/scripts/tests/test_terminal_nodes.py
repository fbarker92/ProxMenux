"""Terminals opened on another node of the cluster."""

import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from flask import Flask

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import console_snapshot  # noqa: E402
import flask_sock  # noqa: E402
import flask_terminal_routes as routes  # noqa: E402
import jwt_middleware  # noqa: E402
import monitor_links  # noqa: E402


def _plain_routes():
    """A copy of the module whose WebSocket handlers are plain functions:
    `Sock.route` keeps nothing callable when no app is bound."""
    spec = importlib.util.spec_from_file_location("terminal_routes_plain",
                                                  SCRIPTS / "flask_terminal_routes.py")
    module = importlib.util.module_from_spec(spec)
    with patch.object(flask_sock.Sock, "route", lambda self, path, **kw: (lambda f: f)):
        spec.loader.exec_module(module)
    return module


plain = _plain_routes()

AUTH = {"Authorization": "Bearer fixture"}
STATUS = [
    {"type": "cluster", "id": "cluster", "name": "lab", "nodes": 3, "quorate": 1, "version": 7},
    {"type": "node", "name": "pve1", "nodeid": 1, "ip": "10.0.0.1", "online": 1, "local": 1},
    {"type": "node", "name": "pve2", "nodeid": 2, "ip": "10.0.0.2", "online": 1, "local": 0},
    {"type": "node", "name": "pve3", "nodeid": 3, "ip": "10.0.0.3", "online": 0, "local": 0},
]
PBS = [{"key": "pbs:10.0.0.9", "name": "store1", "host": "10.0.0.9"},
       {"key": "manual:ab12", "name": "store2", "host": "pbs2.lan"}]
PBS_SSH = ["/usr/bin/ssh", "-e", "none", "-t", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", "ConnectTimeout=10"]
SSH = ["/usr/bin/ssh", "-e", "none", "-t", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
       "-o", "HostKeyAlias=pve2"]


class FakeWs:
    def __init__(self):
        self.sent = []
        self.closed = False

    def send(self, data):
        self.sent.append(data)

    def receive(self, timeout=None):
        return None

    def close(self):
        self.closed = True


class TerminalNodes(unittest.TestCase):
    def setUp(self):
        self.status = [dict(row) for row in STATUS]
        self.profile = "admin"
        self.pbs = [dict(row) for row in PBS]
        self.ssh_answers = {"10.0.0.9": (0, ""), "pbs2.lan": (255, "root@pbs2.lan: Permission denied (publickey).")}
        self.ssh_runs = []
        routes._ssh_states.clear()
        self.enterContext(patch.object(monitor_links, "pbs_hosts", side_effect=lambda: self.pbs))
        self.enterContext(patch.object(routes.subprocess, "run", side_effect=self.fake_run))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(console_snapshot, "mirror_cluster_status",
                                       side_effect=lambda: self.status))
        real_isfile = routes.os.path.isfile
        self.enterContext(patch.object(
            routes.os.path, "isfile",
            side_effect=lambda p: real_isfile(str(self.root) + p) if p.startswith("/etc/pve/") else real_isfile(p)))
        self.enterContext(patch.object(jwt_middleware, "load_auth_config", return_value={}))
        self.enterContext(patch.object(jwt_middleware, "access_mode", return_value="password"))
        self.enterContext(patch.object(jwt_middleware, "verify_token_full",
                                       return_value={"username": "admin", "token_version": 0}))
        self.enterContext(patch.object(jwt_middleware, "profile_for", side_effect=lambda *_: self.profile))
        self.app = Flask(__name__)
        self.app.testing = True
        self.app.register_blueprint(routes.terminal_bp)
        self.client = self.app.test_client()

    def fake_run(self, command, **kwargs):
        self.ssh_runs.append(command)
        code, err = self.ssh_answers.get(command[-2].split("@", 1)[1], (255, "Connection timed out"))
        return MagicMock(returncode=code, stderr=err, stdout="")

    # ── shell_command ──
    def test_no_node_or_the_local_node_opens_a_local_shell(self):
        self.assertEqual(routes.shell_command(""), ["/bin/bash", "-li"])
        self.assertEqual(routes.shell_command("pve1"), ["/bin/bash", "-li"])

    def test_another_member_is_reached_over_ssh_at_its_cluster_address(self):
        self.assertEqual(routes.shell_command("pve2"), SSH + ["root@10.0.0.2"])

    def test_the_node_known_hosts_file_is_used_when_there_is_one(self):
        (self.root / "etc/pve/nodes/pve2").mkdir(parents=True)
        (self.root / "etc/pve/nodes/pve2/ssh_known_hosts").write_text("")
        self.assertEqual(routes.shell_command("pve2"), SSH + [
            "-o", "UserKnownHostsFile=/etc/pve/nodes/pve2/ssh_known_hosts",
            "-o", "GlobalKnownHostsFile=none", "root@10.0.0.2"])

    def test_offline_unknown_and_malformed_nodes_are_refused(self):
        for node, message in [("pve3", "offline"), ("pve9", "not a member"),
                              ("-oProxyCommand=x", "Invalid"), ("a b", "Invalid"),
                              ("../pve2", "Invalid")]:
            with self.subTest(node=node), self.assertRaisesRegex(routes.NodeShellError, message):
                routes.shell_command(node)

    def test_an_address_that_is_not_an_ip_is_refused(self):
        self.status[2]["ip"] = "evil.example -oProxyCommand=x"
        with self.assertRaisesRegex(routes.NodeShellError, "no address"):
            routes.shell_command("pve2")

    def test_an_unreadable_membership_refuses_remote_nodes_only(self):
        self.status = None  # normalize_cluster_status raises on it
        self.assertEqual(routes.shell_command(""), ["/bin/bash", "-li"])
        with self.assertRaisesRegex(routes.NodeShellError, "cannot be read"):
            routes.shell_command("pve2")

    # ── /api/terminal/nodes ──
    def test_the_route_lists_every_member(self):
        res = self.client.get("/api/terminal/nodes", headers=AUTH)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json(), {"local": "pve1", "nodes": [
            {"name": "pve1", "online": True, "local": True},
            {"name": "pve2", "online": True, "local": False},
            {"name": "pve3", "online": False, "local": False}],
            "pbs": [{"key": "pbs:10.0.0.9", "name": "store1", "host": "10.0.0.9", "ssh": "ready"},
                    {"key": "manual:ab12", "name": "store2", "host": "pbs2.lan", "ssh": "setup"}]})

    def test_a_single_host_offers_no_choice(self):
        self.status = [{"type": "node", "name": "pve1", "nodeid": 0, "local": 1, "online": 1}]
        self.pbs = []
        self.assertEqual(self.client.get("/api/terminal/nodes", headers=AUTH).get_json(),
                         {"local": "pve1", "nodes": [], "pbs": []})

    def test_the_route_needs_the_terminal_permission(self):
        self.profile = "operator_no_terminal"
        self.assertEqual(self.client.get("/api/terminal/nodes", headers=AUTH).status_code, 403)
        self.profile = "operator"
        self.assertEqual(self.client.get("/api/terminal/nodes", headers=AUTH).status_code, 200)

    # ── linked PBS servers ──
    def test_a_linked_pbs_is_reached_over_ssh_at_its_linked_address(self):
        self.assertEqual(routes.shell_command("", "pbs:10.0.0.9"), PBS_SSH + ["root@10.0.0.9"])
        self.assertEqual(routes.shell_command("", "manual:ab12"), PBS_SSH + ["root@pbs2.lan"])

    def test_unlinked_malformed_or_mixed_targets_are_refused(self):
        for node, link, message in [("", "pbs:10.0.0.66", "not linked"), ("", "pbs:a b", "Invalid"),
                                    ("", "http://x", "Invalid"), ("pve2", "pbs:10.0.0.9", "either")]:
            with self.subTest(link=link), self.assertRaisesRegex(routes.NodeShellError, message):
                routes.shell_command(node, link)

    def test_a_link_with_a_bad_host_is_never_offered_or_reached(self):
        self.pbs = [{"key": "manual:zz", "name": "evil", "host": "-oProxyCommand=x"}]
        self.assertEqual(self.client.get("/api/terminal/nodes", headers=AUTH).get_json()["pbs"], [])
        with self.assertRaisesRegex(routes.NodeShellError, "not linked"):
            routes.shell_command("", "manual:zz")

    def test_ssh_states_and_their_cache(self):
        self.ssh_answers["10.0.0.9"] = (255, "Host key verification failed.")
        self.ssh_answers["pbs2.lan"] = (255, "ssh: connect to host pbs2.lan port 22: No route to host")
        self.assertEqual(routes.ssh_state("10.0.0.9"), "setup")
        self.assertEqual(routes.ssh_state("pbs2.lan"), "unreachable")
        self.assertEqual(self.ssh_runs[0], ["/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                                            "-o", "ConnectTimeout=3", "root@10.0.0.9", "true"])
        self.ssh_answers["10.0.0.9"] = (0, "")
        self.assertEqual(routes.ssh_state("10.0.0.9"), "setup")  # cached
        self.assertEqual(routes.ssh_state("10.0.0.9", fresh=True), "ready")
        runs = len(self.ssh_runs)
        self.assertEqual(routes.ssh_state("10.0.0.9", fresh=True), "ready")  # a working login stays cached
        self.assertEqual(len(self.ssh_runs), runs)

    def test_fresh_listing_checks_again(self):
        self.client.get("/api/terminal/nodes", headers=AUTH)
        self.ssh_answers["pbs2.lan"] = (0, "")
        self.assertEqual(self.client.get("/api/terminal/nodes", headers=AUTH).get_json()["pbs"][1]["ssh"], "setup")
        self.assertEqual(self.client.get("/api/terminal/nodes?fresh=1", headers=AUTH).get_json()["pbs"][1]["ssh"], "ready")

    # ── /ws/terminal ──
    def open_terminal(self, query):
        ws = FakeWs()
        with patch.object(plain, "_ws_auth_check", return_value=True), \
             patch.object(plain.subprocess, "Popen", return_value=MagicMock()) as popen, \
             patch.object(plain.threading, "Thread"), \
             self.app.test_request_context("/ws/terminal" + query):
            plain.terminal_websocket(ws)
        return ws, popen

    def test_the_websocket_spawns_ssh_for_another_node(self):
        _ws, popen = self.open_terminal("?node=pve2")
        self.assertEqual(popen.call_args.args[0], SSH + ["root@10.0.0.2"])

    def test_the_websocket_spawns_ssh_for_a_linked_pbs(self):
        _ws, popen = self.open_terminal("?link=pbs:10.0.0.9")
        self.assertEqual(popen.call_args.args[0], PBS_SSH + ["root@10.0.0.9"])

    def test_the_websocket_keeps_the_local_shell_by_default(self):
        _ws, popen = self.open_terminal("")
        self.assertEqual(popen.call_args.args[0], ["/bin/bash", "-li"])

    def test_the_websocket_refuses_an_offline_node_without_spawning(self):
        ws, popen = self.open_terminal("?node=pve3")
        popen.assert_not_called()
        self.assertTrue(ws.closed)
        self.assertIn("pve3 is offline.", ws.sent[0])


class PbsHosts(unittest.TestCase):
    """monitor_links.pbs_hosts: the PBS servers a terminal may reach."""

    def test_discovered_and_manual_servers_except_local_hidden_and_pve(self):
        data = {"manual": [{"id": "m1", "name": "offsite", "url": "https://pbs.example:8008", "product": "pbs"},
                           {"id": "m2", "name": "other-pve", "url": "https://10.1.0.5:8008", "product": "pve"},
                           {"id": "m3", "name": "hidden", "url": "https://10.1.0.6:8008", "product": "pbs"}],
                "overrides": {"manual:m3": {"hidden": True}}}
        servers = [{"key": "pbs:local", "name": "here", "local": True},
                   {"key": "pbs:10.0.0.9", "name": "store1", "host": "10.0.0.9", "native_url": "https://10.0.0.9:8007"}]
        with patch.object(monitor_links, "_load", return_value=data), \
             patch.object(monitor_links, "_pbs_servers", return_value=servers), \
             patch.object(monitor_links, "_is_this_host", return_value=False), \
             patch.object(monitor_links.pbs_manager, "get_platform", return_value={"product": "pve"}):
            self.assertEqual(monitor_links.pbs_hosts(), [
                {"key": "pbs:10.0.0.9", "name": "store1", "host": "10.0.0.9"},
                {"key": "manual:m1", "name": "offsite", "host": "pbs.example"}])


if __name__ == "__main__":
    unittest.main()
