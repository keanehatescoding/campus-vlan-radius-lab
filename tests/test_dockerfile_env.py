"""Regression tests for Dockerfile ENV instruction parsing edge cases.

Docker removes comment lines before joining continued instructions, so a
comment between the lines of a continued ``ENV`` must not terminate it.

Also covers case-insensitive ENV keyword handling (Dockerfile instructions
are case-insensitive per the spec).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_configs as v


def test_comment_between_continued_env_lines_is_ignored() -> None:
    dockerfile = (
        "FROM python:3.12-alpine\n"
        "ENV MQTT_BROKER=192.168.50.20 \\\n"
        "    # the broker listens on the standard port\n"
        "    MQTT_PORT=1883 \\\n"
        "    PUBLISH_INTERVAL=5\n"
    )
    assert v.parse_dockerfile_env(dockerfile) == {
        "MQTT_BROKER",
        "MQTT_PORT",
        "PUBLISH_INTERVAL",
    }


def test_indented_comment_between_continued_env_lines_is_ignored() -> None:
    dockerfile = (
        "ENV A=1 \\\n"
        "    # an indented comment\n"
        "    B=2\n"
    )
    assert v.parse_dockerfile_env(dockerfile) == {"A", "B"}


def test_comment_after_continued_env_still_ends_the_instruction() -> None:
    """A comment after a completed instruction keeps the normal reset."""
    dockerfile = (
        "ENV A=1\n"
        "# this comment does not declare a variable\n"
        "ENV B=2\n"
    )
    assert v.parse_dockerfile_env(dockerfile) == {"A", "B"}


def test_comment_in_continued_non_env_instruction_does_not_hide_env() -> None:
    dockerfile = (
        "RUN echo a \\\n"
        "    # just a shell comment\n"
        "    b\n"
        "ENV A=1\n"
    )
    assert v.parse_dockerfile_env(dockerfile) == {"A"}


def test_env_keyword_cases() -> None:
    """Lowercase, mixed-case and uppercase keywords are all detected."""
    cases = {
        "env": "env CASE_LOWER=1",
        "Env": "Env CASE_MIXED=1",
        "ENV": "ENV CASE_UPPER=1",
    }
    for keyword, instruction in cases.items():
        names = v.parse_dockerfile_env("FROM alpine\n" + instruction + "\n")
        expected = instruction.split()[1].split("=", 1)[0]
        assert names == {expected}, f"{keyword} instruction was not parsed: {names}"


def test_env_multiline_keyword_cases() -> None:
    """Every casing also works for a continued (multiline) ENV instruction."""
    cases = {
        "env": ("envLOWER_A", "envLOWER_B"),
        "Env": ("EnvMIXED_A", "EnvMIXED_B"),
        "ENV": ("ENVUPPER_A", "ENVUPPER_B"),
    }
    for keyword, (first, second) in cases.items():
        dockerfile = (
            "FROM alpine\n"
            f"{keyword} {first}=1 \\\n"
            f"  {second}=2\n"
        )
        names = v.parse_dockerfile_env(dockerfile)
        assert names == {first, second}, (
            f"multiline {keyword} instruction was not finalized: {names}"
        )


if __name__ == "__main__":
    test_comment_between_continued_env_lines_is_ignored()
    test_indented_comment_between_continued_env_lines_is_ignored()
    test_comment_after_continued_env_still_ends_the_instruction()
    test_comment_in_continued_non_env_instruction_does_not_hide_env()
    test_env_keyword_cases()
    test_env_multiline_keyword_cases()
    print("Dockerfile ENV tests passed")
