"""Read custom command templates only from installed bundle folders."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from pathlib import Path

from pydantic import JsonValue, TypeAdapter

from stelae_lib.config_overlays import BUNDLES_DIRNAME

TEMPLATE_NAME = "custom_tools.template.json"
_TOKEN = re.compile(r"\{\{\s*([A-Z0-9_]+)\s*\}\}")
_PAYLOAD = TypeAdapter(dict[str, list[dict[str, JsonValue]]])


def _expand(value: JsonValue, variables: Mapping[str, str]) -> JsonValue:
    match value:
        case str():
            return _TOKEN.sub(lambda token: variables[token[1]], value)
        case list():
            return [_expand(item, variables) for item in value]
        case dict():
            return {key: _expand(item, variables) for key, item in value.items()}
        case _:
            return value


def installed_tools(home: Path, variables: Mapping[str, str]) -> Iterator[dict[str, JsonValue]]:
    root = (home / BUNDLES_DIRNAME).resolve()
    for path in sorted(root.glob(f"*/{TEMPLATE_NAME}")):
        try:
            if not path.resolve().is_relative_to(root) or not root.is_relative_to(home.resolve()):
                raise ValueError("bundle template outside configuration home")
            payload = _PAYLOAD.validate_json(path.read_bytes())
            for entry in payload["tools"]:
                yield {key: _expand(value, variables) if key in {"command", "args", "cwd", "env"} else value
                       for key, value in entry.items()}
        except (KeyError, OSError, ValueError) as exc:
            raise SystemExit(f"Invalid installed custom tool template: {path}") from exc
