from __future__ import annotations

import contextlib
import copy
import os
import subprocess
import tempfile
from typing import TYPE_CHECKING

import yaml

from reconcile.utils.structs import CommandExecutionResult

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, MutableMapping, Sequence

PROMTOOL_VERSION = ["2.55.1", "3.9.1"]
PROMTOOL_VERSION_REGEX = r"^promtool,\sversion\s([\d]+\.[\d]+\.[\d]+).+$"

# number of rule files passed to a single `promtool check rules` invocation
CHECK_RULES_BATCH_SIZE = 100


def _bin(version: str | None = None) -> str:
    return f"promtool-{version}" if version else "promtool"


def check_rule(
    yaml_spec: Mapping,
    promtool_version: str | None = None,
) -> CommandExecutionResult:
    """Run promtool check rules on the given yaml spec given as dict"""
    return _run_yaml_spec_cmd(
        cmd=[_bin(promtool_version), "check", "rules"], yaml_spec=yaml_spec
    )


def check_rules(
    yaml_specs: Sequence[Mapping],
    promtool_version: str | None = None,
) -> list[CommandExecutionResult]:
    """Run promtool check rules on the given yaml specs, batching multiple rule
    files into a single promtool invocation to save process startups.

    Returns one result per spec, in the same order as the given specs. Promtool
    checks every file independently and exits non-zero when any file fails
    (lint warnings are non-fatal), so a failed invocation is followed up by
    per-file checks to attribute the failure to the exact spec."""
    if not yaml_specs:
        return []

    temp_files: list[str] = []
    try:
        for yaml_spec in yaml_specs:
            with tempfile.NamedTemporaryFile(delete=False) as fp:
                # register the file before writing so the error and
                # finally cleanups also remove it if writing raises
                temp_files.append(fp.name)
                fp.write(yaml.dump(yaml_spec).encode())
    except Exception as e:
        _cleanup(temp_files)
        return [
            CommandExecutionResult(False, f"Error creating temporary file: {e}")
        ] * len(yaml_specs)

    results: dict[int, CommandExecutionResult] = {}
    cmd = [_bin(promtool_version), "check", "rules"]
    try:
        for start in range(0, len(temp_files), CHECK_RULES_BATCH_SIZE):
            end = min(start + CHECK_RULES_BATCH_SIZE, len(temp_files))
            batch_result = _run_cmd(cmd + temp_files[start:end])
            if batch_result:
                for i in range(start, end):
                    results[i] = batch_result
            else:
                # a file in this batch failed - check the files of the batch
                # individually to attribute the failure to the exact spec
                for i in range(start, end):
                    results[i] = check_rule(yaml_specs[i], promtool_version)
    finally:
        _cleanup(temp_files)

    return [results[i] for i in range(len(yaml_specs))]


def run_test(
    test_yaml_spec: MutableMapping,
    rule_files: Mapping[str, Mapping],
    promtool_version: str | None = None,
) -> CommandExecutionResult:
    """Run promtool test rules

    params:

    test_yaml_spec: test yaml spec dict

    rule_files: dict indexed by rule path containing rule files yaml dicts
    """
    temp_rule_files = {}
    try:
        try:
            for rule_file, yaml_spec in rule_files.items():
                with tempfile.NamedTemporaryFile(delete=False) as fp:
                    # register the file before writing so the finally
                    # cleanup also removes it if writing raises
                    temp_rule_files[rule_file] = fp.name
                    fp.write(yaml.dump(yaml_spec).encode())
        except Exception as e:
            return CommandExecutionResult(False, f"Error building temp rule files: {e}")

        # build a test yaml prometheus files that uses the temp files created
        new_rule_files = []
        for rule_file in test_yaml_spec["rule_files"]:
            if rule_file not in temp_rule_files:
                return CommandExecutionResult(
                    False, f"{rule_file} not in rule_files dict"
                )

            new_rule_files.append(temp_rule_files[rule_file])

        temp_test_yaml_spec = copy.deepcopy(test_yaml_spec)
        temp_test_yaml_spec["rule_files"] = new_rule_files

        return _run_yaml_spec_cmd(
            cmd=[_bin(promtool_version), "test", "rules"], yaml_spec=temp_test_yaml_spec
        )
    finally:
        _cleanup(temp_rule_files.values())


def _run_yaml_spec_cmd(cmd: list[str], yaml_spec: Mapping) -> CommandExecutionResult:
    with tempfile.NamedTemporaryFile() as fp:
        try:
            fp.write(yaml.dump(yaml_spec).encode())
            fp.flush()
            cmd.append(fp.name)
        except Exception as e:
            return CommandExecutionResult(False, f"Error creating temporary file: {e}")

        return _run_cmd(cmd)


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


def _cleanup(paths: Iterable[str]) -> None:
    for path in paths:
        with contextlib.suppress(Exception):
            os.unlink(path)
