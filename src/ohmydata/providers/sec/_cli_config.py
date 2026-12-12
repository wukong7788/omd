"""Shared CLI configuration loader for ``omd sec`` commands."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise ValueError(f"invalid config line: {line}")
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()
        if " #" in val:
            val = val.split(" #", 1)[0].strip()
        if (val.startswith('"') and val.endswith('"')) or (
            val.startswith("'") and val.endswith("'")
        ):
            val = val[1:-1]
        elif val.lower() == "true":
            val = True
        elif val.lower() == "false":
            val = False
        elif val.lower() in ("null", "~"):
            val = None
        elif val.isdigit() or (val.startswith("-") and val[1:].isdigit()):
            val = int(val)
        result[key] = val
    return result


def load_cli_config(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"config file not found: {path}")
    text = p.read_text(encoding="utf-8")
    ext = p.suffix.lower()
    data: Any = None
    if ext == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON config: {exc}") from exc
    elif ext in (".toml",):
        try:
            import tomllib

            data = tomllib.loads(text)
        except (ValueError, OSError) as exc:
            raise ValueError(f"invalid TOML config: {exc}") from exc
    elif ext in (".yaml", ".yml"):
        try:
            yaml = __import__("yaml")
            data = yaml.safe_load(text)
        except ImportError:
            data = _parse_simple_yaml(text)
        except (ValueError, OSError) as exc:
            raise ValueError(f"invalid YAML config: {exc}") from exc
    else:
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            data = _parse_simple_yaml(text)
    if not isinstance(data, dict):
        raise ValueError("config file must contain a key-value mapping")  # noqa: TRY004
    mapping = cast(dict[object, object], data)
    return {str(k).replace("-", "_"): v for k, v in mapping.items()}


__all__ = ["_parse_simple_yaml", "load_cli_config"]
