#!/usr/bin/env python3
"""Config-driven MCP server that exposes arbitrary scripts as tools.

Read user commands from ${STELAE_CONFIG_HOME}/custom_tools.json (override via
STELAE_CUSTOM_TOOLS_CONFIG) and templates from explicitly installed bundles.
Arguments are sent as JSON on stdin and, for legacy entries only, mirrored in
STELAE_TOOL_ARGS.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Tuple

from anyio import to_thread
from mcp.server import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.utilities.func_metadata import FuncMetadata
from pydantic import JsonValue, TypeAdapter, ValidationError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from stelae_lib.catalog_defaults import DEFAULT_CUSTOM_TOOLS
from stelae_lib.config_overlays import config_home, require_home_path, write_json
from stelae_lib.custom_tool_bundles import installed_tools

DEFAULT_FILENAME = "custom_tools.json"
LEGACY_OVERLAY = "custom_tools.local.json"

DEFAULT_INPUT_MODE = "json"  # json (stdin+env) or none
logger = logging.getLogger(__name__)
_JSON_OBJECT = TypeAdapter(dict[str, JsonValue])

app = FastMCP(
    name="stelae-custom",
    instructions="Custom Stelae tools backed by local scripts.",
)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    command: str
    args: List[str]
    cwd: Path | None
    env: Dict[str, str]
    timeout: float | None
    input_mode: str
    input_schema: dict[str, JsonValue] | None = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ToolSpec":
        name = str(data["name"]).strip()
        description = str(data.get("description") or name)
        command = str(data["command"]).strip()
        args = [str(arg) for arg in data.get("args", [])]
        cwd_val = data.get("cwd")
        cwd = Path(cwd_val).resolve() if cwd_val else None
        env = {str(k): str(v) for k, v in (data.get("env") or {}).items()}
        timeout = data.get("timeout")
        if timeout is not None:
            timeout = float(timeout)
        input_mode = str(data.get("inputMode") or DEFAULT_INPUT_MODE).lower()
        if input_mode not in ("json", "none"):
            raise ValueError(f"Unsupported inputMode '{input_mode}' for tool {name}")
        if not name:
            raise ValueError("Tool name cannot be empty")
        if not command:
            raise ValueError(f"Tool {name} is missing a command")
        schema = data.get("inputSchema")
        if schema is not None:
            schema = _JSON_OBJECT.validate_python(schema)
            if schema.get("type") != "object" or input_mode != "json":
                raise ValueError("inputSchema requires an object schema and JSON input")
        return cls(name, description, command, args, cwd, env, timeout, input_mode, schema)

    def run(self, arguments: Dict[str, Any], *, private: bool = False) -> str:
        payload = json.dumps(arguments or {}, ensure_ascii=False)
        env = os.environ.copy()
        env.update(self.env)
        if private:
            env.pop("STELAE_TOOL_ARGS", None)
        else:
            env["STELAE_TOOL_ARGS"] = payload
        stdin_data = payload if self.input_mode == "json" else None
        proc = subprocess.run(
            [self.command, *self.args],
            input=stdin_data,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL if private else subprocess.PIPE,
            cwd=self.cwd,
            env=env,
            timeout=self.timeout,
            check=False,
        )
        if proc.returncode != 0:
            snippet = "" if private else proc.stderr.strip() or proc.stdout.strip()
            raise RuntimeError(
                f"{self.name} exited with {proc.returncode}: {snippet or 'no output'}"
            )
        output = proc.stdout.strip()
        return output or ""


def _load_specs() -> Tuple[Path, List[ToolSpec]]:
    config_path = _config_path()
    if not config_path.exists():
        return config_path, []
    try:
        spec = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Invalid JSON in {config_path}: {exc}") from exc
    tools = [_tool_spec(entry) for entry in spec.get("tools", [])]
    local_names = {tool.name for tool in tools}
    bundled: dict[str, ToolSpec] = {}
    variables = {"STELAE_DIR": str(ROOT), "PYTHON": sys.executable}
    for entry in installed_tools(config_home(), variables):
        tool = _tool_spec(entry)
        if tool.name in local_names:
            continue
        if tool.name in bundled:
            raise SystemExit(f"Duplicate custom tool in installed bundles: {tool.name}")
        bundled[tool.name] = tool
    return config_path, [*tools, *bundled.values()]


def _tool_spec(entry: dict[str, JsonValue]) -> ToolSpec:
    try:
        return ToolSpec.from_dict(entry)
    except (AttributeError, KeyError, TypeError, ValueError):
        raise SystemExit("Invalid custom tool entry") from None


def _register_tools(specs: Iterable[ToolSpec]) -> None:
    for spec in specs:
        if spec.input_schema is None:
            app.tool(name=spec.name, description=spec.description)(_make_runner(spec))
            continue
        app.tool(name=spec.name, description=spec.description)(_make_json_runner(spec))
        tool = app._tool_manager.get_tool(spec.name)
        if tool is None:
            raise ToolError(f"Could not register command tool {spec.name}")
        tool.parameters = spec.input_schema
        metadata = tool.fn_metadata
        tool.fn_metadata = _CommandMetadata(
            arg_model=metadata.arg_model,
            output_schema=metadata.output_schema,
            output_model=metadata.output_model,
            wrap_output=metadata.wrap_output,
        )


class _CommandMetadata(FuncMetadata):
    """The configured command validates its own flat JSON object."""

    async def call_fn_with_arg_validation(
        self,
        fn: Callable[..., Awaitable[dict[str, JsonValue]]],
        fn_is_async: bool,
        arguments_to_validate: dict[str, JsonValue],
        arguments_to_pass_directly: dict[str, JsonValue] | None,
    ) -> dict[str, JsonValue]:
        return await fn(arguments_to_validate)


def _make_json_runner(spec: ToolSpec) -> Callable[[dict[str, JsonValue]], Awaitable[dict[str, JsonValue]]]:
    async def run(arguments: dict[str, JsonValue]) -> dict[str, JsonValue]:
        try:
            output = await to_thread.run_sync(partial(spec.run, private=True), arguments)
            return _JSON_OBJECT.validate_json(output)
        except (OSError, subprocess.TimeoutExpired, RuntimeError, ValidationError):
            raise ToolError("Configured command did not return a JSON object") from None

    return run


def _make_runner(spec: ToolSpec):
    async def _runner(**arguments: Any) -> str:
        return spec.run(arguments)

    return _runner


def main() -> None:
    config_path, specs = _load_specs()
    if not specs:
        logger.warning(
            "No custom tools configured; edit %s to register commands", config_path
        )
    _register_tools(specs)
    app.run()


def _config_path() -> Path:
    default_path = Path(os.getenv("STELAE_CUSTOM_TOOLS_CONFIG") or (config_home() / DEFAULT_FILENAME))
    try:
        destination = require_home_path(
            "STELAE_CUSTOM_TOOLS_CONFIG",
            default=default_path,
            description="Custom tools config",
            allow_config=True,
            allow_state=False,
            create=True,
        )
    except ValueError as exc:
        raise SystemExit(f"[custom-tools] {exc}") from exc
    if not destination.exists():
        _seed_config_home(destination)
    return destination


def _seed_config_home(target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    legacy_path = target.parent / LEGACY_OVERLAY
    if legacy_path.exists():
        target.write_text(legacy_path.read_text(encoding="utf-8"), encoding="utf-8")
        return
    write_json(target, DEFAULT_CUSTOM_TOOLS)


if __name__ == "__main__":
    main()
