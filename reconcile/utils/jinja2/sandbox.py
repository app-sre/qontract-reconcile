"""Compile Jinja2 templates for untrusted content through a sandbox."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from jinja2.sandbox import SandboxedEnvironment

if TYPE_CHECKING:
    import jinja2


def compile_sandboxed_template(
    body: str,
    *,
    undefined: type[jinja2.Undefined] | None = None,
    trim_blocks: bool | None = None,
    lstrip_blocks: bool | None = None,
    keep_trailing_newline: bool | None = None,
) -> jinja2.Template:
    """Mirror ``jinja2.Template(body)`` semantics in a SandboxedEnvironment.

    Pass a keyword argument to override the corresponding default.
    """
    env_kwargs: dict[str, Any] = {}
    if undefined is not None:
        env_kwargs["undefined"] = undefined
    if trim_blocks is not None:
        env_kwargs["trim_blocks"] = trim_blocks
    if lstrip_blocks is not None:
        env_kwargs["lstrip_blocks"] = lstrip_blocks
    if keep_trailing_newline is not None:
        env_kwargs["keep_trailing_newline"] = keep_trailing_newline
    return SandboxedEnvironment(**env_kwargs).from_string(body)
