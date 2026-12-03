"""The LXC template routes against a fake node whose storages are folders."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from flask import Flask

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import flask_lxc_template_routes as routes  # noqa: E402
import jwt_middleware  # noqa: E402

NODE = "pve1"
SYSTEM = "debian-13-standard_13.1-2_amd64.tar.zst"
TURNKEY = "debian-12-turnkey-core_18.0-1_amd64.tar.gz"
OCI = "image-nginx_latest_0123456789abcdef.tar"
CUSTOM = "my-golden-image.tar.zst"
ARCHIVE = b"archive bytes"
AUTH = {"Authorization": "Bearer fixture"}


def sha512(data):
    return hashlib.sha512(data).hexdigest()


class FakeNode:
    """Answers the commands the routes run, from folders standing for storages."""

    def __init__(self, root):
        self.root = root
        self.storages = {
            "local": {"type": "dir", "avail": 10 * 1024 ** 3},
            "nfs": {"type": "nfs", "avail": 4},
        }
        for name in self.storages:
            (root / name).mkdir()
        self.catalog = [
            {"type": "lxc", "architecture": "amd64", "section": "system", "template": SYSTEM,
             "source": "http://download.proxmox.com/images", "sha512sum": sha512(ARCHIVE),
             "os": "debian", "version": "13", "headline": "Debian 13 (standard)"},
            {"type": "lxc", "architecture": "amd64", "section": "turnkeylinux", "template": TURNKEY,
             "source": "https://releases.turnkeylinux.org/pve", "sha512sum": "a" * 128, "headline": "Core"},
            # Neither another architecture nor another source is offered.
            {"type": "lxc", "architecture": "arm64", "section": "system", "template": "alpine_arm64.tar.xz",
             "source": "http://download.proxmox.com/images", "sha512sum": "b" * 128},
            {"type": "lxc", "architecture": "amd64", "section": "system", "template": "evil.tar.gz",
             "source": "http://example.invalid/images", "sha512sum": "c" * 128},
        ]
        self.calls = []
        self.launched = []

    def folder(self, storage):
        return self.root / storage

    def content(self, storage):
        return [{"volid": f"{storage}:vztmpl/{path.name}", "size": path.stat().st_size, "ctime": 1,
                 "format": "tzst"} for path in sorted(self.folder(storage).iterdir()) if not path.name.startswith(".")]

    def run(self, command, timeout=30):
        self.calls.append(command)
        if command[:2] == ["pvesh", "get"]:
            path = command[2]
            if path == "/cluster/status":
                data = [{"type": "cluster"}, {"type": "node", "name": NODE, "local": 1}]
            elif path == f"/nodes/{NODE}/storage":
                data = [{"storage": name, "type": item["type"], "active": 1, "avail": item["avail"], "total": 1}
                        for name, item in self.storages.items()]
            elif path == f"/nodes/{NODE}/aplinfo":
                data = self.catalog
            else:
                data = self.content(path.split("/")[4])
            return json.dumps(data)
        if command[:2] == ["pvesm", "path"]:
            storage, name = command[2].split(":vztmpl/")
            return f"{self.folder(storage) / name}\n"
        if command[:2] == ["pvesm", "free"]:
            storage, name = command[2].split(":vztmpl/")
            (self.folder(storage) / name).unlink()
            return ""
        if command[0].endswith("sum"):
            data = Path(command[2]).read_bytes()
            return f"{hashlib.new(command[0][:-3], data).hexdigest()}  {command[2]}\n"
        if command[0] == "systemd-run":
            self.launched.append(command)
            return ""
        if command == ["pveam", "update"]:
            return ""
        raise AssertionError(command)


class LxcTemplateRouteTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.node = FakeNode(self.root)
        (self.node.folder("local") / SYSTEM).write_bytes(ARCHIVE)
        (self.node.folder("local") / OCI).write_bytes(b"oci")
        (self.node.folder("local") / CUSTOM).write_bytes(b"custom")
        self.active = set()
        self.profile_name = "admin"
        self.pbs = False
        self.enterContext(patch.object(routes, "JOB_DIR", str(self.root / "jobs")))
        self.enterContext(patch.object(routes, "_run", side_effect=self.node.run))
        self.enterContext(patch.object(routes, "_probe", side_effect=self.probe))
        self.enterContext(patch.object(routes, "_architecture", return_value="amd64"))
        self.enterContext(patch.object(routes, "is_pbs_host", side_effect=lambda: self.pbs))
        self.enterContext(patch.object(jwt_middleware, "load_auth_config", return_value={}))
        self.enterContext(patch.object(jwt_middleware, "access_mode", return_value="password"))
        self.enterContext(patch.object(jwt_middleware, "verify_token_full",
                                       side_effect=lambda token: (token, "full_admin") if token == "fixture" else (None, None)))
        self.enterContext(patch.object(jwt_middleware, "profile_for", side_effect=lambda *_: self.profile_name))
        app = Flask(__name__)
        # The Monitor's cap on parsed bodies; an upload streams past it.
        app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
        app.testing = True
        app.register_blueprint(routes.lxc_templates_bp)
        self.client = app.test_client()

    def probe(self, command):
        return "active" if command[-1] in self.active else "inactive"

    def get(self, path=""):
        return self.client.get("/api/lxc-templates/v1/" + path, headers=AUTH)

    def post(self, path, data=None):
        return self.client.post("/api/lxc-templates/v1/" + path, json=data, headers=AUTH)

    def upload(self, data, **query):
        return self.client.post("/api/lxc-templates/v1/upload", data=data, query_string=query,
                                content_type="application/octet-stream", headers=AUTH)

    def test_only_administrators_on_proxmox_ve_reach_the_routes(self):
        self.profile_name = "observer"
        self.assertEqual(self.get().status_code, 403)
        self.assertEqual(self.post("delete", {"volume_id": f"local:vztmpl/{CUSTOM}"}).status_code, 403)
        self.profile_name, self.pbs = "admin", True
        self.assertEqual(self.get().json["error"], "pve_required")
        self.assertEqual(self.node.calls, [])

    def test_the_listing_names_where_each_archive_comes_from(self):
        data = self.get().json
        self.assertEqual((data["node"], data["architecture"], data["catalog_state"]), (NODE, "amd64", "available"))
        self.assertEqual({item["name"]: item["origin"] for item in data["templates"]},
                         {SYSTEM: "system", OCI: "oci", CUSTOM: "custom"})
        self.assertEqual({entry["name"]: (entry["origin"], entry["downloaded"]) for entry in data["catalog"]},
                         {SYSTEM: ("system", ["local"]), TURNKEY: ("turnkey", [])})
        self.assertEqual([storage["id"] for storage in data["storages"]], ["local", "nfs"])
        self.assertEqual(data["jobs"], [])

    def test_a_catalog_download_runs_the_native_task_in_its_own_unit(self):
        response = self.post("download/catalog", {"storage": "nfs", "template": TURNKEY})
        self.assertEqual(response.status_code, 202, response.json)
        job = response.json["job"]
        self.assertEqual((job["kind"], job["status"], job["volume_id"]), ("catalog", "running", f"nfs:vztmpl/{TURNKEY}"))
        launched = self.node.launched[-1]
        self.assertEqual(launched[launched.index("sh") + 1:],
                         ["pvesh", "create", f"/nodes/{NODE}/aplinfo", "--storage", "nfs", "--template", TURNKEY])
        self.assertIn("--collect", launched)
        # The same archive is not asked for twice while it downloads.
        self.assertEqual(self.post("download/catalog", {"storage": "nfs", "template": TURNKEY}).json["error"],
                         "template_busy")
        self.assertEqual(self.post("download/catalog", {"storage": "local", "template": SYSTEM}).json["error"],
                         "template_exists")
        self.assertEqual(self.post("download/catalog", {"storage": "local", "template": "evil.tar.gz"}).json["error"],
                         "template_unknown")
        self.assertEqual(self.post("download/catalog", {"storage": "missing", "template": TURNKEY}).json["error"],
                         "storage_unavailable")
        self.assertEqual(len(self.node.launched), 1)

    def test_a_url_download_accepts_only_http_and_a_well_formed_checksum(self):
        good = {"storage": "local", "url": "https://images.example.invalid/golden.tar.zst", "filename": "golden.tar.zst"}
        for change in ({"url": "ftp://images.example.invalid/golden.tar.zst"}, {"url": "file:///etc/shadow"},
                       {"url": "https://example.invalid/a b.tar.zst"}, {"url": "-o/tmp/x"},
                       {"filename": "../golden.tar.zst"}, {"filename": "golden.iso"},
                       {"checksum": "abc", "checksum_algorithm": "sha256"},
                       {"checksum": "a" * 64, "checksum_algorithm": "crc32"},
                       {"checksum": "a" * 64}, {"verify_certificates": "no"}, {"unexpected": 1}):
            with self.subTest(change=change):
                self.assertEqual(self.post("download/url", {**good, **change}).json["error"], "invalid_field")
        self.assertEqual(self.node.launched, [])
        response = self.post("download/url", {**good, "checksum": "A" * 64, "checksum_algorithm": "sha256",
                                              "verify_certificates": False})
        self.assertEqual(response.status_code, 202, response.json)
        launched = self.node.launched[-1]
        self.assertEqual(launched[launched.index("sh") + 1:], [
            "pvesh", "create", f"/nodes/{NODE}/storage/local/download-url", "--content", "vztmpl",
            "--filename", "golden.tar.zst", "--url", good["url"], "--verify-certificates", "0",
            "--checksum", "a" * 64, "--checksum-algorithm", "sha256"])

    def test_a_job_is_followed_from_its_output_until_its_exit_status(self):
        job = self.post("download/catalog", {"storage": "nfs", "template": TURNKEY}).json["job"]
        output = Path(routes.JOB_DIR) / f"{job['id']}.out"
        self.active.add(f"proxmenux-lxc-template-{job['id']}")
        output.write_text("downloading...\n  10K ........ 12% 1M 3s\n  20K ........ 45% 1M 2s\n")
        running = self.get("jobs").json["jobs"][0]
        self.assertEqual((running["status"], running["progress"]), ("running", 45))
        with output.open("a") as handle:
            handle.write("TASK ERROR: checksum mismatch\n__PROXMENUX_EXIT__ 255\n")
        failed = self.get("jobs").json["jobs"][0]
        self.assertEqual((failed["status"], failed["reason"]), ("failed", "checksum mismatch"))
        # A unit that is gone without writing its exit status was interrupted.
        output.write_text("")
        self.active.clear()
        meta = Path(routes.JOB_DIR) / f"{job['id']}.json"
        meta.write_text(json.dumps({**json.loads(meta.read_text()), "started": int(time.time()) - 60}))
        self.assertEqual(self.get("jobs").json["jobs"][0]["reason"], "interrupted")
        output.write_text("__PROXMENUX_EXIT__ 0\n")
        self.assertEqual(self.get("jobs").json["jobs"][0]["status"], "succeeded")

    def test_an_upload_streams_past_the_body_cap_and_checks_its_checksum(self):
        data = os.urandom(2 * 1024 * 1024 + 7)
        query = {"storage": "local", "filename": "uploaded.tar.gz"}
        wrong = self.upload(data, **query, checksum="0" * 64, checksum_algorithm="sha256")
        self.assertEqual(wrong.json["error"], "checksum_mismatch")
        self.assertEqual(sorted(path.name for path in self.node.folder("local").iterdir()), sorted([SYSTEM, OCI, CUSTOM]))
        response = self.upload(data, **query, checksum=hashlib.sha256(data).hexdigest(), checksum_algorithm="sha256")
        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual((self.node.folder("local") / "uploaded.tar.gz").read_bytes(), data)
        self.assertFalse([path for path in self.node.folder("local").iterdir() if path.name.startswith(".")])
        self.assertEqual(self.upload(b"x", **query).json["error"], "template_exists")
        self.assertEqual(self.upload(b"12345", storage="nfs", filename="big.tar.gz").json["error"],
                         "disk_space_insufficient")
        self.assertEqual(self.upload(b"x", storage="local", filename="../x.tar.gz").json["error"], "invalid_field")
        self.assertEqual(self.upload(b"x", storage="local", filename="x.tar.gz", extra="1").json["error"],
                         "invalid_field")

    def test_rename_stays_within_the_storage_and_never_overwrites(self):
        volume = f"local:vztmpl/{CUSTOM}"
        self.assertEqual(self.post("rename", {"volume_id": volume, "filename": SYSTEM}).json["error"], "template_exists")
        self.assertEqual(self.post("rename", {"volume_id": volume, "filename": CUSTOM}).json["error"], "invalid_field")
        self.assertEqual(self.post("rename", {"volume_id": volume, "filename": "a/b.tar.zst"}).json["error"],
                         "invalid_field")
        response = self.post("rename", {"volume_id": volume, "filename": "golden-v2.tar.zst"})
        self.assertEqual(response.json, {"volume_id": "local:vztmpl/golden-v2.tar.zst"})
        self.assertEqual((self.node.folder("local") / "golden-v2.tar.zst").read_bytes(), b"custom")
        self.assertFalse((self.node.folder("local") / CUSTOM).exists())

    def test_copy_and_move_run_the_copy_script_which_never_overwrites(self):
        self.assertEqual(self.post("copy", {"volume_id": f"local:vztmpl/{CUSTOM}", "storage": "nfs"}).json["error"],
                         "disk_space_insufficient")
        self.node.storages["nfs"]["avail"] = 10 * 1024 ** 3
        volume = f"local:vztmpl/{CUSTOM}"
        self.assertEqual(self.post("copy", {"volume_id": volume, "storage": "local"}).json["error"], "invalid_field")
        response = self.post("copy", {"volume_id": volume, "storage": "nfs", "move": True})
        self.assertEqual(response.status_code, 202, response.json)
        self.assertEqual(response.json["job"]["kind"], "move")
        launched = self.node.launched[-1]
        script = launched[launched.index("sh") + 1:]
        self.assertEqual(script[:4], ["/bin/sh", "-c", routes.COPY_SCRIPT, "sh"])
        source, part, target, freed = script[4:]
        self.assertEqual((source, target, freed),
                         (str(self.node.folder("local") / CUSTOM), str(self.node.folder("nfs") / CUSTOM), volume))
        # Run the script itself, with a pvesm that records what it frees.
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        record = self.root / "freed"
        (bin_dir / "pvesm").write_text(f'#!/bin/sh\necho "$@" > "{record}"\n')
        (bin_dir / "pvesm").chmod(0o755)
        environment = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
        self.assertEqual(subprocess.run(script, env=environment).returncode, 0)
        self.assertEqual(Path(target).read_bytes(), b"custom")
        self.assertFalse(Path(part).exists())
        self.assertEqual(record.read_text().split(), ["free", volume])
        # A target that appeared meanwhile is left alone, and so is the source.
        Path(target).write_bytes(b"other")
        record.unlink()
        self.assertEqual(subprocess.run(script, env=environment, stderr=subprocess.DEVNULL).returncode, 3)
        self.assertEqual(Path(target).read_bytes(), b"other")
        self.assertFalse(Path(part).exists())
        self.assertFalse(record.exists())

    def test_verify_compares_with_the_catalog_or_reports_no_reference(self):
        verified = self.post("verify", {"volume_id": f"local:vztmpl/{SYSTEM}"}).json
        self.assertEqual((verified["status"], verified["origin"]), ("verified", "system"))
        (self.node.folder("local") / SYSTEM).write_bytes(b"tampered")
        self.assertEqual(self.post("verify", {"volume_id": f"local:vztmpl/{SYSTEM}"}).json["status"], "mismatch")
        custom = self.post("verify", {"volume_id": f"local:vztmpl/{CUSTOM}"}).json
        self.assertEqual((custom["status"], custom["sha512"]), ("no_reference", sha512(b"custom")))
        self.assertEqual(self.post("verify", {"volume_id": "local:vztmpl/missing.tar.gz"}).status_code, 404)

    def test_delete_frees_the_volume_unless_a_job_uses_it(self):
        self.node.storages["nfs"]["avail"] = 10 * 1024 ** 3
        job = self.post("copy", {"volume_id": f"local:vztmpl/{CUSTOM}", "storage": "nfs"}).json["job"]
        self.active.add(f"proxmenux-lxc-template-{job['id']}")
        self.assertEqual(self.post("delete", {"volume_id": f"local:vztmpl/{CUSTOM}"}).json["error"], "template_busy")
        self.assertEqual(self.post("delete", {"volume_id": f"local:vztmpl/{SYSTEM}"}).status_code, 200)
        self.assertFalse((self.node.folder("local") / SYSTEM).exists())
        self.assertIn(["pvesm", "free", f"local:vztmpl/{SYSTEM}"], self.node.calls)


if __name__ == "__main__":
    unittest.main()
