"""
ProxMenux Monitor - LXC template archives (VMs & LXCs > Templates)

Lists the container template archives (`vztmpl` content) on the storages of
this node and changes them the way Proxmox itself does: a catalog or URL
download is a native `download` task and a removal is `pvesm free`. An
upload is streamed into the template directory of its storage. Rename, copy
and move work on the archive file the storage names.

What takes long (downloads, copies) runs in its own transient systemd unit,
so it finishes even if the Monitor restarts, and is followed from its output
file under JOB_DIR.

Endpoints, all under /api/lxc-templates/v1, need `admin`:
  GET  /                  storages, archives, catalog and jobs of this node
  GET  /jobs              the jobs of the last day
  POST /catalog/refresh   refresh the Proxmox catalog (pveam update)
  POST /download/catalog  download a Proxmox or TurnKey catalog template
  POST /download/url      download an archive from an http(s) URL
  POST /upload            stream one archive (the raw request body) into a storage
  POST /rename            rename an archive within its storage
  POST /copy              copy or move an archive to another storage
  POST /verify            compare an archive's SHA-512 with the catalog
  POST /delete            remove an archive
"""

from functools import wraps
import json
import os
import platform
import re
import stat
import subprocess
import time
from urllib.parse import urlsplit
from uuid import uuid4

from flask import Blueprint, jsonify, request

from jwt_middleware import require_admin_scope
from pbs_manager import is_pbs_host


lxc_templates_bp = Blueprint("lxc_templates", __name__, url_prefix="/api/lxc-templates/v1")

# The names the plain LXC engine accepts (scripts/lxc/plain_lxc_spec.py).
NODE = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
STORAGE = r"[A-Za-z][A-Za-z0-9_.-]{0,63}"
ARCHIVE = r"[A-Za-z0-9][A-Za-z0-9_.+-]*\.(?:tar(?:\.(?:gz|xz|zst|bz2|lzma))?|tgz)"
VOLUME = re.compile(rf"({STORAGE}):vztmpl/({ARCHIVE})")
# Archives the OCI image cache owns (oci/remote/oci_image_names.py).
OCI = re.compile(r"(?:proxmenux-update-[a-z0-9]+-[0-9a-f]{64}"
                 r"|(?:image|linuxserver)-[A-Za-z0-9._-]+_[a-z0-9]+_[0-9a-f]{16})\.tar")
NAME_MAX = 180
URL_MAX = 2048
ALGORITHMS = {"md5": 32, "sha1": 40, "sha224": 56, "sha256": 64, "sha384": 96, "sha512": 128}
SYSTEM_SOURCES = ("http://download.proxmox.com/images", "https://download.proxmox.com/images")
TURNKEY_SOURCE = "https://releases.turnkeylinux.org/pve"

JOB_DIR = "/run/proxmenux/lxc-templates"
JOB_AGE = 24 * 3600
JOB_GRACE = 5
EXIT = "__PROXMENUX_EXIT__"
CHUNK = 1024 * 1024
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C.UTF-8"}

# Copies into a hidden part file beside the target, then moves it into
# place only if the name is still free. A move then frees the source.
COPY_SCRIPT = (
    'set -e; trap \'rm -f -- "$2"\' EXIT; cp -- "$1" "$2"; '
    'if [ -e "$3" ]; then echo "TASK ERROR: target already exists" >&2; exit 3; fi; '
    'mv -- "$2" "$3"; if [ -n "$4" ]; then pvesm free "$4"; fi'
)


class TemplateError(Exception):
    def __init__(self, code, status=422, detail=None):
        super().__init__(code)
        self.code, self.status, self.detail = code, status, detail


def _pve_only(view):
    @wraps(view)
    def guarded(*args, **kwargs):
        if is_pbs_host():
            return jsonify(error="pve_required"), 404
        try:
            return view(*args, **kwargs)
        except TemplateError as error:
            return jsonify(error=error.code, detail=error.detail), error.status
    return guarded


@lxc_templates_bp.after_request
def _no_store(response):
    response.headers["Cache-Control"] = "no-store"
    return response


# ── Proxmox ──────────────────────────────────────────────────────────────

def _run(command, timeout=30):
    """Run a command without a shell; its output, or TemplateError."""
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=ENV)
    except subprocess.TimeoutExpired:
        raise TemplateError("pve_timeout", 504) from None
    except OSError:
        raise TemplateError("pve_unavailable", 503) from None
    if done.returncode:
        raise TemplateError("pve_failed", 502, (done.stderr or done.stdout).strip()[-400:] or None)
    return done.stdout


def _probe(command):
    """The output of a command that answers through its exit status too."""
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=10, env=ENV).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _get(path, **params):
    command = ["pvesh", "get", path, "--output-format", "json"]
    for key, value in params.items():
        command.extend((f"--{key}", str(value)))
    try:
        return json.loads(_run(command) or "null")
    except ValueError:
        raise TemplateError("pve_output_invalid", 502) from None


def _rows(value):
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _number(value):
    return value if type(value) is int and value >= 0 else 0


def _node():
    nodes = [row for row in _rows(_get("/cluster/status"))
             if row.get("type") == "node" and row.get("local") in (1, True)]
    name = nodes[0].get("name") if len(nodes) == 1 else None
    if not isinstance(name, str) or not re.fullmatch(NODE, name):
        raise TemplateError("node_unavailable", 503)
    return name


def _architecture():
    machine = platform.machine()
    return {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)


def _storages(node):
    """The active storages of this node that hold container templates."""
    storages = {}
    for row in _rows(_get(f"/nodes/{node}/storage", content="vztmpl", enabled=1)):
        name = row.get("storage")
        if not isinstance(name, str) or not re.fullmatch(STORAGE, name) or row.get("active") not in (1, True):
            continue
        storages[name] = {"id": name, "type": str(row.get("type") or ""), "shared": row.get("shared") in (1, True),
                          "available_bytes": _number(row.get("avail")), "total_bytes": _number(row.get("total"))}
    return storages


def _archives(node, storages):
    """Every vztmpl volume of the storages, by volume ID. A storage whose
    content cannot be read is marked and skipped."""
    archives = {}
    for name, storage in storages.items():
        try:
            rows = _rows(_get(f"/nodes/{node}/storage/{name}/content", content="vztmpl"))
        except TemplateError:
            storage["unreadable"] = True
            continue
        for row in rows:
            volume = row.get("volid")
            if not isinstance(volume, str) or not volume.startswith(f"{name}:vztmpl/"):
                continue
            filename = volume.split("/", 1)[1]
            archives[volume] = {
                "volume_id": volume, "storage": name, "name": filename,
                "size_bytes": _number(row.get("size")), "ctime": _number(row.get("ctime")),
                "format": str(row.get("format") or ""),
                # Only the names the engine accepts are changed from here.
                "managed": bool(re.fullmatch(ARCHIVE, filename)) and len(filename) <= NAME_MAX,
            }
    return archives


def _catalog(node, architecture):
    """The Proxmox and TurnKey catalog entries for this architecture, by
    template name, read as the plain LXC engine reads them."""
    try:
        data = _get(f"/nodes/{node}/aplinfo")
    except TemplateError:
        return {}, "unavailable"
    catalog = {}
    for row in _rows(data):
        if row.get("type") != "lxc" or row.get("architecture") != architecture:
            continue
        source, name = row.get("source"), row.get("template")
        origin = "system" if source in SYSTEM_SOURCES else "turnkey" if source == TURNKEY_SOURCE else None
        if origin is None or (origin == "system" and row.get("section") != "system"):
            continue
        checksum = row.get("sha512sum")
        if (not isinstance(name, str) or len(name) > NAME_MAX or not re.fullmatch(ARCHIVE, name)
                or not isinstance(checksum, str) or not re.fullmatch(r"[A-Fa-f0-9]{128}", checksum)
                or name in catalog):
            continue
        catalog[name] = {
            "name": name, "origin": origin, "sha512": checksum.lower(),
            **{key: row[key] for key in ("section", "os", "version", "headline", "description", "infopage")
               if isinstance(row.get(key), str)},
        }
    return catalog, "available" if catalog else "empty"


def _origin(name, catalog):
    if name in catalog:
        return catalog[name]["origin"]
    return "oci" if OCI.fullmatch(name) else "custom"


def _path(volume):
    """The file of a template volume, as the storage names it."""
    raw = _run(["pvesm", "path", volume]).rstrip("\n")
    filename = volume.split("/", 1)[1]
    if not raw.startswith("/") or "\n" in raw or "\0" in raw or os.path.basename(raw) != filename:
        raise TemplateError("pve_output_invalid", 502)
    return raw


def _regular(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


# ── Inventory and requests ───────────────────────────────────────────────

def _inventory():
    node = _node()
    storages = _storages(node)
    return node, storages, _archives(node, storages)


def _body(required, optional=()):
    body = request.get_json(silent=True)
    if type(body) is not dict or not set(required) <= set(body) or set(body) - set(required) - set(optional):
        raise TemplateError("invalid_field")
    return body


def _text(value, pattern, limit, field):
    if not isinstance(value, str) or len(value) > limit or not re.fullmatch(pattern, value):
        raise TemplateError("invalid_field", detail=field)
    return value


def _storage(storages, name):
    _text(name, STORAGE, 64, "storage")
    if name not in storages:
        raise TemplateError("storage_unavailable", detail=name)
    return storages[name]


def _archive(archives, volume):
    _text(volume, VOLUME.pattern, 255, "volume_id")
    item = archives.get(volume)
    if item is None:
        raise TemplateError("template_not_found", 404)
    if not item["managed"]:
        raise TemplateError("template_unmanaged")
    return item


def _checksum(body):
    """(algorithm, checksum) of a request, or (None, None)."""
    algorithm, checksum = body.get("checksum_algorithm"), body.get("checksum")
    if not algorithm and not checksum:
        return None, None
    if algorithm not in ALGORITHMS or not isinstance(checksum, str):
        raise TemplateError("invalid_field", detail="checksum")
    checksum = checksum.strip().lower()
    if not re.fullmatch(rf"[0-9a-f]{{{ALGORITHMS[algorithm]}}}", checksum):
        raise TemplateError("invalid_field", detail="checksum")
    return algorithm, checksum


def _digest(algorithm, path, timeout=600):
    output = _run([f"{algorithm}sum", "--", path], timeout=timeout)
    found = re.match(rf"([0-9a-f]{{{ALGORITHMS[algorithm]}}}) ", output)
    if not found:
        raise TemplateError("pve_output_invalid", 502)
    return found[1]


def _free(archives, volume):
    if volume in archives:
        raise TemplateError("template_exists", 409, volume)
    if volume in _busy():
        raise TemplateError("template_busy", 409, volume)


# ── Jobs ─────────────────────────────────────────────────────────────────

def _job_file(job_id, suffix):
    return os.path.join(JOB_DIR, f"{job_id}.{suffix}")


def _prune():
    now = time.time()
    try:
        for name in os.listdir(JOB_DIR):
            path = os.path.join(JOB_DIR, name)
            if now - os.path.getmtime(path) > JOB_AGE:
                os.remove(path)
    except OSError:
        pass


def _start(kind, command, **meta):
    """Run `command` in its own transient unit. Its exit status is written
    after its output, so a finished job is known even after the unit is gone."""
    os.makedirs(JOB_DIR, mode=0o700, exist_ok=True)
    _prune()
    job_id = uuid4().hex[:16]
    meta = {**meta, "id": job_id, "kind": kind, "unit": f"proxmenux-lxc-template-{job_id}",
            "started": int(time.time())}
    output = _job_file(job_id, "out")
    with open(_job_file(job_id, "json"), "x", encoding="utf-8") as handle:
        json.dump(meta, handle)
    try:
        _run(["systemd-run", f"--unit={meta['unit']}", "--collect", "--quiet",
              f"--description=ProxMenux LXC template {kind}",
              f"--property=StandardOutput=append:{output}", f"--property=StandardError=append:{output}",
              "/bin/sh", "-c", f'"$@"; echo "{EXIT} $?"', "sh", *command], timeout=15)
    except TemplateError:
        os.remove(_job_file(job_id, "json"))
        raise
    return _view(meta)


def _tail(path, size=65536):
    try:
        with open(path, "rb") as handle:
            handle.seek(max(0, os.fstat(handle.fileno()).st_size - size))
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _reason(output):
    lines = [line.strip() for line in output.splitlines() if line.strip() and not line.startswith(EXIT)]
    errors = [line for line in lines if line.startswith("TASK ERROR:")]
    line = errors[-1] if errors else lines[-1] if lines else ""
    return line.removeprefix("TASK ERROR:").strip()[:300] or None


def _view(meta):
    output = _tail(_job_file(meta["id"], "out"))
    finished = re.findall(rf"^{EXIT} ([0-9]+)$", output, re.M)
    progress, reason = None, None
    if finished:
        state = "succeeded" if finished[-1] == "0" else "failed"
    elif time.time() - meta["started"] < JOB_GRACE or _probe(["systemctl", "is-active", meta["unit"]]) in (
            "active", "activating"):
        state = "running"
    else:
        state, reason = "failed", "interrupted"
    if state == "failed" and reason is None:
        reason = _reason(output)
    if state == "running":
        if meta["kind"] in ("copy", "move"):
            try:
                progress = min(99, os.path.getsize(meta["part"]) * 100 // max(1, meta["size_bytes"]))
            except OSError:
                pass
        else:
            shares = re.findall(r"\s([0-9]{1,3}(?:\.[0-9]+)?)%", output)
            progress = min(100, int(float(shares[-1]))) if shares else None
    elif state == "succeeded":
        progress = 100
    return {key: meta.get(key) for key in ("id", "kind", "storage", "filename", "volume_id", "source", "started")} | {
        "status": state, "progress": progress, "reason": reason}


def _jobs():
    try:
        names = sorted(name for name in os.listdir(JOB_DIR) if name.endswith(".json"))
    except OSError:
        return []
    jobs = []
    for name in names:
        try:
            with open(os.path.join(JOB_DIR, name), encoding="utf-8") as handle:
                meta = json.load(handle)
            jobs.append(_view(meta))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(jobs, key=lambda job: job["started"] or 0, reverse=True)


def _busy():
    """The volumes a running job reads or writes."""
    return {volume for job in _jobs() if job["status"] == "running"
            for volume in (job["volume_id"], job["source"]) if isinstance(volume, str)}


# ── Routes ───────────────────────────────────────────────────────────────

@lxc_templates_bp.get("/")
@require_admin_scope
@_pve_only
def index():
    node, storages, archives = _inventory()
    architecture = _architecture()
    catalog, state = _catalog(node, architecture)
    present = {}
    for item in archives.values():
        present.setdefault(item["name"], []).append(item["storage"])
        item["origin"] = _origin(item["name"], catalog)
    return jsonify(
        node=node, architecture=architecture,
        storages=sorted(storages.values(), key=lambda storage: storage["id"]),
        templates=sorted(archives.values(), key=lambda item: (item["name"].lower(), item["storage"])),
        catalog=[{**entry, "downloaded": sorted(present.get(name, []))}
                 for name, entry in sorted(catalog.items(), key=lambda pair: pair[0].lower())],
        catalog_state=state, jobs=_jobs(),
    )


@lxc_templates_bp.get("/jobs")
@require_admin_scope
@_pve_only
def jobs():
    return jsonify(jobs=_jobs())


@lxc_templates_bp.post("/catalog/refresh")
@require_admin_scope
@_pve_only
def refresh_catalog():
    _run(["pveam", "update"], timeout=120)
    return jsonify(ok=True)


@lxc_templates_bp.post("/download/catalog")
@require_admin_scope
@_pve_only
def download_catalog():
    body = _body({"storage", "template"})
    node, storages, archives = _inventory()
    storage = _storage(storages, body["storage"])["id"]
    template = _text(body["template"], ARCHIVE, NAME_MAX, "template")
    catalog, state = _catalog(node, _architecture())
    if template not in catalog:
        raise TemplateError("catalog_unavailable" if state == "unavailable" else "template_unknown", detail=template)
    volume = f"{storage}:vztmpl/{template}"
    _free(archives, volume)
    job = _start("catalog", ["pvesh", "create", f"/nodes/{node}/aplinfo", "--storage", storage,
                             "--template", template],
                 node=node, storage=storage, filename=template, volume_id=volume, source=template)
    return jsonify(job=job), 202


@lxc_templates_bp.post("/download/url")
@require_admin_scope
@_pve_only
def download_url():
    body = _body({"storage", "url", "filename"}, ("checksum", "checksum_algorithm", "verify_certificates"))
    url = body["url"]
    if not isinstance(url, str) or len(url) > URL_MAX or re.search(r"[\s\x00-\x1f\x7f]", url):
        raise TemplateError("invalid_field", detail="url")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise TemplateError("invalid_field", detail="url") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise TemplateError("invalid_field", detail="url")
    filename = _text(body["filename"], ARCHIVE, NAME_MAX, "filename")
    algorithm, checksum = _checksum(body)
    verify = body.get("verify_certificates", True)
    if type(verify) is not bool:
        raise TemplateError("invalid_field", detail="verify_certificates")
    node, storages, archives = _inventory()
    storage = _storage(storages, body["storage"])["id"]
    volume = f"{storage}:vztmpl/{filename}"
    _free(archives, volume)
    command = ["pvesh", "create", f"/nodes/{node}/storage/{storage}/download-url", "--content", "vztmpl",
               "--filename", filename, "--url", url, "--verify-certificates", "1" if verify else "0"]
    if algorithm:
        command += ["--checksum", checksum, "--checksum-algorithm", algorithm]
    job = _start("url", command, node=node, storage=storage, filename=filename, volume_id=volume, source=url)
    return jsonify(job=job), 202


@lxc_templates_bp.post("/upload")
@require_admin_scope
@_pve_only
def upload():
    """Stream the raw request body into the template directory. The body is
    read from the WSGI input directly: the Monitor caps parsed bodies at
    1 MB, and an archive is far larger."""
    arguments = request.args.to_dict()
    if set(arguments) - {"storage", "filename", "checksum", "checksum_algorithm"}:
        raise TemplateError("invalid_field")
    filename = _text(arguments.get("filename"), ARCHIVE, NAME_MAX, "filename")
    algorithm, checksum = _checksum(arguments)
    length = request.content_length
    if type(length) is not int or length <= 0:
        raise TemplateError("length_required", 411)
    node, storages, archives = _inventory()
    storage = _storage(storages, arguments.get("storage"))
    if length > storage["available_bytes"]:
        raise TemplateError("disk_space_insufficient", detail=storage["id"])
    volume = f"{storage['id']}:vztmpl/{filename}"
    _free(archives, volume)
    target = _path(volume)
    directory = os.path.dirname(target)
    os.makedirs(directory, mode=0o755, exist_ok=True)
    part = os.path.join(directory, f".{filename}.{uuid4().hex[:8]}.part")
    stream = request.environ["wsgi.input"]
    try:
        with open(part, "xb") as handle:
            remaining = length
            while remaining:
                chunk = stream.read(min(CHUNK, remaining))
                if not chunk:
                    raise TemplateError("upload_incomplete", 400)
                handle.write(chunk)
                remaining -= len(chunk)
        if algorithm and _digest(algorithm, part) != checksum:
            raise TemplateError("checksum_mismatch")
        if os.path.lexists(target):
            raise TemplateError("template_exists", 409, volume)
        os.chmod(part, 0o644)
        os.rename(part, target)
    except OSError:
        raise TemplateError("write_failed", 500) from None
    finally:
        if os.path.lexists(part):
            os.remove(part)
    return jsonify(volume_id=volume, size_bytes=length), 201


@lxc_templates_bp.post("/rename")
@require_admin_scope
@_pve_only
def rename():
    body = _body({"volume_id", "filename"})
    _node_, _storages_, archives = _inventory()
    item = _archive(archives, body["volume_id"])
    filename = _text(body["filename"], ARCHIVE, NAME_MAX, "filename")
    if filename == item["name"]:
        raise TemplateError("invalid_field", detail="filename")
    if item["volume_id"] in _busy():
        raise TemplateError("template_busy", 409, item["volume_id"])
    volume = f"{item['storage']}:vztmpl/{filename}"
    _free(archives, volume)
    source, target = _path(item["volume_id"]), _path(volume)
    if not _regular(source) or os.path.dirname(source) != os.path.dirname(target):
        raise TemplateError("template_unmanaged")
    if os.path.lexists(target):
        raise TemplateError("template_exists", 409, volume)
    try:
        os.rename(source, target)
    except OSError:
        raise TemplateError("write_failed", 500) from None
    return jsonify(volume_id=volume)


@lxc_templates_bp.post("/copy")
@require_admin_scope
@_pve_only
def copy():
    body = _body({"volume_id", "storage"}, ("move",))
    move = body.get("move", False)
    if type(move) is not bool:
        raise TemplateError("invalid_field", detail="move")
    node, storages, archives = _inventory()
    item = _archive(archives, body["volume_id"])
    storage = _storage(storages, body["storage"])
    if storage["id"] == item["storage"]:
        raise TemplateError("invalid_field", detail="storage")
    if item["volume_id"] in _busy():
        raise TemplateError("template_busy", 409, item["volume_id"])
    volume = f"{storage['id']}:vztmpl/{item['name']}"
    _free(archives, volume)
    if item["size_bytes"] > storage["available_bytes"]:
        raise TemplateError("disk_space_insufficient", detail=storage["id"])
    source, target = _path(item["volume_id"]), _path(volume)
    if not _regular(source):
        raise TemplateError("template_unmanaged")
    os.makedirs(os.path.dirname(target), mode=0o755, exist_ok=True)
    part = os.path.join(os.path.dirname(target), f".{item['name']}.{uuid4().hex[:8]}.part")
    kind = "move" if move else "copy"
    job = _start(kind, ["/bin/sh", "-c", COPY_SCRIPT, "sh", source, part, target, item["volume_id"] if move else ""],
                 node=node, storage=storage["id"], filename=item["name"], volume_id=volume,
                 source=item["volume_id"], part=part, size_bytes=item["size_bytes"])
    return jsonify(job=job), 202


@lxc_templates_bp.post("/verify")
@require_admin_scope
@_pve_only
def verify():
    body = _body({"volume_id"})
    node, _storages_, archives = _inventory()
    item = _archive(archives, body["volume_id"])
    source = _path(item["volume_id"])
    if not _regular(source):
        raise TemplateError("template_unmanaged")
    actual = _digest("sha512", source)
    catalog, _state = _catalog(node, _architecture())
    entry = catalog.get(item["name"])
    if entry is None:
        return jsonify(volume_id=item["volume_id"], status="no_reference", sha512=actual)
    return jsonify(volume_id=item["volume_id"], status="verified" if actual == entry["sha512"] else "mismatch",
                   sha512=actual, expected=entry["sha512"], origin=entry["origin"])


@lxc_templates_bp.post("/delete")
@require_admin_scope
@_pve_only
def delete():
    body = _body({"volume_id"})
    _node_, _storages_, archives = _inventory()
    item = _archive(archives, body["volume_id"])
    if item["volume_id"] in _busy():
        raise TemplateError("template_busy", 409, item["volume_id"])
    _run(["pvesm", "free", item["volume_id"]], timeout=60)
    return jsonify(volume_id=item["volume_id"])
