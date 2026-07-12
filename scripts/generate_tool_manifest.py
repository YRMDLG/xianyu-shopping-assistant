from __future__ import annotations

import argparse
import json
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import cast

import yaml

ROOT = Path(__file__).resolve().parents[1]
OPENAPI_PATH = ROOT / "contracts" / "openapi.yaml"
MANIFEST_PATH = ROOT / "generated" / "tool_manifest.json"
SERVER_NAME = "xianyu-shopping-assistant"
HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete"})
TOOL_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{2,63}$")


def main() -> int:
    """从固定 OpenAPI 契约生成项目 MCP 工具清单。"""
    parser = argparse.ArgumentParser(description="从固定 OpenAPI 契约生成 MCP 工具清单。")
    parser.add_argument("--check", action="store_true", help="只检查已提交清单是否可重复生成。")
    arguments = parser.parse_args()

    rendered = _render_manifest(_load_openapi())
    if arguments.check:
        if not MANIFEST_PATH.is_file() or MANIFEST_PATH.read_bytes() != rendered:
            print("生成的 MCP 工具清单与已提交文件不一致。")
            return 1
        print("MCP 工具清单与 OpenAPI 契约一致。")
        return 0

    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = MANIFEST_PATH.with_name(f".{MANIFEST_PATH.name}.tmp")
    temporary.write_bytes(rendered)
    temporary.replace(MANIFEST_PATH)
    print(f"已生成 MCP 工具清单：{MANIFEST_PATH}")
    return 0


def _load_openapi() -> dict[str, object]:
    payload: object = yaml.safe_load(OPENAPI_PATH.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("OpenAPI 契约根必须是对象。")
    mapping = cast(dict[object, object], payload)
    if any(not isinstance(key, str) for key in mapping):
        raise ValueError("OpenAPI 契约包含非字符串根字段。")
    return cast(dict[str, object], mapping)


def _render_manifest(spec: dict[str, object]) -> bytes:
    tools: list[dict[str, object]] = []
    for path, method, operation in _operations(spec):
        name = operation.get("operationId")
        description = operation.get("summary")
        if not isinstance(name, str) or TOOL_NAME_PATTERN.fullmatch(name) is None:
            raise ValueError(f"{method.upper()} {path} 缺少有效 operationId。")
        if not isinstance(description, str) or len(description.strip()) < 10:
            raise ValueError(f"工具 {name} 缺少有效摘要。")
        schema = _request_schema(operation, name=name)
        tools.append(
            {
                "name": name,
                "description": description,
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": schema["properties"],
                    "required": schema["required"],
                },
                "x-openapi": {"path": path, "method": method},
            }
        )
    manifest = {"server": SERVER_NAME, "tools": tools}
    return (json.dumps(manifest, ensure_ascii=True, indent=2) + "\n").encode("utf-8")


def _operations(spec: dict[str, object]) -> Iterator[tuple[str, str, dict[str, object]]]:
    paths = spec.get("paths")
    if not isinstance(paths, Mapping):
        raise ValueError("OpenAPI 契约缺少 paths 对象。")
    for raw_path, raw_path_item in cast(Mapping[object, object], paths).items():
        if not isinstance(raw_path, str) or not isinstance(raw_path_item, Mapping):
            raise ValueError("OpenAPI paths 包含无效条目。")
        for raw_method, raw_operation in cast(Mapping[object, object], raw_path_item).items():
            method = str(raw_method).lower()
            if method not in HTTP_METHODS:
                continue
            yield raw_path, method, _string_mapping(raw_operation, f"{method.upper()} {raw_path} 操作")


def _request_schema(operation: dict[str, object], *, name: str) -> dict[str, object]:
    request_body = _string_mapping(operation.get("requestBody"), f"工具 {name} requestBody")
    content = _string_mapping(request_body.get("content"), f"工具 {name} content")
    application_json = _string_mapping(content.get("application/json"), f"工具 {name} JSON content")
    schema = _string_mapping(application_json.get("schema"), f"工具 {name} 输入 schema")
    if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
        raise ValueError(f"工具 {name} 的输入 schema 不严格。")
    properties = _string_mapping(schema.get("properties"), f"工具 {name} 输入字段")
    raw_required = schema.get("required", [])
    if not properties or not isinstance(raw_required, list):
        raise ValueError(f"工具 {name} 的输入字段无效。")
    required_values = cast(list[object], raw_required)
    if any(not isinstance(field, str) or field not in properties for field in required_values):
        raise ValueError(f"工具 {name} 的必填字段无效。")
    _assert_no_reference(schema, name=name)
    return {
        "properties": properties,
        "required": sorted(cast(list[str], required_values)),
    }


def _string_mapping(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} 不是对象。")
    mapping = cast(dict[object, object], value)
    if any(not isinstance(key, str) for key in mapping):
        raise ValueError(f"{label} 包含非字符串字段。")
    return cast(dict[str, object], mapping)


def _assert_no_reference(node: object, *, name: str) -> None:
    if isinstance(node, dict):
        if "$ref" in node:
            raise ValueError(f"工具 {name} 的输入 schema 不允许引用。")
        for value in cast(dict[object, object], node).values():
            _assert_no_reference(value, name=name)
    elif isinstance(node, list):
        for value in cast(list[object], node):
            _assert_no_reference(value, name=name)


if __name__ == "__main__":
    raise SystemExit(main())
