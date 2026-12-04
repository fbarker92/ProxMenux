"""The defaults of Community Scripts, as the Menux tab edits them.

Community Scripts reads `/usr/local/community-scripts/default.vars` when a
script is run with "User Defaults": one `var_*=value` per line, parsed
without `source`. Its storages are also used by the "Default" mode, which
then asks for none. This module reads that file, and rewrites only the keys
the Monitor offers: every other line, comment or setting is kept as it is.

The root password is never sent back: only whether one is set.
"""

import base64
import hashlib
import ipaddress
import os
import re
import subprocess
import tempfile

from flask import Blueprint, jsonify, request

from jwt_middleware import require_admin_scope
from pbs_manager import is_pbs_host

cs_defaults_bp = Blueprint("cs_defaults", __name__)

CS_DIR = "/usr/local/community-scripts"
DEFAULTS_FILE = os.path.join(CS_DIR, "default.vars")
ZONE_TAB = "/usr/share/zoneinfo/zone.tab"
SYS_NET = "/sys/class/net"
HEADER = "# Set from ProxMenux Monitor (Menux > Community Scripts defaults)"
NEW_FILE = (
    "# Community-Scripts defaults (var_* only). Lines starting with # are comments.\n"
    "# Precedence: ENV var_* > default.vars > built-ins.\n"
)

YES_NO = ("yes", "no")
BIT = ("0", "1")
SSH_KEY_TYPES = re.compile(
    r"ssh-(?:ed25519|rsa)|ecdsa-sha2-nistp(?:256|384|521)|"
    r"sk-(?:ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com")
DOMAIN = re.compile(r"(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
                    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
# As Community Scripts checks them when it loads the file.
TAGS = re.compile(r"[A-Za-z0-9_;-]{1,255}")
APT_CACHER = re.compile(r"(?:https?://)?[A-Za-z0-9._-]+(?::[0-9]+)?(?:/[!-~]*)?")
BRIDGE = re.compile(r"[A-Za-z0-9_.-]{1,15}")
STORAGE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,99}")

# The keys the Monitor edits, other than the password, and what each takes.
# An empty value takes the key out of the file: the script's own default.
FIELDS = {
    "var_template_storage": ("storage", "vztmpl"),
    "var_container_storage": ("storage", "rootdir"),
    "var_ssh": ("choice", YES_NO),
    "var_ssh_authorized_key": ("ssh_key", None),
    "var_cpu": ("int", (1, 128)),
    "var_ram": ("int", (256, 4194304)),
    "var_disk": ("int", (1, 131072)),
    "var_unprivileged": ("choice", BIT),
    "var_nesting": ("choice", BIT),
    "var_keyctl": ("choice", BIT),
    "var_fuse": ("choice", YES_NO),
    "var_tun": ("choice", YES_NO),
    "var_protection": ("choice", YES_NO),
    "var_verbose": ("choice", YES_NO),
    "var_brg": ("bridge", None),
    "var_vlan": ("int", (1, 4094)),
    "var_mtu": ("int", (576, 65535)),
    # A static IPv6 needs var_ipv6_static, which no file may set.
    "var_ipv6_method": ("choice", ("auto", "dhcp", "none")),
    "var_ns": ("ip", None),
    "var_searchdomain": ("domain", None),
    "var_timezone": ("timezone", None),
    "var_tags": ("regex", TAGS),
    "var_apt_cacher": ("choice", YES_NO),
    "var_apt_cacher_ip": ("regex", APT_CACHER),
}
PASSWORD = "var_pw"
SECRETS = ("var_pw", "var_github_token")
ASSIGNMENT = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


class Invalid(Exception):
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


# ── The file ───────────────────────────────────────────────────────────────

def parse(text):
    """The var_* values of a file, read as Community Scripts reads them: the
    last line of a key wins, an unquoted # starts a comment, one pair of
    quotes around a value is taken off."""
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = ASSIGNMENT.match(line)
        if not match or not match.group(1).startswith("var_"):
            continue
        value = match.group(2)
        if not value.startswith(("'", '"')):
            value = value.split("#", 1)[0]
        quoted = re.fullmatch(r'"(.*)"', value) or re.fullmatch(r"'(.*)'", value)
        if quoted:
            value = quoted.group(1)
        values[match.group(1)] = value.rstrip()
    return values


def quote(value):
    """A value as a line of the file keeps it. Community Scripts takes off one
    pair of quotes around anything, so single quotes hold any text."""
    if value and not re.search(r"[\s#'\"]", value):
        return value
    return f"'{value}'"


def render(text, updates):
    """The file with each key of `updates` set (None takes it out). A key
    keeps the place of its first line; any later line of it is dropped, so
    the value written is the one read. A new key goes at the end."""
    lines, written = [], set()
    for line in text.splitlines():
        match = ASSIGNMENT.match(line)
        key = match.group(1) if match else None
        if key in updates:
            if key not in written and updates[key] is not None:
                lines.append(f"{key}={quote(updates[key])}")
            written.add(key)
            continue
        lines.append(line)
    added = [key for key, value in updates.items() if value is not None and key not in written]
    if added:
        if HEADER not in lines:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(HEADER)
        lines.extend(f"{key}={quote(updates[key])}" for key in added)
    return "\n".join(lines) + "\n"


def revision(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def read_file():
    try:
        with open(DEFAULTS_FILE, encoding="utf-8") as handle:
            return handle.read(), True
    except FileNotFoundError:
        return "", False


def write_file(text, existed):
    """Replaces the file at once. It holds the root password of new
    containers when one is set, so then only root reads it."""
    values = parse(text)
    if any(values.get(key) for key in SECRETS):
        mode = 0o600
    elif existed:
        mode = os.stat(DEFAULTS_FILE).st_mode & 0o777
    else:
        mode = 0o644
    os.makedirs(CS_DIR, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=CS_DIR, prefix=".default.vars.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(text)
        os.chmod(temporary, mode)
        os.replace(temporary, DEFAULTS_FILE)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


# ── What the host offers ───────────────────────────────────────────────────

def _run(command):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def storages(content):
    """The storages of this node that hold `content`: vztmpl for templates,
    rootdir for the disks of containers."""
    output = _run(["pvesm", "status", "-content", content]) or ""
    found = []
    for line in output.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 3 or not STORAGE.fullmatch(parts[0]):
            continue
        available = parts[5] if len(parts) > 5 and parts[5].isdigit() else None
        found.append({
            "name": parts[0],
            "type": parts[1],
            "active": parts[2] == "active",
            "available": int(available) * 1024 if available else None,
        })
    return found


def bridges():
    """The bridges of the host, SDN VNets included: a Linux bridge has a
    `bridge` folder; Open vSwitch ones are named as Proxmox names them."""
    try:
        names = os.listdir(SYS_NET)
    except OSError:
        return []
    return sorted(name for name in names if BRIDGE.fullmatch(name) and (
        os.path.isdir(os.path.join(SYS_NET, name, "bridge")) or name.startswith("vmbr")))


def timezones():
    zones = {"UTC"}
    try:
        with open(ZONE_TAB, encoding="utf-8") as handle:
            for line in handle:
                parts = line.rstrip("\n").split("\t")
                if not line.startswith("#") and len(parts) >= 3:
                    zones.add(parts[2])
    except OSError:
        pass
    return sorted(zones)


# ── Checking what is saved ─────────────────────────────────────────────────

def ssh_key(value):
    """One public key, as authorized_keys takes it. Community Scripts keeps a
    single line for it."""
    if not re.fullmatch(r"[ -~]{1,8192}", value):
        raise ValueError
    parts = value.split()
    if len(parts) < 2 or not SSH_KEY_TYPES.fullmatch(parts[0]):
        raise ValueError
    decoded = base64.b64decode(parts[1], validate=True)
    length = int.from_bytes(decoded[:4], "big")
    if decoded[4:4 + length] != parts[0].encode() or len(decoded) <= length + 8:
        raise ValueError
    return " ".join(parts)


def check(key, value, offered):
    """The value to write for `key`, or Invalid."""
    kind, rule = FIELDS[key]
    if not isinstance(value, str):
        raise Invalid(key, "invalid_value")
    value = value.strip()
    if not value:
        return None
    try:
        if kind == "choice" and value not in rule:
            raise ValueError
        if kind == "int":
            if not value.isdigit() or not rule[0] <= int(value) <= rule[1]:
                raise ValueError
            value = str(int(value))
        if kind == "regex" and not rule.fullmatch(value):
            raise ValueError
        if kind == "storage" and value not in offered[key]:
            raise Invalid(key, "storage_unavailable")
        if kind == "bridge" and not (BRIDGE.fullmatch(value) and os.path.exists(os.path.join(SYS_NET, value))):
            raise Invalid(key, "bridge_unavailable")
        if kind == "ip":
            value = str(ipaddress.ip_address(value))
        if kind == "domain" and not DOMAIN.fullmatch(value):
            raise ValueError
        if kind == "timezone" and value != "host" and value not in offered[key]:
            raise ValueError
        if kind == "ssh_key":
            value = ssh_key(value)
    except Invalid:
        raise
    except (ValueError, TypeError):
        raise Invalid(key, "invalid_value") from None
    return value


def check_password(value):
    """A root password Community Scripts passes on as it is: it takes leading
    dashes off and trailing spaces, and pct asks for five characters."""
    if not isinstance(value, str) or not 5 <= len(value) <= 128:
        raise Invalid(PASSWORD, "password_length")
    if value != value.strip() or value.startswith("-") or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise Invalid(PASSWORD, "password_characters")
    return value


# ── Routes ─────────────────────────────────────────────────────────────────

def _state(text, existed, offered):
    values = parse(text)
    return {
        "path": DEFAULTS_FILE,
        "exists": existed,
        "revision": revision(text),
        "values": {key: values.get(key, "") for key in FIELDS},
        "password_set": bool(values.get(PASSWORD)),
        # Kept as they are; the Monitor does not edit them.
        "other_keys": sorted(key for key in values if key not in FIELDS and key != PASSWORD),
        "template_storages": offered["template_storages"],
        "container_storages": offered["container_storages"],
        "bridges": bridges(),
        "timezones": sorted(offered["var_timezone"]),
    }


def _offered():
    template, container = storages("vztmpl"), storages("rootdir")
    return {
        "template_storages": template,
        "container_storages": container,
        "var_template_storage": {s["name"] for s in template},
        "var_container_storage": {s["name"] for s in container},
        "var_timezone": set(timezones()),
    }


@cs_defaults_bp.after_request
def _no_store(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@cs_defaults_bp.route("/api/catalog/cs-defaults", methods=["GET"])
@require_admin_scope
def get_cs_defaults():
    if is_pbs_host():
        return jsonify(error="pve_required"), 404
    try:
        text, existed = read_file()
    except (OSError, UnicodeDecodeError):
        return jsonify(error="file_unreadable"), 500
    return jsonify(_state(text, existed, _offered()))


@cs_defaults_bp.route("/api/catalog/cs-defaults", methods=["PUT"])
@require_admin_scope
def put_cs_defaults():
    """Saves the keys the Monitor edits. `password` is left out to keep the
    one set, empty to take it out. The file must still be the one read:
    `revision` refuses to overwrite a change made meanwhile."""
    if is_pbs_host():
        return jsonify(error="pve_required"), 404
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("values"), dict):
        return jsonify(error="invalid_request"), 400
    try:
        text, existed = read_file()
    except (OSError, UnicodeDecodeError):
        return jsonify(error="file_unreadable"), 500
    if body.get("revision") != revision(text):
        return jsonify(error="changed_meanwhile"), 409

    offered = _offered()
    unknown = sorted(set(body["values"]) - set(FIELDS))
    if unknown:
        return jsonify(error="invalid_value", field=unknown[0]), 400
    try:
        updates = {key: check(key, body["values"].get(key, ""), offered) for key in FIELDS}
        if "password" in body:
            updates[PASSWORD] = check_password(body["password"]) if body["password"] else None
    except Invalid as error:
        return jsonify(error=str(error), field=error.field), 400

    new_text = render(text or NEW_FILE, updates)
    try:
        write_file(new_text, existed)
    except OSError:
        return jsonify(error="file_unwritable"), 500
    return jsonify(_state(new_text, True, offered))
