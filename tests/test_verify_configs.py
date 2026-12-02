"""Run the offline config consistency checker as part of the pytest suite.

`tests/verify_configs.py` is the project's main consistency check, but it is a
standalone script (no `test_*` functions), so a plain `pytest` run never
exercises it. This wrapper makes `pytest tests/` fail if the generated configs
and the design ever drift apart.
"""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_configs as v  # noqa: E402


def test_verify_configs_passes(capsys) -> None:
    """The full offline consistency check reports zero failures."""
    rc = v.main()
    # main() prints one line per check; keep pytest output readable on success,
    # but surface the captured output so failed [FAIL] details stay visible.
    captured = capsys.readouterr()
    assert rc == 0, captured.out + captured.err


if __name__ == "__main__":
    sys.exit(v.main())