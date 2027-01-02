"""Tests for the Mosquitto password-hash check in verify_configs.py.

The vectors below were generated with the ``mosquitto_passwd`` shipped in the
``eclipse-mosquitto:2.0`` image the lab pins, for the throwaway password
``test-only-password`` (``-H sha512`` and ``-H sha512-pbkdf2``), so they
exercise the exact on-disk formats that broker loads.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_configs as v  # noqa: E402

PASSWORD = "test-only-password"
SHA512 = (
    "$6$BK8HFxRaFbrVZmdT"
    "$RnpX9k0cBc8D70hlEjI9G5/a3Nm7xwtPzdV/CpJjCQyhc/pHKyJB9WA9U7ZfuegZzjf2sua/msrkjU6h5gt5Xg=="
)
PBKDF2 = (
    "$7$101$uLJFTSe9yza9OrgH"
    "$mTk0TfsTi8UktUfg/8VRTu8xg6yh9cSm/Mon//tgPLw5IgxtwkMOO22UJsPoy6hdPYGggAsUtcXnTSsGCtAcLw=="
)
# Written by mosquitto_passwd 2.1.2 (64-byte salts) for the same password.
# The digests match, but the 2.0 broker drops both entries ("Unable to decode
# password salt"), so the checker must not certify them.
SHA512_64_BYTE_SALT = (
    "$6$lYGheZyCnfqqr66pOmZomyxsZdYtb5ZVPJwZmLO8VHjDp0gaPq81hLfQ3K5z3UASLOYZBUqLfelA6afia8wbHQ=="
    "$adYryhlcIsQAQaC+C8E4FixTf16sXjG/ClKSQOITfsuYQS6beKvKkW8QRz4ezvY63j/AT8dZuMMCpm/j/BCijg=="
)
PBKDF2_64_BYTE_SALT = (
    "$7$1000$9vrA+n85NrchoWGSkw4PVTNCG0FPqfNQSCqIWoePkR1zkSkg5B/oLW06ZPDQrnMmWBOhrgsNf1p1FPiAXPLd4w=="
    "$eHqtc7pns1XiVSFscV2z8FnAa5hfvNqhXmhGO6VBJMDnHDx1ez1a39jpCbVBmLyFGAUJbpqMzSL0pFpBQPrj5Q=="
)
_SALT12 = "uLJFTSe9yza9OrgH"
_HASH64 = PBKDF2.rsplit("$", 1)[1]


@pytest.mark.parametrize("hashed", [SHA512, PBKDF2])
def test_correct_password_matches(hashed: str) -> None:
    assert v.mosquitto_password_matches(hashed, PASSWORD)


@pytest.mark.parametrize("hashed", [SHA512, PBKDF2])
def test_wrong_password_does_not_match(hashed: str) -> None:
    assert not v.mosquitto_password_matches(hashed, PASSWORD + "x")


@pytest.mark.parametrize(
    "hashed",
    [
        "$8$argon2-not-supported$abc$def",
        "plaintext-password",
        "$7$notanumber$AAAA$AAAA",
        "$6$not base64!$AAAA",
        # Lengths the pinned 2.0 broker refuses to load.
        SHA512_64_BYTE_SALT,
        PBKDF2_64_BYTE_SALT,
        f"$7$101${_SALT12}$AAAA",
        # Iteration counts pbkdf2_hmac() cannot take: must be a failed
        # check, not an OverflowError traceback.
        f"$7$2147483648${_SALT12}${_HASH64}",
        f"$7$0${_SALT12}${_HASH64}",
        f"$7$-5${_SALT12}${_HASH64}",
        # int() reads this as 101, the broker's atoi() as 1.
        f"$7$1_01${_SALT12}${_HASH64}",
    ],
)
def test_unsupported_or_malformed_hash_raises(hashed: str) -> None:
    with pytest.raises(ValueError):
        v.mosquitto_password_matches(hashed, PASSWORD)


def test_parse_mosquitto_passwd_skips_comments_and_blanks() -> None:
    text = "# comment\n\nalice:$7$1$a$b\nbob:$6$c$d\n"
    assert v.parse_mosquitto_passwd(text) == {"alice": "$7$1$a$b", "bob": "$6$c$d"}


def test_parse_supplicant_networks_uses_active_lines_per_block() -> None:
    text = (
        "ap_scan=0\n"
        "network={\n"
        "    # key_mgmt=IEEE8021X\n"
        "    key_mgmt=NONE\n"
        '    identity="staff1"\n'
        '    password="wrong"\n'
        "}\n"
        "network={\n"
        "    key_mgmt=IEEE8021X\n"
        "    eap=MD5\n"
        "}\n"
    )
    assert v.parse_supplicant_networks(text) == [
        {"key_mgmt": "NONE", "identity": '"staff1"', "password": '"wrong"'},
        {"key_mgmt": "IEEE8021X", "eap": "MD5"},
    ]


def test_shipped_wrongpass_profile_is_one_8021x_md5_block() -> None:
    nets = v.parse_supplicant_networks(
        (v.CLIENTS / "wpa_supplicant-wrongpass.conf").read_text(encoding="utf-8")
    )
    assert len(nets) == 1
    assert nets[0]["key_mgmt"] == "IEEE8021X" and nets[0]["eap"] == "MD5"
    assert v.plain_quoted_string(nets[0]["identity"]) == "staff1"


def test_parse_supplicant_networks_counts_unclosed_trailing_block() -> None:
    text = "network={\n    eap=MD5\n}\nnetwork={\n    eap=TLS\n"
    assert v.parse_supplicant_networks(text) == [{"eap": "MD5"}, {"eap": "TLS"}]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('password="real" # note', "real"),
        ('password="pa#ss"', "pa#ss"),
        ('password="pa#ss" # note', "pa#ss"),
        # Encoded forms of "real" must not be compared as literal text.
        ('password=P"real"', None),
        ("password=7265616c", None),
    ],
)
def test_supplicant_password_decoding(line: str, expected: str | None) -> None:
    (net,) = v.parse_supplicant_networks(f"network={{\n    {line}\n}}\n")
    assert v.plain_quoted_string(net["password"]) == expected


def test_parse_mosquitto_passwd_trims_both_fields() -> None:
    assert v.parse_mosquitto_passwd("alice : $6$c$d \n") == {"alice": "$6$c$d"}


@pytest.mark.parametrize("prefix", ["", "network={\n    eap=MD5\n}\n"])
def test_parse_supplicant_networks_rejects_spaced_header(prefix: str) -> None:
    nets = v.parse_supplicant_networks(prefix + "network = {\n    eap=MD5\n}\n")
    assert nets == ([{"eap": "MD5"}] if prefix else []) + [{}]


@pytest.mark.parametrize(("value", "rc"), [("0", 0), ("1", 1)])
def test_verifier_rejects_disabled_wrongpass_network(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], value: str, rc: int
) -> None:
    real_read = v.read

    def read(path: Path) -> str:
        text = real_read(path)
        if path.name == "wpa_supplicant-wrongpass.conf":
            text = text.replace("network={", f"network={{\n    disabled={value}")
        return text

    monkeypatch.setattr(v, "read", read)
    assert v.main() == rc
    status = "FAIL" if rc else "PASS"
    assert f"[{status}] supplicant wrongpass: network block is not disabled" in capsys.readouterr().out
