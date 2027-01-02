#!/usr/bin/env python3
"""Offline consistency checks for the segmented campus network project.

This does NOT validate Cisco IOS syntax on a real image. It checks that the
generated artefacts agree with the design in topology/topology.md and with each
other: addressing, VLANs, trunks, access ports, ACLs, DHCP, NAT, RADIUS users,
client supplicant profiles and the Docker server segment.

Run:
    python3 tests/verify_configs.py
Exit code 0 = all checks passed.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIGS = ROOT / "configs"
RADIUS = ROOT / "radius"
CLIENTS = ROOT / "endpoints" / "client"
SENSOR = ROOT / "endpoints" / "sensor"

SWITCHES = ("SW1", "SW2", "SW3")
EXPECTED_VLANS = {10: "STAFF", 20: "STUDENT", 30: "GUEST", 40: "IOT", 99: "MGMT"}
TRUNK_VLANS = {10, 20, 30, 40, 99}
EXPECTED_TRUNKS = {
    "SW1": {"GigabitEthernet0/0", "GigabitEthernet0/1", "GigabitEthernet0/2"},
    "SW2": {"GigabitEthernet0/0"},
    "SW3": {"GigabitEthernet0/0"},
}
# (switch, port) -> (access VLAN, node name in description)
EXPECTED_ACCESS = {
    ("SW2", "GigabitEthernet0/1"): (10, "STAFF-PC1"),
    ("SW2", "GigabitEthernet0/2"): (10, "STAFF-PC2"),
    ("SW2", "GigabitEthernet0/3"): (10, "STAFF-PC3"),
    ("SW2", "GigabitEthernet1/0"): (20, "STUDENT-PC1"),
    ("SW2", "GigabitEthernet1/1"): (20, "STUDENT-PC2"),
    ("SW2", "GigabitEthernet1/2"): (20, "STUDENT-PC3"),
    ("SW3", "GigabitEthernet0/1"): (30, "GUEST-PC1"),
    ("SW3", "GigabitEthernet0/2"): (40, "SENSOR-TEMP"),
    ("SW3", "GigabitEthernet0/3"): (40, "SENSOR-MOTION"),
    ("SW3", "GigabitEthernet1/0"): (40, "SENSOR-HUMIDITY"),
}
MGMT_IPS = {"SW1": "192.168.99.11", "SW2": "192.168.99.12", "SW3": "192.168.99.13"}
SENSOR_PORTS = {
    "GigabitEthernet0/2": "0200.0000.4001",
    "GigabitEthernet0/3": "0200.0000.4002",
    "GigabitEthernet1/0": "0200.0000.4003",
}
EXPECTED_ACLS = {"STAFF_IN", "STUDENT_IN", "GUEST_IN", "IOT_IN", "MGMT_IN"}

# Password values are keys into secrets.env, the canonical source of truth.
# This lets the checks keep working after credentials are rotated.
EXPECTED_USERS = {
    "staff1": ("10", "STAFF1_PASSWORD"),
    "staff2": ("10", "STAFF2_PASSWORD"),
    "staff3": ("10", "STAFF3_PASSWORD"),
    "student1": ("20", "STUDENT1_PASSWORD"),
    "student2": ("20", "STUDENT2_PASSWORD"),
    "student3": ("20", "STUDENT3_PASSWORD"),
    "guest1": ("30", "GUEST1_PASSWORD"),
    "0200.0000.4001": ("40", None),
    "0200.0000.4002": ("40", None),
    "0200.0000.4003": ("40", None),
}
SENSOR_MAC_ENV = {
    "SENSOR_MAC_TEMP": "0200.0000.4001",
    "SENSOR_MAC_MOTION": "0200.0000.4002",
    "SENSOR_MAC_HUMIDITY": "0200.0000.4003",
}


class Checker:
    def __init__(self) -> None:
        self.passed = 0
        self.failed: list[str] = []

    def check(self, condition: bool, message: str) -> None:
        if condition:
            self.passed += 1
            print(f"[PASS] {message}")
        else:
            self.failed.append(message)
            print(f"[FAIL] {message}")

    def contains(self, haystack: str, needle: str, message: str) -> None:
        self.check(needle in haystack, message)

    def summary(self) -> int:
        print()
        print("=" * 72)
        print(f"SUMMARY: {self.passed} passed, {len(self.failed)} failed")
        if self.failed:
            print()
            for item in self.failed:
                print(f"  - {item}")
            return 1
        return 0


def read(path: Path) -> str:
    if not path.exists():
        raise FileNotFoundError(f"missing required file: {path}")
    return path.read_text(encoding="utf-8")


def parse_blocks(
    text: str, header_re: re.Pattern[str], *, merge_duplicates: bool = False
) -> dict[str, list[str]]:
    """Parse IOS-style indented blocks, e.g. interface or ACL stanzas."""
    blocks: dict[str, list[str]] = {}
    current: str | None = None
    for raw in text.splitlines():
        if not raw.strip():
            continue
        if raw[0].isspace():
            if current is not None:
                blocks[current].append(raw.strip())
            continue
        match = header_re.match(raw)
        if match:
            current = match.group(1)
            if current not in blocks:
                blocks[current] = []
            elif not merge_duplicates:
                # Last stanza wins for callers that validate by searching for
                # a single expected value (e.g. switch VLAN/interface checks).
                blocks[current] = []
            # When merge_duplicates is True, keep collecting into the same
            # block so duplicate stanzas cannot hide earlier commands.
            continue
        # Any top-level line, including '!', closes the current block.
        current = None
    return blocks


def find_duplicate_blocks(text: str, header_re: re.Pattern[str]) -> list[str]:
    """Return block names that appear more than once as top-level headers."""
    seen: set[str] = set()
    duplicates: list[str] = []
    for raw in text.splitlines():
        if not raw.strip() or raw[0].isspace():
            continue
        match = header_re.match(raw)
        if not match:
            continue
        name = match.group(1)
        if name in seen:
            duplicates.append(name)
        else:
            seen.add(name)
    return duplicates


def block_text(blocks: dict[str, list[str]], name: str) -> str:
    return "\n".join(blocks.get(name, []))


def has_command(lines: list[str], *tokens: str) -> bool:
    """Match a complete IOS command line, allowing whitespace between tokens."""
    pattern = re.compile(r"^" + r"\s+".join(re.escape(token) for token in tokens) + r"$")
    return any(pattern.match(line) for line in lines)


def parse_vlan_list(value: str) -> set[int]:
    result: set[int] = set()
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start, end = part.split("-", 1)
            result.update(range(int(start), int(end) + 1))
        else:
            result.add(int(part))
    return result


def parse_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for raw in read(path).splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def parse_users(path: Path) -> dict[str, str]:
    """Return username -> joined attribute text for a FreeRADIUS users file."""
    entries: dict[str, list[str]] = {}
    current: str | None = None
    for raw in read(path).splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if raw[0].isspace():
            if current is not None:
                entries[current].append(raw.strip())
            continue
        parts = raw.split(None, 1)
        current = parts[0]
        entries[current] = [parts[1].strip() if len(parts) > 1 else ""]
    return {name: " ".join(parts) for name, parts in entries.items()}


def parse_mosquitto_passwd(text: str) -> dict[str, str]:
    """Return username -> hash string for a Mosquitto password file."""
    entries: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        user, hashed = line.split(":", 1)
        # The broker trims both fields before loading them.
        entries[user.strip()] = hashed.strip()
    return entries


# The lab pins eclipse-mosquitto:2.0 (radius/docker-compose.yml). Its
# password loader drops any $6$/$7$ entry whose salt is not exactly 12 bytes
# ("Unable to decode password salt ... removing entry") or whose hash is not
# 64 bytes. mosquitto_passwd 2.1+ writes 64-byte salts, so an entry made with a
# newer host tool can match the password here and still lock the sensor out.
MOSQUITTO_SALT_LEN = 12
MOSQUITTO_HASH_LEN = 64
# hashlib.pbkdf2_hmac() takes the iteration count as a C int.
MOSQUITTO_MAX_ITERATIONS = 2**31 - 1


def mosquitto_password_matches(hashed: str, password: str) -> bool:
    """Check a plaintext password against a Mosquitto 2.0 password hash.

    Supports the two formats mosquitto_passwd 2.0 writes:
      $6$<salt>$<hash>              SHA-512(password || salt)
      $7$<iterations>$<salt>$<hash> PBKDF2-HMAC-SHA512
    Salt and hash are base64 and must have the lengths the pinned 2.0 broker
    loads (12 and 64 bytes). Unknown formats, lengths the broker would drop
    and out-of-range iteration counts raise ValueError so the caller reports
    them instead of silently passing.
    """
    parts = hashed.split("$")
    if len(parts) < 2 or parts[0] != "":
        raise ValueError("not a Mosquitto $6$/$7$ hash")
    try:
        if parts[1] == "6" and len(parts) == 4:
            iterations = None
            salt_b64, hash_b64 = parts[2], parts[3]
        elif parts[1] == "7" and len(parts) == 5:
            # The broker reads this with atoi(), which stops at the first
            # non-digit; int() would accept "1_01" as 101.
            if not re.fullmatch(r"[0-9]+", parts[2]):
                raise ValueError(f"iteration count {parts[2]!r} is not a decimal number")
            iterations = int(parts[2])
            if not 1 <= iterations <= MOSQUITTO_MAX_ITERATIONS:
                raise ValueError(f"iteration count {iterations} out of range")
            salt_b64, hash_b64 = parts[3], parts[4]
        else:
            raise ValueError(f"unsupported Mosquitto hash type ${parts[1]}$")
        salt = base64.b64decode(salt_b64, validate=True)
        expected = base64.b64decode(hash_b64, validate=True)
        if len(salt) != MOSQUITTO_SALT_LEN:
            raise ValueError(
                f"{len(salt)}-byte salt; the Mosquitto 2.0 broker only loads "
                f"{MOSQUITTO_SALT_LEN}-byte salts (regenerate with the broker "
                "image's mosquitto_passwd)"
            )
        if len(expected) != MOSQUITTO_HASH_LEN:
            raise ValueError(
                f"{len(expected)}-byte hash; the Mosquitto 2.0 broker only "
                f"loads {MOSQUITTO_HASH_LEN}-byte hashes"
            )
        if iterations is None:
            digest = hashlib.sha512(password.encode("utf-8") + salt).digest()
        else:
            digest = hashlib.pbkdf2_hmac(
                "sha512", password.encode("utf-8"), salt, iterations, len(expected)
            )
    except (binascii.Error, ValueError, OverflowError) as exc:
        raise ValueError(f"malformed Mosquitto hash: {exc}") from exc
    return hmac.compare_digest(digest, expected)


def parse_supplicant_networks(text: str) -> list[dict[str, str]]:
    """Return the active key=value assignments of each network={} block.

    Comments are removed and a key assigned twice keeps its last value, as
    wpa_supplicant does. Values keep their quotes, because the quoting decides
    how wpa_supplicant decodes them (see plain_quoted_string). A block still
    open at end of input is included so that it is counted. wpa_supplicant
    only accepts the exact header "network={" and fails to parse the file on a
    spaced one, so that is returned as an extra, empty block to fail the checks.
    """
    networks: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        # As in wpa_supplicant, "#" starts a comment unless it is inside the
        # span from the first to the last double quote on the line.
        first, last = line.find('"'), line.rfind('"')
        comment = line.find("#", last if last > first else 0)
        if comment != -1:
            line = line[:comment].rstrip()
        if not line:
            continue
        if current is None:
            if line == "network={":
                current = {}
            elif re.fullmatch(r"network\s*=\s*\{", line):
                networks.append({})
            continue
        if line == "}":
            networks.append(current)
            current = None
            continue
        key, sep, value = line.partition("=")
        if not sep:
            continue
        current[key.strip()] = value.strip()
    if current is not None:
        networks.append(current)
    return networks


def plain_quoted_string(value: str) -> str | None:
    """Return the text of a "..." value, or None for any other form.

    wpa_supplicant also decodes P"..." and hex strings (and hash: for
    passwords). Those are rejected rather than compared still encoded, which
    would let an encoding of the real password pass as a different one.
    """
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return value[1:-1]
    return None


def _tokenize_docker_env(env_part: str) -> list[str]:
    tokens: list[str] = []
    current: list[str] = []
    i = 0
    n = len(env_part)
    in_single = False
    in_double = False
    while i < n:
        ch = env_part[i]
        if in_single:
            current.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            current.append(ch)
            if ch == chr(92):
                if i + 1 < n:
                    current.append(env_part[i + 1])
                    i += 2
                    continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            current.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            current.append(ch)
            i += 1
            continue
        if ch == chr(92):
            if i + 1 < n:
                current.append(env_part[i + 1])
                i += 2
                continue
            current.append(ch)
            i += 1
            continue
        if ch.isspace():
            if current:
                tokens.append("".join(current))
                current = []
            i += 1
            continue
        current.append(ch)
        i += 1
    if current:
        tokens.append("".join(current))
    return tokens


def parse_dockerfile_env(dockerfile_text: str) -> set[str]:
    """Parse active ENV instructions from a Dockerfile and return declared variable names."""
    env_vars: set[str] = set()
    accumulated = ""
    is_env = False
    continuing = False

    def finalize() -> None:
        nonlocal accumulated, is_env
        if is_env and accumulated:
            cleaned = accumulated.rstrip()
            if cleaned.endswith(chr(92)):
                cleaned = cleaned[:-1]
            cleaned = cleaned.strip()
            cleaned_parts = cleaned.split(None, 1)
            if cleaned_parts and cleaned_parts[0].upper() == "ENV":
                env_part = cleaned_parts[1].strip() if len(cleaned_parts) > 1 else ""
                if env_part:
                    tokens = _tokenize_docker_env(env_part)
                    first_token = tokens[0] if tokens else ""
                    if "=" in first_token:
                        for token in tokens:
                            if "=" in token:
                                var_name = token.split("=", 1)[0].strip()
                                var_name = var_name.strip(chr(39) + chr(34))
                                if var_name:
                                    env_vars.add(var_name)
                    else:
                        name = first_token.strip(chr(39) + chr(34))
                        if name:
                            env_vars.add(name)
        accumulated = ""
        is_env = False

    for raw in dockerfile_text.splitlines():
        stripped_trail = raw.rstrip()
        stripped = raw.strip()

        if not stripped:
            finalize()
            continuing = False
            accumulated = ""
            is_env = False
            continue

        if stripped.startswith("#"):
            if continuing:
                # Docker strips comment lines before joining continuations, so
                # a comment inside a continued instruction is ignored and the
                # following line still belongs to that instruction.
                continue
            finalize()
            continuing = False
            accumulated = ""
            is_env = False
            continue

        if continuing:
            acc_rstripped = accumulated.rstrip()
            if acc_rstripped.endswith(chr(92)):
                accumulated = acc_rstripped[:-1]
            accumulated += raw
            continuing = stripped_trail.endswith(chr(92))
            if not continuing:
                finalize()
            continue

        if accumulated:
            finalize()

        stripped_parts = stripped.split(None, 1)
        if stripped_parts and stripped_parts[0].upper() == "ENV":
            is_env = True
        else:
            is_env = False
        accumulated = raw
        continuing = stripped_trail.endswith(chr(92))

        if not continuing:
            finalize()
            accumulated = ""
            is_env = False
            continuing = False

    if accumulated:
        finalize()

    return env_vars

def main() -> int:
    c = Checker()

    # ------------------------------------------------------------------
    # Required delivery files
    # ------------------------------------------------------------------
    required = [
        ROOT / "README.md",
        ROOT / "topology" / "topology.md",
        ROOT / "topology" / "gns3-build-steps.md",
        ROOT / "tests" / "test-plan.md",
        ROOT / "report" / "report-outline.md",
        RADIUS / "docker-compose.yml",
        RADIUS / "clients.conf",
        RADIUS / "users",
        RADIUS / "secrets.env",
        RADIUS / "mosquitto.conf",
        RADIUS / "mosquitto_passwd",
        RADIUS / "setup-server-bridge.sh",
        SENSOR / "Dockerfile",
        SENSOR / "sensor.py",
        SENSOR / "entrypoint.sh",
        SENSOR / "udhcpc.script",
        CLIENTS / "Dockerfile",
        CLIENTS / "entrypoint.sh",
        CLIENTS / "udhcpc.script",
        CLIENTS / "wpa_supplicant-wrongpass.conf",
    ]
    for path in required:
        c.check(path.exists(), f"required file exists: {path.relative_to(ROOT)}")
    for name in ("R1", "R2", "SW1", "SW2", "SW3"):
        c.check((CONFIGS / f"{name}.cfg").exists(), f"required config exists: configs/{name}.cfg")

    if c.failed:
        # Avoid a cascade of confusing parse errors when files are missing.
        return c.summary()

    cfg = {name: read(CONFIGS / f"{name}.cfg") for name in ("R1", "R2", "SW1", "SW2", "SW3")}
    clients_conf = read(RADIUS / "clients.conf")
    users = parse_users(RADIUS / "users")
    env = parse_env(RADIUS / "secrets.env")
    compose = read(RADIUS / "docker-compose.yml")
    mosquitto = read(RADIUS / "mosquitto.conf")
    topology = read(ROOT / "topology" / "topology.md")

    # ------------------------------------------------------------------
    # Basic structure and hostnames
    # ------------------------------------------------------------------
    for name, text in cfg.items():
        c.check(re.search(rf"^hostname {name}$", text, re.M) is not None, f"{name}: hostname is {name}")
        c.check(text.rstrip().endswith("end"), f"{name}: config ends with 'end'")
        c.check("enable secret " in text, f"{name}: enable secret configured")

    # ------------------------------------------------------------------
    # VLAN database on every switch
    # ------------------------------------------------------------------
    switch_ifaces: dict[str, dict[str, list[str]]] = {}
    switch_vlans: dict[str, dict[int, str]] = {}
    for sw in SWITCHES:
        text = cfg[sw]
        switch_ifaces[sw] = parse_blocks(text, re.compile(r"^interface\s+(\S+)$"))
        vlan_blocks = parse_blocks(text, re.compile(r"^vlan\s+(\d+)$"))
        found: dict[int, str] = {}
        for vid, lines in vlan_blocks.items():
            match = re.search(r"^name\s+(\S+)$", "\n".join(lines), re.M)
            found[int(vid)] = match.group(1) if match else ""
        switch_vlans[sw] = found
        for vid, name in EXPECTED_VLANS.items():
            c.check(found.get(vid) == name, f"{sw}: VLAN {vid} exists and is named {name}")
        c.check("spanning-tree mode rapid-pvst" in text, f"{sw}: rapid-pvst enabled")

    # ------------------------------------------------------------------
    # Trunks and access ports
    # ------------------------------------------------------------------
    configured_trunks: dict[str, set[str]] = {}
    configured_access: dict[tuple[str, str], int] = {}
    for sw in SWITCHES:
        trunks: set[str] = set()
        for iface, lines in switch_ifaces[sw].items():
            block = "\n".join(lines)
            if re.search(r"^switchport mode trunk$", block, re.M):
                trunks.add(iface)
                allowed_match = re.search(r"^switchport trunk allowed vlan (.+)$", block, re.M)
                c.check(allowed_match is not None, f"{sw} {iface}: trunk has explicit allowed VLAN list")
                if allowed_match:
                    allowed = parse_vlan_list(allowed_match.group(1))
                    c.check(
                        allowed == TRUNK_VLANS,
                        f"{sw} {iface}: trunk allowed VLANs are exactly {sorted(TRUNK_VLANS)}",
                    )
            access_match = re.search(r"^switchport access vlan (\d+)$", block, re.M)
            if access_match:
                configured_access[(sw, iface)] = int(access_match.group(1))
        configured_trunks[sw] = trunks
        c.check(
            trunks == EXPECTED_TRUNKS[sw],
            f"{sw}: trunk ports are exactly {sorted(EXPECTED_TRUNKS[sw])}",
        )

    c.check(
        set(configured_access) == set(EXPECTED_ACCESS),
        "access-port map has exactly the expected ports and no extra access ports",
    )

    for (sw, iface), (vlan, node) in EXPECTED_ACCESS.items():
        lines = switch_ifaces[sw].get(iface, [])
        block = "\n".join(lines)
        c.check(bool(lines), f"{sw} {iface}: interface is configured")
        c.check(
            configured_access.get((sw, iface)) == vlan,
            f"{sw} {iface}: access VLAN is {vlan}",
        )
        c.check(
            re.search(r"^switchport mode access$", block, re.M) is not None,
            f"{sw} {iface}: switchport mode access",
        )
        c.check(node in block, f"{sw} {iface}: description identifies {node}")
        if vlan in (10, 20, 30):
            c.check(
                re.search(r"^authentication port-control auto$", block, re.M) is not None,
                f"{sw} {iface}: authentication port-control auto",
            )
            c.check(
                re.search(r"^dot1x pae authenticator$", block, re.M) is not None,
                f"{sw} {iface}: dot1x pae authenticator",
            )
            c.check(
                re.search(r"^authentication order dot1x$", block, re.M) is not None,
                f"{sw} {iface}: 802.1X is first authentication method",
            )
            c.check(
                "authentication event fail action authorize vlan 30" in block,
                f"{sw} {iface}: failed auth falls back to VLAN 30",
            )
            c.check(
                "authentication event server dead action authorize vlan 30" in block,
                f"{sw} {iface}: dead RADIUS server falls back to VLAN 30",
            )
            c.check(
                "authentication event no-response action authorize vlan 30" in block,
                f"{sw} {iface}: supplicant no-response falls back to VLAN 30",
            )
            c.check(
                "mab" not in [line.strip() for line in lines],
                f"{sw} {iface}: user port is not MAB-only",
            )
        else:
            # IOSvL2 accepts "mab" but never creates an authentication session,
            # so the shipped configs pin the sensor MAC with port security.
            sensor_mac = SENSOR_PORTS.get(iface)
            c.check(
                sensor_mac is not None and f"switchport port-security mac-address {sensor_mac}" in block,
                f"{sw} {iface}: port security pins sensor MAC {sensor_mac}",
            )
            c.check(
                re.search(r"^switchport port-security maximum 1$", block, re.M) is not None,
                f"{sw} {iface}: port security allows one MAC",
            )
            c.check(
                re.search(r"^switchport port-security violation restrict$", block, re.M) is not None,
                f"{sw} {iface}: port security restricts unknown MACs",
            )
            c.check(
                "authentication event fail action authorize vlan 30" not in block,
                f"{sw} {iface}: failed IoT auth is not moved to guest VLAN",
            )

    # Spanning tree root only on SW1.
    c.check(
        "spanning-tree vlan 10,20,30,40,99 root primary" in cfg["SW1"],
        "SW1: spanning-tree root primary for all VLANs",
    )
    for sw in ("SW2", "SW3"):
        c.check("root primary" not in cfg[sw], f"{sw}: does not claim spanning-tree root")

    # ------------------------------------------------------------------
    # Management SVIs and default gateways
    # ------------------------------------------------------------------
    for sw, ip in MGMT_IPS.items():
        block = block_text(switch_ifaces[sw], "Vlan99")
        c.check(re.search(rf"^ip address {re.escape(ip)} 255\.255\.255\.0$", block, re.M) is not None,
                f"{sw}: Vlan99 address is {ip}")
        c.check("ip default-gateway 192.168.99.1" in cfg[sw], f"{sw}: default gateway is 192.168.99.1")

    # ------------------------------------------------------------------
    # R1 addressing, subinterfaces, ACL application, NAT, DHCP
    # ------------------------------------------------------------------
    r1_iface_re = re.compile(r"^interface\s+(\S+)$")
    r1_ifaces = parse_blocks(cfg["R1"], r1_iface_re, merge_duplicates=True)
    r1_dupe_ifaces = find_duplicate_blocks(cfg["R1"], r1_iface_re)
    c.check(
        not r1_dupe_ifaces,
        f"R1: no duplicate interface stanzas (found {sorted(set(r1_dupe_ifaces)) or 'none'})",
    )
    expected_r1 = {
        "GigabitEthernet0/0.10": ("192.168.10.1", "255.255.255.0", 10, "STAFF_IN"),
        "GigabitEthernet0/0.20": ("192.168.20.1", "255.255.255.0", 20, "STUDENT_IN"),
        "GigabitEthernet0/0.30": ("192.168.30.1", "255.255.255.0", 30, "GUEST_IN"),
        "GigabitEthernet0/0.40": ("192.168.40.1", "255.255.255.0", 40, "IOT_IN"),
        "GigabitEthernet0/0.99": ("192.168.99.1", "255.255.255.0", 99, "MGMT_IN"),
        "GigabitEthernet0/1": ("192.168.50.1", "255.255.255.0", None, None),
        "GigabitEthernet0/2": ("10.0.0.1", "255.255.255.252", None, None),
    }
    for iface, (ip, mask, vlan, acl) in expected_r1.items():
        lines = r1_ifaces.get(iface, [])
        block = block_text(r1_ifaces, iface)
        c.check(
            re.search(rf"^ip address {re.escape(ip)} {re.escape(mask)}$", block, re.M) is not None,
            f"R1 {iface}: address is {ip}/{mask}",
        )
        if vlan is not None:
            c.check(
                re.search(rf"^encapsulation dot1Q {vlan}$", block, re.M) is not None,
                f"R1 {iface}: encapsulation dot1Q {vlan}",
            )
            c.check(
                re.search(rf"^ip access-group {acl} in$", block, re.M) is not None,
                f"R1 {iface}: {acl} applied inbound",
            )
        if vlan in (10, 20, 30, 40):
            c.check(has_command(lines, "ip", "nat", "inside"), f"R1 {iface}: NAT inside")
            c.check(not has_command(lines, "ip", "nat", "outside"), f"R1 {iface}: not NAT outside")
        if vlan == 99:
            c.check(not has_command(lines, "ip", "nat", "inside"), f"R1 {iface}: MGMT is not NAT inside")
            c.check(not has_command(lines, "ip", "nat", "outside"), f"R1 {iface}: MGMT is not NAT outside")
        if iface == "GigabitEthernet0/2":
            c.check(has_command(lines, "ip", "nat", "outside"), f"R1 {iface}: NAT outside")
            c.check(not has_command(lines, "ip", "nat", "inside"), f"R1 {iface}: WAN interface is not NAT inside")
        if iface == "GigabitEthernet0/1":
            c.check(not has_command(lines, "ip", "nat", "inside"), "R1 server interface is not NATed")
            c.check(not has_command(lines, "ip", "nat", "outside"), "R1 server interface is not NAT outside")

    c.check("ip route 0.0.0.0 0.0.0.0 10.0.0.2" in cfg["R1"], "R1: default route via R2")
    c.check(
        "ip nat inside source list NAT_INSIDE interface GigabitEthernet0/2 overload" in cfg["R1"],
        "R1: PAT overload on the R2 link",
    )
    nat_block = block_text(parse_blocks(cfg["R1"], re.compile(r"^ip access-list standard (\S+)$")), "NAT_INSIDE")
    for vlan in (10, 20, 30, 40):
        c.check(
            f"permit 192.168.{vlan}.0 0.0.0.255" in nat_block,
            f"R1: NAT ACL includes VLAN {vlan} subnet",
        )
    c.check("permit 192.168.50.0 0.0.0.255" not in nat_block, "R1: server subnet is not NATed")
    c.check("permit 192.168.99.0 0.0.0.255" not in nat_block, "R1: MGMT subnet is not NATed")

    for vlan in (10, 20, 30, 40):
        c.check(
            f"ip dhcp excluded-address 192.168.{vlan}.1 192.168.{vlan}.20" in cfg["R1"],
            f"R1: DHCP excludes .1-.20 for VLAN {vlan}",
        )
        c.check(
            f"network 192.168.{vlan}.0 255.255.255.0" in cfg["R1"],
            f"R1: DHCP pool exists for VLAN {vlan}",
        )
        c.check(
            f"default-router 192.168.{vlan}.1" in cfg["R1"],
            f"R1: DHCP default router for VLAN {vlan}",
        )
    c.check("service dhcp" in cfg["R1"], "R1: DHCP service enabled")

    # ------------------------------------------------------------------
    # ACL definitions and references
    # ------------------------------------------------------------------
    acl_blocks = parse_blocks(cfg["R1"], re.compile(r"^ip access-list extended (\S+)$"))
    defined_acls = set(acl_blocks)
    c.check(defined_acls == EXPECTED_ACLS, "R1: exactly the five required named extended ACLs exist")
    for acl, lines in acl_blocks.items():
        meaningful = [line for line in lines if line and not line.startswith("remark")]
        c.check(
            meaningful and meaningful[-1] == "deny ip any any log",
            f"R1: ACL {acl} ends with 'deny ip any any log'",
        )
    c.check("permit ip any any" in acl_blocks.get("STAFF_IN", []), "R1: STAFF_IN permits all traffic")
    for acl in ("STUDENT_IN", "GUEST_IN", "IOT_IN", "MGMT_IN"):
        c.check(
            "permit ip any any" not in acl_blocks.get(acl, []),
            f"R1: ACL {acl} does not contain a blanket permit",
        )
    c.check(
        any("deny ip any 192.168.0.0 0.0.255.255" == line for line in acl_blocks.get("STUDENT_IN", [])),
        "R1: STUDENT_IN denies all 192.168/16 destinations before Internet permits",
    )
    c.check(
        any("deny ip any 192.168.0.0 0.0.255.255" == line for line in acl_blocks.get("GUEST_IN", [])),
        "R1: GUEST_IN denies all 192.168/16 destinations",
    )
    for acl in ("STUDENT_IN", "GUEST_IN"):
        joined = "\n".join(acl_blocks.get(acl, []))
        for needle, label in (
            ("permit udp any any eq domain", "DNS/UDP"),
            ("permit tcp any any eq domain", "DNS/TCP"),
            ("permit tcp any any eq www", "HTTP"),
            ("permit tcp any any eq 443", "HTTPS"),
            ("permit tcp any any established", "established return traffic"),
        ):
            c.check(needle in joined, f"R1: {acl} permits {label}")
    iot_joined = "\n".join(acl_blocks.get("IOT_IN", []))
    c.check("permit tcp any host 192.168.50.20 eq 1883" in iot_joined, "R1: IOT_IN permits MQTT to .20:1883")
    c.check("permit udp any eq bootpc any eq bootps" in iot_joined, "R1: IOT_IN permits DHCP")
    mgmt_joined = "\n".join(acl_blocks.get("MGMT_IN", []))
    c.check("host 192.168.50.10 eq 1812" in mgmt_joined, "R1: MGMT_IN permits RADIUS auth 1812")
    c.check("host 192.168.50.10 eq 1813" in mgmt_joined, "R1: MGMT_IN permits RADIUS accounting 1813")
    c.check("192.168.99.0 0.0.0.255" in mgmt_joined, "R1: MGMT_IN is scoped to the MGMT subnet")

    # Every ACL referenced in an interface must exist.
    referenced = set()
    for iface, lines in r1_ifaces.items():
        for line in lines:
            match = re.match(r"^ip access-group (\S+) (in|out)$", line)
            if match:
                referenced.add(match.group(1))
    c.check(referenced <= defined_acls, "R1: every referenced ACL is defined")
    c.check(referenced == EXPECTED_ACLS, "R1: all five ACLs are actually applied")

    # ------------------------------------------------------------------
    # Unique IPs and no overlapping subnets
    # ------------------------------------------------------------------
    ip_owner: dict[str, list[str]] = defaultdict(list)
    networks: list[tuple[ipaddress._BaseNetwork, str]] = []  # type: ignore[attr-defined]
    for name, text in cfg.items():
        for match in re.finditer(
            r"^\s*ip address (\d{1,3}(?:\.\d{1,3}){3}) (\d{1,3}(?:\.\d{1,3}){3})\s*$",
            text,
            re.M,
        ):
            ip, mask = match.group(1), match.group(2)
            ip_owner[ip].append(name)
            try:
                iface = ipaddress.ip_interface(f"{ip}/{mask}")
                networks.append((iface.network, f"{name}:{ip}"))
            except ValueError:
                c.check(False, f"{name}: invalid IP/mask {ip}/{mask}")
    duplicates = {ip: owners for ip, owners in ip_owner.items() if len(owners) > 1}
    c.check(not duplicates, f"no duplicate IP addresses (found {duplicates or 'none'})")
    overlaps: list[str] = []
    for idx, (net_a, owner_a) in enumerate(networks):
        for net_b, owner_b in networks[idx + 1:]:
            # Multiple interfaces on the same subnet are intentional (VLAN 99,
            # the /30 link). Only a partial overlap is a design error.
            if net_a.overlaps(net_b) and net_a != net_b:
                overlaps.append(f"{owner_a} {net_a} <-> {owner_b} {net_b}")
    c.check(not overlaps, f"no partially overlapping subnets (found {overlaps or 'none'})")

    # ------------------------------------------------------------------
    # R2
    # ------------------------------------------------------------------
    r2_ifaces = parse_blocks(cfg["R2"], re.compile(r"^interface\s+(\S+)$"))
    c.check("ip address 8.8.8.8 255.255.255.255" in block_text(r2_ifaces, "Loopback0"),
            "R2: loopback 8.8.8.8/32")
    c.check("ip address 10.0.0.2 255.255.255.252" in block_text(r2_ifaces, "GigabitEthernet0/0"),
            "R2: link address 10.0.0.2/30")
    c.check("ip route 192.168.0.0 255.255.0.0 10.0.0.1" in cfg["R2"],
            "R2: return route for 192.168.0.0/16")

    # ------------------------------------------------------------------
    # RADIUS: switch clients, shared secret, users, reply attributes
    # ------------------------------------------------------------------
    c.check("ip radius source-interface Vlan99" in cfg["SW1"], "SW1: RADIUS source interface is Vlan99")
    for sw in SWITCHES:
        text = cfg[sw]
        c.check("aaa new-model" in text, f"{sw}: aaa new-model")
        c.check("radius server RADIUS-1" in text, f"{sw}: radius server RADIUS-1")
        c.check("address ipv4 192.168.50.10 auth-port 1812 acct-port 1813" in text,
                f"{sw}: RADIUS server address/ports")
        c.check("aaa group server radius CAMPUS-RADIUS" in text,
                f"{sw}: named RADIUS server group CAMPUS-RADIUS")
        c.check("server name RADIUS-1" in text,
                f"{sw}: RADIUS-1 is a member of the server group")
        c.check("aaa authentication dot1x default group CAMPUS-RADIUS" in text,
                f"{sw}: dot1x authentication uses RADIUS")
        c.check("aaa authorization network default group CAMPUS-RADIUS" in text,
                f"{sw}: network authorization uses RADIUS (needed for dynamic VLAN)")
        c.check("aaa accounting dot1x default start-stop group CAMPUS-RADIUS" in text,
                f"{sw}: dot1x accounting uses RADIUS")
        c.check("dot1x system-auth-control" in text, f"{sw}: dot1x system-auth-control")
        c.check("ip radius source-interface Vlan99" in text, f"{sw}: RADIUS source interface is Vlan99")
        if sw in ("SW2", "SW3"):
            c.check("radius-server dead-criteria time 10 tries 2" in text,
                    f"{sw}: RADIUS dead detection tuned so T10 fallback triggers quickly")

    keys: dict[str, str] = {}
    for sw in SWITCHES:
        match = re.search(r"^\s*key 0 (\S+)$", cfg[sw], re.M)
        c.check(match is not None, f"{sw}: RADIUS key configured")
        if match:
            keys[sw] = match.group(1)
    c.check(len(set(keys.values())) == 1, "all switches use the same RADIUS key")
    # A missing password key must not silently skip the comparisons below.
    for key in ("STAFF1_PASSWORD", "STAFF2_PASSWORD", "STAFF3_PASSWORD",
                "STUDENT1_PASSWORD", "STUDENT2_PASSWORD", "STUDENT3_PASSWORD",
                "GUEST1_PASSWORD"):
        c.check(bool(env.get(key)), f"secrets.env defines {key}")

    secret_env = env.get("RADIUS_SECRET")
    c.check(secret_env is not None, "secrets.env defines RADIUS_SECRET")
    if secret_env:
        c.check(set(keys.values()) == {secret_env}, "switch RADIUS keys match secrets.env RADIUS_SECRET")
        c.check(secret_env != "", "RADIUS_SECRET is not empty")

    # Likewise, a missing DEVICE_ENABLE_CODE must not silently skip the
    # comparison with every Cisco enable/admin secret below.
    enable_code = env.get("DEVICE_ENABLE_CODE")
    c.check(bool(enable_code), "secrets.env defines DEVICE_ENABLE_CODE")
    for name, text in cfg.items():
        # Check every matching directive, so a matching first secret cannot
        # hide a later duplicate with a different value.
        enable_secrets = re.findall(r"^enable secret (\S+)$", text, re.M)
        c.check(
            bool(enable_secrets) and all(secret == enable_code for secret in enable_secrets),
            f"{name}: enable secret matches secrets.env DEVICE_ENABLE_CODE",
        )
        admin_secrets = re.findall(r"^username admin(?:[^\S\n]+\S+)*[^\S\n]+secret (\S+)$", text, re.M)
        c.check(
            bool(admin_secrets) and all(secret == enable_code for secret in admin_secrets),
            f"{name}: username admin secret matches secrets.env DEVICE_ENABLE_CODE",
        )

    client_secrets = re.findall(r"^\s*secret\s*=\s*(\S+)$", clients_conf, re.M)
    c.check(client_secrets and len(set(client_secrets)) == 1, "clients.conf uses one shared secret")
    if client_secrets and secret_env:
        c.check(client_secrets[0] == secret_env, "clients.conf secret matches secrets.env")
        c.check(set(keys.values()) == {client_secrets[0]}, "switch keys match clients.conf")
    for ip in MGMT_IPS.values():
        c.check(f"ipaddr       = {ip}" in clients_conf, f"clients.conf has a client for {ip}")

    for name, (vlan, password_key) in EXPECTED_USERS.items():
        password = env.get(password_key) if password_key else None
        c.check(name in users, f"users file contains {name}")
        if name not in users:
            continue
        attributes = users[name]
        c.check(
            re.search(r"Tunnel-Type\s*=\s*VLAN", attributes) is not None,
            f"users: {name} has Tunnel-Type VLAN",
        )
        c.check(
            re.search(r"Tunnel-Medium-Type\s*=\s*IEEE-802", attributes) is not None,
            f"users: {name} has Tunnel-Medium-Type IEEE-802",
        )
        match = re.search(r"Tunnel-Private-Group-Id\s*=\s*\"?(\d+)\"?", attributes)
        c.check(match is not None and match.group(1) == vlan,
                f"users: {name} maps to VLAN {vlan}")
        if password:
            match = re.search(r'Cleartext-Password\s*:=\s*"([^"]*)"', attributes)
            c.check(match is not None and match.group(1) == password,
                    f"users: {name} password matches the design")

    for env_key, mac in SENSOR_MAC_ENV.items():
        c.check(env.get(env_key) == mac, f"secrets.env {env_key} is {mac}")
        c.check(mac in users, f"users file contains sensor MAC {mac}")

    # ------------------------------------------------------------------
    # Supplicant profiles
    # ------------------------------------------------------------------
    for name, (vlan, password_key) in EXPECTED_USERS.items():
        password = env.get(password_key) if password_key else None
        if password is None:
            continue
        path = CLIENTS / f"wpa_supplicant-{name}.conf"
        c.check(path.exists(), f"supplicant config exists for {name}")
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        c.check(f'identity="{name}"' in text, f"supplicant {name}: identity is correct")
        c.check(f'password="{password}"' in text, f"supplicant {name}: password matches users file")
        c.check("key_mgmt=IEEE8021X" in text, f"supplicant {name}: IEEE8021X key management")
        c.check("eap=MD5" in text, f"supplicant {name}: EAP-MD5 selected (no certificates needed)")
        c.check("ca_cert" not in text, f"supplicant {name}: no CA certificate required")

    # T09 depends on the wrong-password profile naming a real user whose
    # password does NOT match; otherwise the "reject -> guest VLAN 30" test
    # either authenticates normally or fails for the wrong reason.
    # All checks run on the profile's single network block, using only its
    # active assignments: a second block or a commented-out line must not be
    # able to supply a field the block wpa_supplicant uses is missing.
    wrong_networks = parse_supplicant_networks(
        read(CLIENTS / "wpa_supplicant-wrongpass.conf"))
    c.check(len(wrong_networks) == 1,
            f"supplicant wrongpass: exactly one network block (found {len(wrong_networks)})")
    wrong_net = wrong_networks[0] if len(wrong_networks) == 1 else {}
    wrong_user = plain_quoted_string(wrong_net.get("identity", ""))
    wrong_password = plain_quoted_string(wrong_net.get("password", ""))
    real_key = EXPECTED_USERS.get(wrong_user, (None, None))[1] if wrong_user else None
    c.check(real_key is not None,
            f"supplicant wrongpass: identity {wrong_user!r} is a known 802.1X user")
    c.check(bool(wrong_password), "supplicant wrongpass: a plain quoted password is configured")
    if real_key and wrong_password:
        c.check(wrong_password != env.get(real_key),
                f"supplicant wrongpass: password differs from {wrong_user}'s real password")
    c.check(wrong_net.get("key_mgmt") == "IEEE8021X" and wrong_net.get("eap") == "MD5",
            "supplicant wrongpass: same IEEE8021X/EAP-MD5 method as the real profiles")
    # A disabled network is never tried, so T09 would send no password at all.
    c.check(wrong_net.get("disabled", "0") == "0",
            "supplicant wrongpass: network block is not disabled")

    # ------------------------------------------------------------------
    # Docker server segment and sensor
    # ------------------------------------------------------------------
    c.check("freeradius/freeradius-server" in compose, "compose: FreeRADIUS image")
    c.check("eclipse-mosquitto" in compose, "compose: Mosquitto image")
    c.check("driver: macvlan" in compose, "compose: server segment uses macvlan")
    c.check("192.168.50.10" in compose, "compose: RADIUS container address .10")
    c.check("192.168.50.20" in compose, "compose: MQTT container address .20")
    c.check("gateway: 192.168.50.1" in compose, "compose: gateway is R1 .1")
    c.check("listener 1883 0.0.0.0" in mosquitto, "mosquitto: listener on 1883")
    # Only an active directive counts: a commented-out `allow_anonymous false`
    # next to an active `allow_anonymous true` would otherwise pass.
    active_anon = re.findall(
        r"^\s*allow_anonymous\s+(\S+)", mosquitto, re.M
    )
    c.check(bool(active_anon) and active_anon[-1] == "false",
            "mosquitto: anonymous access disabled by the active directive")
    active_pw = re.findall(
        r"^\s*password_file\s+(\S+)", mosquitto, re.M
    )
    c.check(bool(active_pw) and active_pw[-1] ==
            "/mosquitto/config/mosquitto_passwd",
            "mosquitto: password file set by the active directive")

    # Check the active mount under the mqtt service, not a commented-out line.
    mqtt_block = []
    in_mqtt = False
    for line in compose.splitlines():
        service = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if service:
            in_mqtt = service.group(1) == "mqtt"
        elif in_mqtt and not line.lstrip().startswith("#"):
            mqtt_block.append(line)
    active_mounts = re.findall(
        r"^\s*-\s+(\S+:\S+:\S+)", "\n".join(mqtt_block), re.M
    )
    c.check(any("mosquitto_passwd:/mosquitto/config/mosquitto_passwd:ro" in m
                for m in active_mounts),
            "compose: broker password file mounted read-only in mqtt service")
    c.check(env.get("RADIUS_IP") == "192.168.50.10", "secrets.env RADIUS_IP matches compose")
    c.check(env.get("MQTT_IP") == "192.168.50.20", "secrets.env MQTT_IP matches compose")
    sensor_py = read(SENSOR / "sensor.py")
    for needle, label in (
        ('"id": SENSOR_ID', "JSON id field"),
        ('"type": SENSOR_TYPE', "JSON type field"),
        ('"value": value', "JSON value field"),
        ('"timestamp"', "JSON timestamp field"),
        ("MQTT_BROKER", "broker environment variable"),
        ("campus/iot/", "MQTT topic prefix"),
    ):
        c.check(needle in sensor_py, f"sensor: {label}")
    c.check("PUBLISH_INTERVAL" in sensor_py, "sensor: publish interval is configurable")
    c.check("5" in str(sensor_py), "sensor: default interval references 5 seconds")
    
    # Check sensor Dockerfile has required ENV variables
    sensor_dockerfile = read(SENSOR / "Dockerfile")
    sensor_env_vars = parse_dockerfile_env(sensor_dockerfile)
    for var, label in (
        ("MQTT_BROKER", "MQTT_BROKER env var"),
        ("MQTT_PORT", "MQTT_PORT env var"),
        ("MQTT_USERNAME", "MQTT_USERNAME env var"),
        ("MQTT_PASSWORD", "MQTT_PASSWORD env var"),
        ("PUBLISH_INTERVAL", "PUBLISH_INTERVAL env var"),
        ("SENSOR_DHCP", "SENSOR_DHCP env var"),
    ):
        c.check(var in sensor_env_vars, f"sensor Dockerfile: {label}")
    # The Dockerfile defaults must match the sensor.py fallbacks; the README
    # warns these must be changed together when rotating the MQTT password.
    for var in ("MQTT_BROKER", "MQTT_PORT", "MQTT_USERNAME", "MQTT_PASSWORD", "PUBLISH_INTERVAL"):
        df_match = re.search(rf"(?:^ENV\s+|^\s+){re.escape(var)}=([^\s\\]+)", sensor_dockerfile, re.M)
        py_match = re.search(rf"""os\.getenv\("{re.escape(var)}",\s*"([^"]+)"\)""", sensor_py)
        c.check(
            df_match is not None and py_match is not None and df_match.group(1) == py_match.group(1),
            f"sensor: Dockerfile {var} default matches sensor.py default",
        )
    # The broker hash must accept the credentials the sensor actually sends,
    # otherwise T16 fails with "not authorised" after a one-sided rotation.
    sensor_defaults = {}
    for var in ("MQTT_USERNAME", "MQTT_PASSWORD"):
        match = re.search(rf"(?:^ENV\s+|^\s+){re.escape(var)}=([^\s\\]+)", sensor_dockerfile, re.M)
        sensor_defaults[var] = match.group(1) if match else None
    broker_users = parse_mosquitto_passwd(read(RADIUS / "mosquitto_passwd"))
    mqtt_user = sensor_defaults["MQTT_USERNAME"]
    mqtt_password = sensor_defaults["MQTT_PASSWORD"]
    c.check(mqtt_user is not None and mqtt_user in broker_users,
            f"mosquitto_passwd: has an entry for sensor MQTT_USERNAME {mqtt_user!r}")
    if mqtt_user in broker_users and mqtt_password is not None:
        try:
            matches = mosquitto_password_matches(broker_users[mqtt_user], mqtt_password)
            detail = ""
        except ValueError as exc:
            matches = False
            detail = f" ({exc})"
        c.check(matches,
                f"mosquitto_passwd: {mqtt_user} hash accepts the sensor Dockerfile MQTT_PASSWORD{detail}")
    client_dockerfile = read(CLIENTS / "Dockerfile")
    client_env_vars = parse_dockerfile_env(client_dockerfile)
    c.check("WPA_CONF" in client_env_vars, "client Dockerfile: WPA_CONF env var")
    c.check("CLIENT_NAME" in client_env_vars, "client Dockerfile: CLIENT_NAME env var")

    # ------------------------------------------------------------------
    # Documentation sanity
    # ------------------------------------------------------------------
    c.check("STAFF" in topology and "STUDENT" in topology and "GUEST" in topology and "IOT" in topology,
            "topology.md documents all four user VLANs")
    for port in ("SW2 g0/1", "SW2 Gi1/0", "SW2 Gi1/2", "SW3 Gi0/1", "SW3 Gi0/2", "SW3 Gi1/0"):
        c.check(port in topology, f"topology.md documents port map entry {port}")
    c.check("8.8.8.8" in topology, "topology.md documents the simulated Internet host")

    return c.summary()


if __name__ == "__main__":
    sys.exit(main())
