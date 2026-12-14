from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

from reconcile.utils.structs import CommandExecutionResult

if TYPE_CHECKING:
    from collections.abc import Sequence

PROMTOOL_VERSION = ["2.55.1", "3.9.1"]
PROMTOOL_VERSION_REGEX = r"^promtool,\sversion\s([\d]+\.[\d]+\.[\d]+).+$"


def _bin(version: str | None = None) -> str:
    return f"promtool-{version}" if version else "promtool"


def check_rules(
    rule_files: Sequence[str],
    promtool_version: str | None = None,
) -> CommandExecutionResult:
    """Run promtool check rules on the given rule files in one invocation.

    params:

    rule_files: paths of files containing serialized rule specs
    """
    if not rule_files:
        return CommandExecutionResult(True, "")
    return _run_cmd([_bin(promtool_version), "check", "rules", *rule_files])


def run_test_files(
    test_files: Sequence[str],
    promtool_version: str | None = None,
) -> CommandExecutionResult:
    """Run promtool test rules on pre-built test spec files.

    params:

    test_files: paths of files containing serialized test specs, with
    their rule_files entries already pointing at the prepared rule
    spec files
    """
    if not test_files:
        return CommandExecutionResult(True, "")
    return _run_cmd([_bin(promtool_version), "test", "rules", *test_files])


def _run_cmd(cmd: list[str]) -> CommandExecutionResult:
    try:
        result = subprocess.run(cmd, capture_output=True, check=True)
    except subprocess.CalledProcessError as e:
        msg = f"Error running promtool command [{' '.join(cmd)}]"
        if e.stdout:
            msg += f" {e.stdout.decode()}"
        if e.stderr:
            msg += f" {e.stderr.decode()}"

        return CommandExecutionResult(False, msg)

    return CommandExecutionResult(True, result.stdout.decode())
