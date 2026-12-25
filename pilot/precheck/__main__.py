"""``python -m pilot.precheck``: the check on its own, without the platform or its libraries."""

from pilot.precheck.cli import precheck_command

if __name__ == "__main__":
    raise SystemExit(precheck_command())
