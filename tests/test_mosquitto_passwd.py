"""Tests for the Mosquitto password-hash check in verify_configs.py.

The vectors below were generated with ``mosquitto_passwd`` 2.1.2 for the
throwaway password ``test-only-password`` (``-H sha512`` and
``-H sha512-pbkdf2``), so they exercise the real on-disk formats.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_configs as v  # noqa: E402

PASSWORD = "test-only-password"
SHA512 = (
    "$6$lYGheZyCnfqqr66pOmZomyxsZdYtb5ZVPJwZmLO8VHjDp0gaPq81hLfQ3K5z3UASLOYZBUqLfelA6afia8wbHQ=="
    "$adYryhlcIsQAQaC+C8E4FixTf16sXjG/ClKSQOITfsuYQS6beKvKkW8QRz4ezvY63j/AT8dZuMMCpm/j/BCijg=="
)
PBKDF2 = (
    "$7$1000$9vrA+n85NrchoWGSkw4PVTNCG0FPqfNQSCqIWoePkR1zkSkg5B/oLW06ZPDQrnMmWBOhrgsNf1p1FPiAXPLd4w=="
    "$eHqtc7pns1XiVSFscV2z8FnAa5hfvNqhXmhGO6VBJMDnHDx1ez1a39jpCbVBmLyFGAUJbpqMzSL0pFpBQPrj5Q=="
)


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
    ],
)
def test_unsupported_or_malformed_hash_raises(hashed: str) -> None:
    with pytest.raises(ValueError):
        v.mosquitto_password_matches(hashed, PASSWORD)


def test_parse_mosquitto_passwd_skips_comments_and_blanks() -> None:
    text = "# comment\n\nalice:$7$1$a$b\nbob:$6$c$d\n"
    assert v.parse_mosquitto_passwd(text) == {"alice": "$7$1$a$b", "bob": "$6$c$d"}
