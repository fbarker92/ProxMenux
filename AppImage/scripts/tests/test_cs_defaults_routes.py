"""The Community Scripts defaults the Menux tab edits, against a fake host."""

import base64
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import flask_cs_defaults_routes as routes  # noqa: E402
import jwt_middleware  # noqa: E402

AUTH = {"Authorization": "Bearer fixture"}
PVESM = {
    "vztmpl": "Name Type Status Total Used Available %\n"
              "local dir active 100 10 90 10.00%\n"
              "ceph-ssd cephfs active 1000 100 900 10.00%\n",
    "rootdir": "Name Type Status Total Used Available %\n"
               "local-lvm lvmthin active 100 10 90 10.00%\n"
               "ceph-nvme rbd active 1000 100 900 10.00%\n",
}


def ed25519_key(comment="me@laptop"):
    blob = b"\x00\x00\x00\x0bssh-ed25519" + b"\x00\x00\x00\x20" + b"k" * 32
    return f"ssh-ed25519 {base64.b64encode(blob).decode()} {comment}"


# As Community Scripts writes it the first time, abridged.
UPSTREAM = """# Community-Scripts defaults (var_* only). Lines starting with # are comments.
var_unprivileged=1
var_cpu=1
var_ram=1024
var_brg=vmbr0
var_ssh=no
# var_ssh_authorized_key=
var_nesting=1          # Allow nesting (required for Docker/LXC in CT)
var_github_token=ghp_kept
var_tags=community-script
# var_pw=
var_template_storage=local
var_container_storage=local-lvm
"""


class Parsing(unittest.TestCase):
    def test_reads_as_community_scripts_does(self):
        values = routes.parse(UPSTREAM + "var_cpu=4\nvar_pw='se#cret x'\nvar_ns=\"1.1.1.1\"\nnot_var=1\n")
        self.assertEqual(values["var_nesting"], "1")
        self.assertEqual(values["var_cpu"], "4")  # the last line wins
        self.assertEqual(values["var_pw"], "se#cret x")
        self.assertEqual(values["var_ns"], "1.1.1.1")
        self.assertNotIn("var_ssh_authorized_key", values)
        self.assertNotIn("not_var", values)

    def test_rewrites_only_the_keys_given(self):
        text = routes.render(UPSTREAM + "var_cpu=4\n", {
            "var_cpu": "2", "var_template_storage": "ceph-ssd", "var_ssh": None,
            "var_ssh_authorized_key": ed25519_key(), "var_pw": "pa ss#word"})
        lines = text.splitlines()
        self.assertEqual(lines.count("var_cpu=2"), 1)
        self.assertNotIn("var_cpu=4", lines)
        self.assertLess(lines.index("var_cpu=2"), lines.index("var_ram=1024"))  # kept in place
        self.assertIn("var_template_storage=ceph-ssd", lines)
        self.assertFalse(any(line.startswith("var_ssh=") for line in lines))
        # Comments, and settings the Monitor does not edit, stay as they were.
        self.assertIn("var_nesting=1          # Allow nesting (required for Docker/LXC in CT)", lines)
        self.assertIn("var_github_token=ghp_kept", lines)
        self.assertIn("# var_pw=", lines)
        self.assertIn(routes.HEADER, lines)
        # What is written is read back the same.
        values = routes.parse(text)
        self.assertEqual(values["var_pw"], "pa ss#word")
        self.assertEqual(values["var_ssh_authorized_key"], ed25519_key())

    def test_the_header_is_added_once(self):
        text = routes.render(UPSTREAM, {"var_ns": "1.1.1.1"})
        text = routes.render(text, {"var_mtu": "9000"})
        self.assertEqual(text.count(routes.HEADER), 1)
        self.assertTrue(text.endswith("var_ns=1.1.1.1\nvar_mtu=9000\n"))


class Routes(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        net = self.root / "net"
        for name, bridge in (("vmbr0", True), ("vnet10", True), ("eno1", False)):
            (net / name).mkdir(parents=True)
            if bridge:
                (net / name / "bridge").mkdir()
        zone_tab = self.root / "zone.tab"
        zone_tab.write_text("# comment\nGB\t+513030-0000731\tEurope/London\n")
        cs_dir = self.root / "community-scripts"
        self.file = cs_dir / "default.vars"
        self.pbs = False
        self.enterContext(patch.object(routes, "CS_DIR", str(cs_dir)))
        self.enterContext(patch.object(routes, "DEFAULTS_FILE", str(self.file)))
        self.enterContext(patch.object(routes, "SYS_NET", str(net)))
        self.enterContext(patch.object(routes, "ZONE_TAB", str(zone_tab)))
        self.enterContext(patch.object(routes, "_run", side_effect=lambda command: PVESM[command[-1]]))
        self.enterContext(patch.object(routes, "is_pbs_host", side_effect=lambda: self.pbs))
        self.enterContext(patch.object(jwt_middleware, "load_auth_config", return_value={}))
        self.enterContext(patch.object(jwt_middleware, "access_mode", return_value="password"))
        self.enterContext(patch.object(jwt_middleware, "verify_token_full",
                                       return_value={"username": "admin", "token_version": 0}))
        self.profile = "admin"
        self.enterContext(patch.object(jwt_middleware, "profile_for", side_effect=lambda *_: self.profile))
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(routes.cs_defaults_bp)
        self.client = app.test_client()

    def get(self):
        response = self.client.get("/api/catalog/cs-defaults", headers=AUTH)
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()

    def put(self, state, password=..., **values):
        body = {"revision": state["revision"], "values": {**state["values"], **values}}
        if password is not ...:
            body["password"] = password
        return self.client.put("/api/catalog/cs-defaults", headers=AUTH, json=body)

    def test_lists_what_the_host_offers(self):
        state = self.get()
        self.assertFalse(state["exists"])
        self.assertEqual([s["name"] for s in state["template_storages"]], ["local", "ceph-ssd"])
        self.assertEqual([s["name"] for s in state["container_storages"]], ["local-lvm", "ceph-nvme"])
        self.assertEqual(state["container_storages"][1]["available"], 900 * 1024)
        self.assertEqual(state["bridges"], ["vmbr0", "vnet10"])
        self.assertIn("Europe/London", state["timezones"])
        self.assertEqual(set(state["values"]), set(routes.FIELDS))

    def test_creates_the_file_and_keeps_the_password_to_root(self):
        response = self.put(self.get(), password="hunter22", var_template_storage="ceph-ssd",
                            var_container_storage="ceph-nvme", var_ssh="yes",
                            var_ssh_authorized_key=ed25519_key(), var_brg="vnet10", var_timezone="Europe/London")
        self.assertEqual(response.status_code, 200, response.get_json())
        state = response.get_json()
        self.assertTrue(state["password_set"])
        self.assertNotIn("hunter22", str(state))
        values = routes.parse(self.file.read_text())
        self.assertEqual(values["var_template_storage"], "ceph-ssd")
        self.assertEqual(values["var_container_storage"], "ceph-nvme")
        self.assertEqual(values["var_pw"], "hunter22")
        self.assertEqual(stat.S_IMODE(os.stat(self.file).st_mode), 0o600)

        # Saving again without a password keeps it; an empty one takes it out.
        response = self.put(state, var_cpu="2")
        self.assertEqual(routes.parse(self.file.read_text())["var_pw"], "hunter22")
        response = self.put(response.get_json(), password="")
        self.assertNotIn("var_pw", routes.parse(self.file.read_text()))
        self.assertFalse(response.get_json()["password_set"])

    def test_keeps_the_rest_of_an_existing_file(self):
        self.file.parent.mkdir()
        self.file.write_text(UPSTREAM)
        os.chmod(self.file, 0o644)
        state = self.get()
        self.assertEqual(state["values"]["var_container_storage"], "local-lvm")
        self.assertEqual(state["other_keys"], ["var_github_token"])
        response = self.put(state, var_container_storage="ceph-nvme")
        self.assertEqual(response.status_code, 200)
        text = self.file.read_text()
        self.assertIn("var_github_token=ghp_kept", text)
        self.assertIn("var_container_storage=ceph-nvme", text)
        # A token is a secret too.
        self.assertEqual(stat.S_IMODE(os.stat(self.file).st_mode), 0o600)

    def test_refuses_what_community_scripts_would_ignore(self):
        state = self.get()
        for field, value, error in (
            ("var_template_storage", "local-lvm", "storage_unavailable"),  # holds no templates
            ("var_container_storage", "nowhere", "storage_unavailable"),
            ("var_brg", "eno9", "bridge_unavailable"),
            ("var_ssh_authorized_key", "ssh-ed25519 notakey", "invalid_value"),
            ("var_ssh_authorized_key", ed25519_key() + "\n" + ed25519_key(), "invalid_value"),
            ("var_ram", "128", "invalid_value"),
            ("var_vlan", "4095", "invalid_value"),
            ("var_ssh", "true", "invalid_value"),
            ("var_ns", "1.1.1.1 8.8.8.8", "invalid_value"),
            ("var_tags", "a b", "invalid_value"),
            ("var_timezone", "Mars/Olympus", "invalid_value"),
            ("var_ipv6_method", "static", "invalid_value"),
        ):
            with self.subTest(field=field, value=value):
                response = self.put(state, **{field: value})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json(), {"error": error, "field": field})
        for password, error in (("1234", "password_length"), ("-secret", "password_characters"),
                                ("secret ", "password_characters"), ("sec\nret", "password_characters")):
            with self.subTest(password=password):
                response = self.put(state, password=password)
                self.assertEqual(response.get_json(), {"error": error, "field": "var_pw"})
        response = self.client.put("/api/catalog/cs-defaults", headers=AUTH,
                                   json={"revision": state["revision"], "values": {"var_install": "x"}})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.file.exists())

    def test_does_not_overwrite_a_change_made_meanwhile(self):
        state = self.get()
        self.file.parent.mkdir()
        self.file.write_text("var_cpu=8\n")
        response = self.put(state, var_cpu="2")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.file.read_text(), "var_cpu=8\n")

    def test_only_administrators(self):
        self.profile = "operator"
        self.assertEqual(self.client.get("/api/catalog/cs-defaults", headers=AUTH).status_code, 403)
        self.assertEqual(self.client.put("/api/catalog/cs-defaults", headers=AUTH, json={}).status_code, 403)

    def test_not_on_a_backup_server(self):
        self.pbs = True
        self.assertEqual(self.client.get("/api/catalog/cs-defaults", headers=AUTH).status_code, 404)


if __name__ == "__main__":
    unittest.main()
