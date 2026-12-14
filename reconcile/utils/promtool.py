from __future__ import annotations

import contextlib
import copy
import os
import subprocess
import tempfile
from typing import TYPE_CHECKING

import yaml

from reconcile.utils.defer import defer
from reconcile.utils.structs import CommandExecutionResult

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, MutableMapping

PROMTOOL_VERSION = ["2.55.1", "3.9.1"]
PROMTOOL_VERSION_REGEX = r"^promtool,\sversion\s([\d]+\.[\d]+\.[\d]+).+$"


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


def run_test(
    test_yaml_specs: list[MutableMapping],
    rule_files: Mapping[str, Mapping],
    promtool_version: str | None = None,
) -> CommandExecutionResult:
    """Run promtool test rules

    All test specs are passed to a single promtool invocation, sharing
    one set of temporary rule files.

    params:

    test_yaml_specs: list of test yaml spec dicts
    rule_files: dict indexed by rule path containing rule files yaml dicts
    """
    if not test_yaml_specs:
        return CommandExecutionResult(True, "")
    temp_rule_files = {}
    try:
        for rule_file, yaml_spec in rule_files.items():
            with tempfile.NamedTemporaryFile(delete=False) as fp:
                fp.write(yaml.dump(yaml_spec).encode())
                temp_rule_files[rule_file] = fp.name
    except Exception as e:
        return CommandExecutionResult(False, f"Error building temp rule files: {e}")

    # build test yaml prometheus files that uses the temp files created
    temp_test_files = []
    try:
        for test_yaml_spec in test_yaml_specs:
            new_rule_files = []
            for rule_file in test_yaml_spec["rule_files"]:
                if rule_file not in temp_rule_files:
                    return CommandExecutionResult(
                        False, f"{rule_file} not in rule_files dict"
                    )

                new_rule_files.append(temp_rule_files[rule_file])

            temp_test_yaml_spec = copy.deepcopy(test_yaml_spec)
            temp_test_yaml_spec["rule_files"] = new_rule_files
            with tempfile.NamedTemporaryFile(
                delete=False, suffix=".yaml", mode="w", encoding="utf-8"
            ) as fp:
                yaml.dump(temp_test_yaml_spec, fp)
                temp_test_files.append(fp.name)
    except Exception as e:
        return CommandExecutionResult(False, f"Error building temp test files: {e}")

    defer(lambda: _cleanup([*temp_rule_files.values(), *temp_test_files]))

    cmd = [_bin(promtool_version), "test", "rules", *temp_test_files]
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


def _run_yaml_spec_cmd(cmd: list[str], yaml_spec: Mapping) -> CommandExecutionResult:
    with tempfile.NamedTemporaryFile() as fp:
        try:
            fp.write(yaml.dump(yaml_spec).encode())
            fp.flush()
            cmd.append(fp.name)
        except Exception as e:
            return CommandExecutionResult(False, f"Error creating temporary file: {e}")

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
